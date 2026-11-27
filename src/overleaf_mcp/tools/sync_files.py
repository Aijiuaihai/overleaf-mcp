"""Read and write managed project files without extracting untrusted ZIP paths."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import unicodedata
import zipfile
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath
from typing import BinaryIO, Callable, Collection, Iterator
from uuid import uuid4

from pathspec import GitIgnoreSpec

STATE_DIR = ".overleaf-sync"
IGNORE_FILE = ".overleafignore"
INCLUDE_FILE = ".overleafinclude"
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_PROJECT_BYTES = 256 * 1024 * 1024
MAX_ZIP_ENTRIES = 20_000

_GIT_PROJECT_FILES = {".gitignore", ".gitattributes", ".gitmodules", ".gitkeep", ".github"}
_PRIVATE = (
    ".git", ".gitignore", ".gitattributes", ".gitmodules", ".gitconfig", ".git-credentials",
    ".gitkeep", ".github", ".hg", ".svn",
    ".olauth", ".olauth.*", "*.olauth", ".env*", "*.env",
    ".netrc", "_netrc",
    ".npmrc", ".pypirc", ".ssh", ".aws", ".gnupg", ".codex", ".claude", ".mcp.json",
    "auth.json", "token.json", ".secrets",
    "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*",
    "credentials", "credentials.*", "secrets", "secrets.*",
    STATE_DIR, IGNORE_FILE, INCLUDE_FILE,
)
_LOCAL_TOOL_PRIVATE = {
    ".venv", ".build", "latexmkrc", ".latexmkrc", "chktexrc", ".chktexrc",
}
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


def is_regular_unlinked(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not is_reparse_point(info)


@contextmanager
def _workspace_entry(
    target: Path, root: Path | None, *, create_parents: bool = False,
) -> Iterator[tuple[str | Path, int | None]]:
    """Anchor path resolution to the workspace on platforms with directory descriptors."""
    if root is None:
        yield target, None
        return
    relative = target.relative_to(root).as_posix()
    parts = path_parts(relative)
    if os.name != "posix":
        yield local_target(root, relative, create_parents=create_parents), None
        return

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    anchor = os.open(root, flags)
    try:
        for part in parts[:-1]:
            if create_parents:
                try:
                    os.mkdir(part, dir_fd=anchor)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=anchor)
            os.close(anchor)
            anchor = child
        yield parts[-1], anchor
    finally:
        os.close(anchor)


def _entry_stat(name: str | Path, anchor: int | None) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=anchor, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _revision(info: os.stat_result | None) -> tuple | None:
    if info is None:
        return None
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_regular(path: Path, *, root: Path | None = None, limit: int = MAX_FILE_BYTES) -> bytes:
    """Read a bounded single-link regular file, without following symlinks."""
    with _workspace_entry(path, root) as (name, anchor):
        before = _entry_stat(name, anchor)
        if before is None:
            raise FileNotFoundError(path)
        if not is_regular_unlinked(before):
            raise SyncError("expected a regular file without links")
        if before.st_size > limit:
            raise SyncError(f"file exceeds the {limit}-byte read limit")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(name, flags, dir_fd=anchor)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            revision = _revision(opened)
            if not is_regular_unlinked(opened) or _revision(before) != revision:
                raise SyncError("file changed while opening")
            content = stream.read(min(limit, opened.st_size) + 1)
            if len(content) > limit:
                raise SyncError(f"file exceeds the {limit}-byte read limit")
            if _revision(os.fstat(stream.fileno())) != revision or _revision(_entry_stat(name, anchor)) != revision:
                raise SyncError("file changed while reading")
            return content


class ProtectedPaths:
    def __init__(self, root: Path, cookie_path: str | None):
        self.cookie_paths = set()
        if cookie_path:
            configured = Path(cookie_path).absolute()
            for candidate in (configured, configured.resolve()):
                if candidate.is_relative_to(root):
                    self.cookie_paths.add(path_key(candidate.relative_to(root).as_posix()))

    def protected(self, path: str, *, git_project: bool = False) -> bool:
        return (
            any(
                fnmatchcase(part.casefold(), pattern.casefold())
                for part in path_parts(path) for pattern in _PRIVATE
                if not git_project or pattern not in _GIT_PROJECT_FILES
            )
            or path_key(path) in self.cookie_paths
        )


class IgnoreRules(ProtectedPaths):
    def __init__(self, root: Path, cookie_path: str | None):
        super().__init__(root, cookie_path)
        self.spec, ignored_digest = self._load(root / IGNORE_FILE, _DEFAULT_IGNORE)
        self.includes, included_digest = self._load(root / INCLUDE_FILE)
        self.fingerprint = (ignored_digest, included_digest, sorted(self.cookie_paths))

    @staticmethod
    def _load(path: Path, defaults: tuple[str, ...] = ()) -> tuple[GitIgnoreSpec, str | None]:
        try:
            content = read_regular(path, root=path.parent)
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
    root: Path, rules: IgnoreRules, *, tracked: Collection[str] | None = None,
    excluding: Collection[str] = (),
) -> Snapshot:
    snapshot = Snapshot()
    total = 0

    def walk(directory: Path) -> None:
        nonlocal total
        for path in sorted(directory.iterdir()):
            relative = path.relative_to(root).as_posix()
            mode = path.lstat()
            is_directory = stat.S_ISDIR(mode.st_mode)
            if relative in excluding or rules.ignored(relative, directory=is_directory):
                continue
            if is_directory and not is_reparse_point(mode):
                snapshot.add(relative, "directory")
                walk(path)
            elif is_regular_unlinked(mode):
                snapshot.add(relative, "file")
                if tracked is not None and relative not in tracked and not rules.allows_new(relative):
                    snapshot.unlisted.append(relative)
                else:
                    if mode.st_size > MAX_PROJECT_BYTES - total:
                        raise SyncError("local project exceeds the snapshot size limit")
                    content = read_regular(
                        root / relative, root=root, limit=min(MAX_FILE_BYTES, MAX_PROJECT_BYTES - total),
                    )
                    total += len(content)
                    snapshot.files[relative] = ProjectFile(content)
            else:
                snapshot.add(relative, "blocked")

    walk(root)
    return snapshot


def zip_snapshot(content: bytes, rules: IgnoreRules) -> Snapshot:
    if len(content) > MAX_ARCHIVE_BYTES:
        raise SyncError("compressed project ZIP exceeds the size limit")
    snapshot = Snapshot()
    seen: set[str] = set()
    total = 0
    files = {}
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ZIP_ENTRIES:
                raise SyncError("project ZIP contains too many entries")
            for entry in entries:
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
                    total += entry.file_size
                    if entry.file_size > MAX_FILE_BYTES or total > MAX_PROJECT_BYTES:
                        raise SyncError("project ZIP exceeds the expanded size limit")
                    files[path] = entry
            for path, entry in files.items():
                with archive.open(entry) as stream:
                    data = stream.read(entry.file_size + 1)
                if len(data) != entry.file_size:
                    raise SyncError("project ZIP entry size differs from its header")
                snapshot.files[path] = ProjectFile(data)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error, EOFError) as err:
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


def ensure_local_directory(root: Path, path: str) -> None:
    target = root.joinpath(*path_parts(path), "placeholder")
    with _workspace_entry(target, root, create_parents=True):
        pass


def local_file(root: Path, path: str) -> ProjectFile | None:
    try:
        return ProjectFile(read_regular(root.joinpath(*path_parts(path)), root=root))
    except FileNotFoundError:
        return None


def workspace_file(root: Path, path: str | Path, cookie_path: str | None = None) -> Path:
    """Validate an agent-selected file path without resolving aliases outside the root."""
    root = root.resolve()
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    if not candidate.is_relative_to(root):
        raise SyncError("path outside project root")
    relative = candidate.relative_to(root).as_posix()
    if ProtectedPaths(root, cookie_path).protected(relative) or any(
        part.casefold() in _LOCAL_TOOL_PRIVATE or part.casefold().startswith(".overleaf-tmp-")
        for part in path_parts(relative)
    ):
        raise SyncError("path is protected")
    target = local_target(root, relative)
    before = _entry_stat(target, None)
    if before is not None and not is_regular_unlinked(before):
        raise SyncError("expected a regular file without links")
    return target


@contextmanager
def atomic_output(
    target: Path,
    *,
    root: Path,
    check: Callable[[], None] | None = None,
    create_only: bool = False,
) -> Iterator[BinaryIO]:
    with _workspace_entry(target, root, create_parents=True) as (name, anchor):
        before = _entry_stat(name, anchor)
        if before is not None and (create_only or not is_regular_unlinked(before)):
            raise SyncError("output path already exists or is not a regular unlinked file")
        temporary = f".overleaf-tmp-{uuid4().hex}"
        scratch = temporary if anchor is not None else target.parent / temporary
        fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=anchor)
        try:
            with os.fdopen(fd, "wb") as stream:
                yield stream
                stream.flush()
                os.fsync(stream.fileno())
            if anchor is not None and not os.path.samestat(target.parent.lstat(), os.fstat(anchor)):
                raise SyncError("output directory changed during write")
            if anchor is None:
                local_target(root, target.relative_to(root).as_posix())
            if check is not None:
                check()
            if _revision(_entry_stat(name, anchor)) != _revision(before):
                raise SyncError("output file changed during write")
            if before is None:
                os.link(scratch, name, src_dir_fd=anchor, dst_dir_fd=anchor)
            else:
                os.replace(scratch, name, src_dir_fd=anchor, dst_dir_fd=anchor)
        finally:
            try:
                os.unlink(scratch, dir_fd=anchor)
            except FileNotFoundError:
                pass


def atomic_write(
    target: Path,
    content: bytes,
    *,
    root: Path,
    check: Callable[[], None] | None = None,
    create_only: bool = False,
) -> None:
    with atomic_output(target, root=root, check=check, create_only=create_only) as stream:
        stream.write(content)
