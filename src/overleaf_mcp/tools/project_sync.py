"""Three-way synchronization for one local worktree and an Overleaf project ID."""

from __future__ import annotations

import difflib
import json
import re
import stat
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Literal

from filelock import FileLock, Timeout
from requests import Session

from overleaf_mcp.tools import olsync
from overleaf_mcp.tools.sync_files import (
    STATE_DIR,
    IgnoreRules,
    ProjectFile,
    Snapshot,
    SyncError,
    atomic_write,
    is_reparse_point,
    local_file,
    local_snapshot,
    local_target,
    namespace_conflicts,
    path_parts,
    read_regular,
    sha256,
    zip_snapshot,
)
from overleaf_mcp.types import ToolResult, fail, ok

SyncAction = Literal["status", "diff", "pull", "push", "project", "verify", "resolve"]
_STATE_VERSION = 1
_SHA256 = re.compile(r"[a-f0-9]{64}")
_TEXT_DIFF_BYTES = 128 * 1024
_TEXT_DIFF_LIMIT = 12000


@dataclass(frozen=True)
class ConflictResolution:
    keep: Literal["local", "remote"]
    expected_local_sha256: str
    expected_remote_sha256: str


class SyncState:
    def __init__(self, root: Path, project_id: str):
        self.directory = root / STATE_DIR
        self.file = self.directory / "state.json"
        self.project_id = project_id

    def _check_directory(self) -> None:
        try:
            info = self.directory.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode) or is_reparse_point(info):
            raise SyncError(f"{STATE_DIR} is not a regular directory")

    @contextmanager
    def lock(self) -> Iterator[None]:
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self._check_directory()
        path = self.directory / "lock"
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or is_reparse_point(info):
                raise SyncError("invalid local sync lock")
        try:
            with FileLock(path, timeout=0, mode=0o600):
                yield
        except Timeout as err:
            raise SyncError("another sync is writing this worktree") from err

    def load(self) -> dict[str, str]:
        self._check_directory()
        try:
            payload = json.loads(read_regular(self.file))
        except FileNotFoundError:
            return {}
        except (ValueError, SyncError) as err:
            raise SyncError("could not read local sync state") from err
        if not isinstance(payload, dict) or payload.get("version") != _STATE_VERSION:
            raise SyncError("unsupported local sync state format")
        if payload.get("project_id") != self.project_id:
            raise SyncError("this worktree is already bound to a different Project ID")
        files = payload.get("files")
        if not isinstance(files, dict) or not all(
            isinstance(digest, str) and _SHA256.fullmatch(digest) for digest in files.values()
        ):
            raise SyncError("invalid hashes in local sync state")
        for path in files:
            path_parts(path)
        return files

    def save(self, base: dict[str, str]) -> None:
        self._check_directory()
        content = json.dumps(
            {"version": _STATE_VERSION, "project_id": self.project_id, "files": base},
            sort_keys=True,
            indent=2,
        )
        atomic_write(self.file, (content + "\n").encode())


def _data(result: ToolResult):
    if not result.ok:
        raise SyncError(result.error)
    return result.data


