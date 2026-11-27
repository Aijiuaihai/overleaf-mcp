"""Read and write managed project files without extracting untrusted ZIP paths."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import tempfile
import unicodedata
import zipfile
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath
from typing import Callable, Collection

from pathspec import GitIgnoreSpec

STATE_DIR = ".overleaf-sync"
IGNORE_FILE = ".overleafignore"
INCLUDE_FILE = ".overleafinclude"

_GIT_PROJECT_FILES = {".gitignore", ".gitattributes", ".gitmodules", ".gitkeep", ".github"}
_PRIVATE = (
    ".git", ".gitignore", ".gitattributes", ".gitmodules", ".gitconfig", ".git-credentials",
    ".gitkeep", ".github", ".hg", ".svn",
    ".olauth", ".olauth.*", "*.olauth", ".env", ".env.*", "*.env", ".envrc", ".envrc.*",
    ".netrc", "_netrc",
    ".npmrc", ".pypirc", ".ssh", ".aws", ".gnupg", ".codex", ".claude", ".mcp.json",
    "auth.json", "token.json", ".secrets",
    "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*",
    "credentials", "credentials.*", "secrets", "secrets.*",
    STATE_DIR, IGNORE_FILE, INCLUDE_FILE,
)
_DEFAULT_IGNORE = (
    ".build", "build", ".venv", "node_modules", "__pycache__", ".pytest_cache",
    ".DS_Store", "AGENTS.md", "CLAUDE.md", "GEMINI.md", "README.md",
    "*.aux", "*.bbl", "*.bcf", "*.blg", "*.fdb_latexmk", "*.fls", "*.log",
    "*.toc", "*.lof", "*.lot", "*.out", "*.run.xml", "*.synctex*", "*.xdv",
    "*.acn", "*.acr", "*.alg", "*.glg", "*.glo", "*.gls", "*.idx", "*.ilg",
    "*.ind", "*.nav", "*.snm", "*.vrb", "*.dvi", "*.tmp", "*.tmp-*", "*.bak",
    "*.swp", "*.swo", "*~", ".overleaf-tmp-*",
)


class SyncError(Exception):
    """An error safe to return to the MCP client."""


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def path_parts(path: str) -> tuple[str, ...]:
    parts = tuple(path.split("/"))
    if (
        any(part in {"", ".", ".."} for part in parts)
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        or "\\" in path
        or any(":" in part or part.endswith((" ", ".")) for part in parts)
        or any(PureWindowsPath(part).is_reserved() for part in parts)
    ):
        raise SyncError("unsafe project path")
    return parts


def path_key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def read_regular(path: Path) -> bytes:
    """Read a single-link regular file, without following a final symlink."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or is_reparse_point(before):
        raise SyncError("expected a regular file without links")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or not os.path.samestat(before, opened):
            raise SyncError("file changed while opening")
        content = stream.read()
        after = os.fstat(stream.fileno())
        if (
            after.st_nlink != 1
            or not os.path.samestat(after, path.lstat())
            or (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            != (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
        ):
            raise SyncError("file changed while reading")
        return content


class IgnoreRules:
    def __init__(self, root: Path, cookie_path: str | None):
        self.cookie_paths = set()
        if cookie_path:
            configured = Path(cookie_path).absolute()
            for candidate in (configured, configured.resolve()):
                if candidate.is_relative_to(root):
                    self.cookie_paths.add(path_key(candidate.relative_to(root).as_posix()))
        self.spec, ignored_digest = self._load(root / IGNORE_FILE, _DEFAULT_IGNORE)
        self.includes, included_digest = self._load(root / INCLUDE_FILE)
        self.fingerprint = (ignored_digest, included_digest, sorted(self.cookie_paths))

    @staticmethod
    def _load(path: Path, defaults: tuple[str, ...] = ()) -> tuple[GitIgnoreSpec, str | None]:
        try:
            content = read_regular(path)
        except FileNotFoundError:
            return GitIgnoreSpec.from_lines(defaults), None
        except (OSError, SyncError) as err:
            raise SyncError(f"could not read {path.name} as a regular UTF-8 file") from err
        try:
            return (
                GitIgnoreSpec.from_lines([*defaults, *content.decode("utf-8").splitlines()]),
                sha256(content),
            )
        except ValueError as err:
            raise SyncError(f"invalid {path.name} rule file") from err

    def allows_new(self, path: str) -> bool:
        return self.fingerprint[1] is None or self.includes.match_file(path)

    def protected(self, path: str, *, git_project: bool = False) -> bool:
        return (
            any(
                fnmatchcase(part.casefold(), pattern.casefold())
                for part in path_parts(path) for pattern in _PRIVATE
                if not git_project or pattern not in _GIT_PROJECT_FILES
            )
            or path_key(path) in self.cookie_paths
        )

    def ignored(self, path: str, *, directory: bool = False, git_project: bool = False) -> bool:
        parts = path_parts(path)
        if self.protected(path, git_project=git_project):
            return True
        for index in range(1, len(parts)):
            if self.spec.match_file("/".join(parts[:index]) + "/"):
                return True
        return self.spec.match_file(path + ("/" if directory else ""))


@dataclass(frozen=True)
class ProjectFile:
    content: bytes
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "digest", sha256(self.content))


@dataclass
class Snapshot:
    files: dict[str, ProjectFile] = field(default_factory=dict)
    layout: dict[str, str] = field(default_factory=dict)
    unlisted: list[str] = field(default_factory=list)
    _keys: dict[str, str] = field(default_factory=dict)

    def add(self, path: str, kind: str) -> None:
        key = path_key(path)
        old_path = self._keys.setdefault(key, path)
        if old_path != path or self.layout.get(path, kind) != kind:
            raise SyncError(f"ambiguous file or directory path: {path}")
        self.layout[path] = kind

    def hashes(self) -> dict[str, str]:
        return {path: file.digest for path, file in self.files.items()}


def namespace_conflicts(
    local: Snapshot, remote: Snapshot, selected: list[str] | None = None
) -> list[dict]:
    conflicts = []
    selected_keys = [path_key(path) for path in selected] if selected is not None else None
    remote_keys = {path_key(path): path for path in remote.layout}
    for path, local_kind in sorted(local.layout.items()):
        key = path_key(path)
        if selected_keys is not None and not any(
            key == target or key.startswith(target + "/") or target.startswith(key + "/")
            for target in selected_keys
        ):
            continue
        other = remote_keys.get(key)
        if other is None:
            continue
        remote_kind = remote.layout[other]
        if path != other or local_kind != remote_kind:
            conflicts.append({
                "path": path,
                "remote_path": other,
                "local_kind": local_kind,
                "remote_kind": remote_kind,
                "state": "path_conflict",
            })
    return conflicts


def is_reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def local_snapshot(
    root: Path, rules: IgnoreRules, *, tracked: Collection[str] | None = None
) -> Snapshot:
    snapshot = Snapshot()

    def walk(directory: Path) -> None:
        for path in sorted(directory.iterdir()):
            relative = path.relative_to(root).as_posix()
            mode = path.lstat()
            is_directory = stat.S_ISDIR(mode.st_mode)
            if rules.ignored(relative, directory=is_directory):
                continue
            if is_directory and not is_reparse_point(mode):
                snapshot.add(relative, "directory")
                walk(path)
            elif stat.S_ISREG(mode.st_mode) and mode.st_nlink == 1:
                snapshot.add(relative, "file")
                if tracked is not None and relative not in tracked and not rules.allows_new(relative):
                    snapshot.unlisted.append(relative)
                else:
                    snapshot.files[relative] = ProjectFile(read_regular(local_target(root, relative)))
            else:
                snapshot.add(relative, "blocked")

    walk(root)
    return snapshot


def zip_snapshot(content: bytes, rules: IgnoreRules) -> Snapshot:
    snapshot = Snapshot()
    seen: set[str] = set()
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            for entry in archive.infolist():
                directory = entry.is_dir()
                path = entry.orig_filename.removesuffix("/") if directory else entry.orig_filename
                parts = path_parts(path)
                if rules.ignored(path, directory=directory):
                    continue
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if entry.filename != entry.orig_filename or mode not in (
                    0, stat.S_IFDIR if directory else stat.S_IFREG
                ):
                    raise SyncError(f"unsafe ZIP entry: {path}")
                if path in seen:
                    raise SyncError(f"duplicate ZIP entry: {path}")
                seen.add(path)
                for index in range(1, len(parts)):
                    snapshot.add("/".join(parts[:index]), "directory")
                snapshot.add(path, "directory" if directory else "file")
                if not directory:
                    snapshot.files[path] = ProjectFile(archive.read(entry))
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as err:
        raise SyncError("invalid or unsupported project ZIP") from err
    return snapshot


def local_target(root: Path, path: str, *, create_parents: bool = False) -> Path:
    """Resolve a relative path while refusing symlink or non-directory parents."""
    parts = path_parts(path)
    parent = root
    for part in parts[:-1]:
        parent /= part
        if create_parents:
            parent.mkdir(exist_ok=True)
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode) or is_reparse_point(info):
            raise SyncError(f"local parent is not a regular directory: {parent.relative_to(root)}")
    return root.joinpath(*parts)


def local_file(root: Path, path: str) -> ProjectFile | None:
    try:
        return ProjectFile(read_regular(local_target(root, path)))
    except FileNotFoundError:
        return None


def atomic_write(
    target: Path,
    content: bytes,
    *,
    check: Callable[[], None] | None = None,
    create_only: bool = False,
) -> None:
    fd, name = tempfile.mkstemp(prefix=".overleaf-tmp-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if check is not None:
            check()
        if create_only:
            os.link(name, target)
        else:
            os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)