class RemoteProject:
    def __init__(self, session: Session, project_id: str, rules: IgnoreRules):
        self.session = session
        self.project_id = project_id
        self.rules = rules
        self.csrf: str | None = None

    def snapshot(self) -> Snapshot:
        return zip_snapshot(_data(olsync.download_project(self.session, self.project_id)), self.rules)

    def folders(self) -> dict[str, str]:
        tree = _data(olsync._fetch_project_tree(self.session, self.project_id))
        roots = tree.get("rootFolder")
        if not isinstance(roots, list) or len(roots) != 1:
            raise SyncError("Overleaf returned an unexpected root folder")
        folders: dict[str, str] = {}
        ids: set[str] = set()
        layout = Snapshot()

        def visit(folder: Any, path: str) -> None:
            if not isinstance(folder, dict):
                raise SyncError("invalid folder in Overleaf tree")
            folder_id = folder.get("_id")
            children = folder.get("folders", [])
            if (
                not isinstance(folder_id, str)
                or not olsync.valid_project_id(folder_id)
                or folder_id in ids
                or path in folders
                or not isinstance(children, list)
            ):
                raise SyncError("invalid or duplicate folder in Overleaf tree")
            if path:
                layout.add(path, "directory")
            folders[path] = folder_id
            ids.add(folder_id)
            for item in children:
                name = item.get("name") if isinstance(item, dict) else None
                if not isinstance(name, str) or len(path_parts(name)) != 1:
                    raise SyncError("invalid folder name in Overleaf tree")
                child = f"{path}/{name}" if path else name
                if not self.rules.ignored(child, directory=True):
                    visit(item, child)

        visit(roots[0], "")
        return folders

    def prepare_write(self) -> str:
        if self.csrf is None:
            self.csrf = _data(olsync._fetch_fresh_csrf(self.session, self.project_id))
        return self.csrf

    def ensure_parent(self, path: str, expected_folders: dict[str, str]) -> str:
        parts = path_parts(path)[:-1]
        folders = self.folders()
        ancestors = [""] + ["/".join(parts[:index]) for index in range(1, len(parts) + 1)]
        if folders != expected_folders:
            raise SyncError("remote folders changed since planning; rerun sync status")
        parent = ""
        created = False
        for name, child in zip(parts, ancestors[1:], strict=True):
            if child not in folders:
                folder_id = _data(
                    olsync._create_folder(
                        self.session, self.project_id, self.prepare_write(), folders[parent], name
                    )
                )
                folders[child] = folder_id
                expected_folders[child] = folder_id
                created = True
            parent = child
        if created and self.folders() != expected_folders:
            raise SyncError("remote target folder changed before upload")
        return folders[parent]

    def upload(self, path: str, file: ProjectFile, folder_id: str) -> None:
        name = path_parts(path)[-1]
        success, message = olsync._upload_single_file(
            self.session, self.project_id, self.prepare_write(), folder_id, name, file.content
        )
        if not success:
            raise SyncError(message)


def _digest(file: ProjectFile | None) -> str | None:
    return file.digest if file is not None else None


def _change(base: str | None, local: str | None, remote: str | None) -> str:
    if local == remote:
        return "equal"
    if base is not None and (local is None or remote is None):
        return "deletion_held" if base in (local, remote) else "conflict"
    if remote == base:
        return "push"
    if local == base:
        return "pull"
    return "conflict"


def _entry(path: str, base: dict[str, str], local: Snapshot, remote: Snapshot) -> dict:
    base_hash = base.get(path)
    local_hash = _digest(local.files.get(path))
    remote_hash = _digest(remote.files.get(path))
    return {
        "path": path,
        "state": _change(base_hash, local_hash, remote_hash),
        "base_sha256": base_hash,
        "local_sha256": local_hash,
        "remote_sha256": remote_hash,
    }


def _text_diff(path: str, local: ProjectFile | None, remote: ProjectFile | None) -> dict:
    left = local.content if local else b""
    right = remote.content if remote else b""
    if len(left) + len(right) > _TEXT_DIFF_BYTES:
        return {"diff": None, "diff_reason": "file_too_large"}
    try:
        if b"\0" in left or b"\0" in right:
            raise ValueError("binary")
        local_text = left.decode("utf-8").splitlines(keepends=True)
        remote_text = right.decode("utf-8").splitlines(keepends=True)
    except (UnicodeError, ValueError):
        return {"diff": None, "diff_reason": "binary_or_non_utf8"}
    raw = difflib.unified_diff(
        remote_text, local_text,
        fromfile=f"remote/{path}" if remote else "/dev/null",
        tofile=f"local/{path}" if local else "/dev/null",
    )
    lines: list[str] = []
    length = 0
    for line in raw:
        formatted = line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        if length + len(formatted) > _TEXT_DIFF_LIMIT:
            return {"diff": "".join(lines), "diff_truncated": True}
        lines.append(formatted)
        length += len(formatted)
    return {"diff": "".join(lines)}


def _planned_folders(operations: list[dict], folders: dict[str, str]) -> list[str]:
    missing = set()
    for entry in operations:
        if entry["state"] == "push":
            parts = path_parts(entry["path"])
            missing.update(
                parent for index in range(1, len(parts))
                if (parent := "/".join(parts[:index])) not in folders
            )
    return sorted(missing, key=lambda path: (path.count("/"), path))


def _plan_id(
    root: Path,
    data: dict,
    base: dict[str, str],
    rules: IgnoreRules,
    local: Snapshot,
    remote: Snapshot,
    folders: dict[str, str],
) -> str:
    # Hash only canonical inputs, independent of the dry-run flag and diff formatting.
    material = {
        "format": 1,
        "root": str(root),
        "project_id": data["project_id"],
        "action": data["action"],
        "paths": data["paths"],
        "base": base,
        "local_layout": local.layout,
        "remote_layout": remote.layout,
        "files": data["files"],
        "operations": data["operations"],
        "folders": folders,
        "folders_to_create": data["folders_to_create"],
        "rules": rules.fingerprint,
    }
    return sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode())


def _check_policy(root: Path, cookie_path: str | None, rules: IgnoreRules) -> None:
    if IgnoreRules(root, cookie_path).fingerprint != rules.fingerprint:
        raise SyncError("sync rules changed since planning")


def _check_local(root: Path, path: str, expected: ProjectFile | None) -> None:
    if _digest(local_file(root, path)) != _digest(expected):
        raise SyncError(f"local file changed since planning: {path}")


def _same_remote(before: Snapshot, after: Snapshot, data: dict) -> None:
    old, new = before.hashes(), after.hashes()
    changed = sorted(path for path in old.keys() | new.keys() if old.get(path) != new.get(path))
    if changed:
        data["concurrent_remote_changes"] = [
            {"path": path, "expected_sha256": old.get(path), "remote_sha256": new.get(path)}
            for path in changed
        ]
        raise SyncError("remote content changed during sync; rerun sync status")


def _apply(
    root: Path,
    state: SyncState,
    base: dict[str, str],
    rules: IgnoreRules,
    cookie_path: str | None,
    local: Snapshot,
    remote: RemoteProject,
    previous: Snapshot,
    folders: dict[str, str],
    data: dict,
) -> ToolResult[dict]:
    _check_policy(root, cookie_path, rules)
    for entry in data["files"]:
        if entry["state"] == "equal":
            if entry["local_sha256"] is None:
                base.pop(entry["path"], None)
            else:
                base[entry["path"]] = entry["local_sha256"]
    state.save(base)

    data["completed"] = []
    pull_snapshot = None
    next_folder_id = None
    next_folder_error = None
    path = None
    operations = data["operations"]
    try:
        for index, operation in enumerate(operations):
            path = operation["path"]
            direction = operation["state"]
            planned_local = local.files.get(path)
            _check_policy(root, cookie_path, rules)
            if direction == "push":
                if next_folder_error is not None:
                    raise next_folder_error
                if next_folder_id is None:
                    parent = "/".join(path_parts(path)[:-1])
                    if parent not in folders:
                        _check_local(root, path, planned_local)
                        _same_remote(previous, remote.snapshot(), data)
                    folder_id = remote.ensure_parent(path, folders)
                    current = remote.snapshot()
                    _same_remote(previous, current, data)
                else:
                    folder_id, current = next_folder_id, previous
                    next_folder_id = None
                if current.layout.get(path) == "directory":
                    raise SyncError(f"remote target became a directory: {path}")
                _check_local(root, path, planned_local)
                _check_policy(root, cookie_path, rules)

                remote.upload(path, planned_local, folder_id)

                # For an existing next parent, resolve its ID before fetching this
                # read-back. The same fresh ZIP can then guard the next upload.
                if index + 1 < len(operations):
                    upcoming = operations[index + 1]["path"]
                    parent = "/".join(path_parts(upcoming)[:-1])
                    if parent in folders:
                        try:
                            next_folder_id = remote.ensure_parent(upcoming, folders)
                        except (SyncError, OSError) as err:
                            # Finish verifying the upload already sent before stopping.
                            next_folder_error = err
                verified = remote.snapshot()
                if _digest(verified.files.get(path)) != planned_local.digest:
                    data["verification_failed"] = _entry(path, base, local, verified)
                    raise SyncError("Overleaf read-back did not match the uploaded SHA-256")
                previous.files[path] = planned_local
                content = planned_local
            else:
                if pull_snapshot is None:
                    pull_snapshot = remote.snapshot()
                    _same_remote(previous, pull_snapshot, data)
                content = pull_snapshot.files[path]
                _check_local(root, path, planned_local)

                def check() -> None:
                    _check_policy(root, cookie_path, rules)
                    _check_local(root, path, planned_local)

                target = local_target(root, path, create_parents=True)
                atomic_write(target, content.content, check=check, create_only=planned_local is None)
                _check_local(root, path, content)

            base[path] = content.digest
            state.save(base)
            data["completed"].append({"path": path, "action": direction, "sha256": content.digest})
            if direction == "push":
                _same_remote(previous, verified, data)
                _check_local(root, path, planned_local)
                previous = verified

        path = None
        if pull_snapshot is not None and not folders:
            _same_remote(previous, remote.snapshot(), data)
        latest_local = local_snapshot(root, rules, tracked=base.keys() | previous.files.keys())
        data["consistent"] = (
            latest_local.hashes() == previous.hashes()
            and not namespace_conflicts(latest_local, previous)
        )
    except (SyncError, OSError) as err:
        data["stopped_at"] = path
        return ToolResult(
            ok=False, data=data, error=str(err),
            suggestion="Review sync_status and sync_diff, then retry from the verified state.",
        )
    return ok(data)


def sync(
    root: Path,
    project_id: str | None,
    cookie_path: str | None,
    action: SyncAction,
    *,
    dry_run: bool | None = None,
    expected_plan_id: str | None = None,
    path: str | None = None,
    paths: list[str] | None = None,
    resolution: ConflictResolution | None = None,
) -> ToolResult[dict]:
    if not isinstance(project_id, str) or not olsync.valid_project_id(project_id):
        return fail("OVERLEAF_PROJECT_ID must be a 24-character lowercase hexadecimal Project ID")
    root = root.resolve()
    state = SyncState(root, project_id)
    sync_action = action in {"pull", "push", "project", "resolve"}
    if dry_run is None:
        dry_run = sync_action
    writing = sync_action and not dry_run
    if writing and not (expected_plan_id and _SHA256.fullmatch(expected_plan_id)):
        return fail(
            "expected_plan_id from a dry-run is required",
            "Preview with dry_run=true and pass its plan_id to the same tool.",
        )
    try:
        selected = sorted(set(paths)) if paths is not None else None
        if selected == []:
            return fail("paths must contain at least one project-relative file path")
        for name in selected or ():
            path_parts(name)
        if action == "resolve" and (
            selected is None or len(selected) != 1 or resolution is None
            or resolution.keep not in {"local", "remote"}
            or not _SHA256.fullmatch(resolution.expected_local_sha256)
            or not _SHA256.fullmatch(resolution.expected_remote_sha256)
        ):
            return fail("resolving needs one path, a side to keep, and both expected SHA-256 hashes")
        state.load()
        auth = olsync._load_auth(cookie_path, root)
        if not auth.ok:
            return auth
        with state.lock() if writing else nullcontext():
            base = state.load()
            rules = IgnoreRules(root, cookie_path)
            if (path is not None and rules.ignored(path)) or any(
                rules.ignored(name) for name in selected or ()
            ):
                return fail("path is excluded from sync")
            with olsync.open_session(auth.data) as session:
                remote = RemoteProject(session, project_id, rules)
                snapshot = remote.snapshot()
                local = local_snapshot(root, rules, tracked=base.keys() | snapshot.files.keys())
                managed = {
                    name for name in base.keys() | local.files.keys() | snapshot.files.keys()
                    if not rules.ignored(name)
                }
                if selected is not None and not managed.issuperset(selected):
                    return fail("some selected paths are not managed", "Check sync_status first.")
                entries = [_entry(name, base, local, snapshot) for name in (selected or sorted(managed))]
                directions = {
                    "status": {"pull", "push"},
                    "project": {"pull", "push"},
                    "pull": {"pull"},
                    "push": {"push"},
                }.get(action, set())
                operations = [
                    entry for direction in ("pull", "push") if direction in directions
                    for entry in entries if entry["state"] == direction
                ]
                resolution_diff = None
                if action == "resolve" and resolution is not None:
                    entry = entries[0]
                    name = entry["path"]
                    resolution_diff = {
                        **entry, **_text_diff(name, local.files.get(name), snapshot.files.get(name)),
                        "keep": resolution.keep,
                    }
                    if (
                        entry["state"] != "conflict"
                        or entry["local_sha256"] != resolution.expected_local_sha256
                        or entry["remote_sha256"] != resolution.expected_remote_sha256
                    ):
                        return ToolResult(
                            ok=False, error="the reviewed two-sided conflict no longer matches",
                            data={"project_id": project_id, "resolution": resolution_diff},
                            suggestion="Read sync_diff for this file again.",
                        )
                    direction = "push" if resolution.keep == "local" else "pull"
                    operations = [{**entry, "state": direction}]

                folders = {}
                wants_push = any(entry["state"] == "push" for entry in operations)
                folder_error = None
                if action == "status" or wants_push:
                    try:
                        folders = remote.folders()
                        for folder in folders.keys() - {""}:
                            snapshot.add(folder, "directory")
                    except SyncError as err:
                        folder_error = str(err)
                conflicts = namespace_conflicts(local, snapshot, selected)
                for entry in entries:
                    name = entry["path"]
                    if entry["state"] != "conflict" or resolution_diff is not None:
                        continue
                    conflicts.append({
                        **entry, **_text_diff(name, local.files.get(name), snapshot.files.get(name))
                    })
                data = {
                    "project_id": project_id,
                    "action": action,
                    "dry_run": dry_run,
                    "paths": selected,
                    "files": entries,
                    "operations": operations,
                    "folders_to_create": (
                        None if folder_error else _planned_folders(operations, folders)
                    ),
                    "folder_query_error": folder_error,
                    "remote_directories": sorted(
                        name for name, kind in snapshot.layout.items() if kind == "directory"
                    ),
                    "conflicts": conflicts,
                    "unlisted_local_files": local.unlisted,
                    "held_deletions": [entry for entry in entries if entry["state"] == "deletion_held"],
                    "consistent": not conflicts and local.hashes() == snapshot.hashes(),
                }
                if resolution_diff is not None:
                    data["resolution"] = resolution_diff
                if sync_action:
                    data["plan_id"] = _plan_id(root, data, base, rules, local, snapshot, folders)
                if writing and data["plan_id"] != expected_plan_id:
                    return ToolResult(
                        ok=False, data=data, error="sync plan changed since preview",
                        suggestion="Run a new dry-run and review it before applying.",
                    )
                if action == "diff":
                    data["files"] = [
                        {**entry, **_text_diff(name, local.files.get(name), snapshot.files.get(name))}
                        for entry in entries
                        if (name := entry["path"]) == path or (path is None and entry["state"] != "equal")
                    ]
                if not writing:
                    return ok(data)
                if conflicts:
                    return ToolResult(
                        ok=False, data=data, error="sync blocked by conflicts",
                        suggestion="Resolve the listed conflicts locally or in Overleaf and rerun dry-run.",
                    )
                if wants_push:
                    if folder_error:
                        return ToolResult(ok=False, data=data, error=folder_error)
                    remote.prepare_write()
                return _apply(root, state, base, rules, cookie_path, local, remote, snapshot, folders, data)
    except (SyncError, OSError) as err:
        return fail(str(err))
