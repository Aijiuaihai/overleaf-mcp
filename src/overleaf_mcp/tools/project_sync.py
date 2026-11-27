"""Three-way synchronization for one local worktree and an Overleaf project ID."""

from __future__ import annotations

import difflib
import json
import re
import stat
import time
from collections import Counter
from contextlib import ExitStack, contextmanager, nullcontext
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
        self.remote_to_v: int | None = None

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
        self.remote_to_v = None
        try:
            payload = json.loads(read_regular(self.file, root=self.directory.parent))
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
        version = payload.get("remote_to_v")
        if type(version) is int and version >= 0:
            self.remote_to_v = version
        return files

    def save(self, base: dict[str, str]) -> None:
        self._check_directory()
        payload = {"version": _STATE_VERSION, "project_id": self.project_id, "files": base}
        if self.remote_to_v is not None:
            payload["remote_to_v"] = self.remote_to_v
        content = json.dumps(
            payload,
            sort_keys=True,
            indent=2,
        )
        atomic_write(self.file, (content + "\n").encode(), root=self.directory.parent)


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
        self.socket: olsync.ProjectSocket | None = None
        self.entities: dict[str, olsync.Entity] = {}
        self.socket_folders: dict[str, str] = {}
        self.expected_events: Counter[tuple] = Counter()
        self.setup_error: str | None = None

    def watch(self, stack: ExitStack) -> None:
        try:
            socket = stack.enter_context(olsync.ProjectSocket(self.session, self.project_id))
            self.socket_folders, self.entities = self._tree(socket.project)
        except SyncError as err:
            self.setup_error = str(err)
            return  # Planning can still use the verified ZIP and a one-shot tree.
        self.socket = socket

    def snapshot(self) -> Snapshot:
        return zip_snapshot(_data(olsync.download_project(self.session, self.project_id)), self.rules)

    def folders(self) -> dict[str, str]:
        if self.socket is not None:
            return self.socket_folders.copy()
        tree = _data(olsync._fetch_project_tree(self.session, self.project_id))
        return self._tree(tree)[0]

    def _tree(self, tree: dict) -> tuple[dict[str, str], dict[str, olsync.Entity]]:
        roots = tree.get("rootFolder")
        if not isinstance(roots, list) or len(roots) != 1:
            raise SyncError("Overleaf returned an unexpected root folder")
        folders: dict[str, str] = {}
        ids: set[str] = set()
        entities: dict[str, olsync.Entity] = {}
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
            for key, kind in (("docs", "doc"), ("fileRefs", "file")):
                items = folder.get(key, [])
                if not isinstance(items, list):
                    raise SyncError("invalid Overleaf project entities")
                for item in items:
                    child = child_path(item, path)
                    if self.rules.ignored(child):
                        continue
                    entity_id = item.get("_id")
                    if not isinstance(entity_id, str) or not olsync.valid_project_id(entity_id) or entity_id in ids:
                        raise SyncError("invalid or duplicate Overleaf file ID")
                    if child in entities:
                        raise SyncError("duplicate Overleaf file path")
                    layout.add(child, "file")
                    entities[child] = olsync.Entity(entity_id, kind)
                    ids.add(entity_id)
            for item in children:
                child = child_path(item, path)
                if not self.rules.ignored(child, directory=True):
                    visit(item, child)

        def child_path(item: Any, parent: str) -> str:
            name = item.get("name") if isinstance(item, dict) else None
            if not isinstance(name, str) or len(path_parts(name)) != 1:
                raise SyncError("invalid name in Overleaf tree")
            return f"{parent}/{name}" if parent else name

        visit(roots[0], "")
        return folders, entities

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
                if self.socket is not None:
                    self.socket_folders[child] = folder_id
                    self.expected_events[("reciveNewFolder", folders[parent], folder_id, name)] += 1
                folders[child] = folder_id
                expected_folders[child] = folder_id
                created = True
            parent = child
        if created and self.folders() != expected_folders:
            raise SyncError("remote target folder changed before upload")
        return folders[parent]

    def upload(self, path: str, file: ProjectFile, folder_id: str) -> olsync.Entity | None:
        return _data(olsync._upload_single_file(
            self.session, self.project_id, self.prepare_write(), folder_id, path_parts(path)[-1], file.content
        ))

    def read_entity(self, entity: olsync.Entity) -> tuple[ProjectFile, int | None]:
        if entity.kind == "file":
            return ProjectFile(_data(olsync.download_file(self.session, self.project_id, entity.id))), None
        if self.socket is None:
            raise SyncError("Overleaf document read requires an editor connection")
        doc = _data(self.socket.read_doc(entity.id))
        return ProjectFile(doc.content), doc.version

    def history(self) -> olsync.History:
        return _data(olsync.fetch_history(self.session, self.project_id))

    def verify_events(self) -> bool:
        if self.socket is None:
            return False
        unexpected = False
        for event in self.socket.changes():
            signal = _event_signature(event)
            if self.expected_events[signal] > 0:
                self.expected_events[signal] -= 1
            else:
                unexpected = True
        return not unexpected

    def expect_upload(
        self, path: str, parent: str, entity: olsync.Entity, previous: olsync.Entity | None,
        version: int | None,
    ) -> None:
        if previous == entity and entity.kind == "doc":
            self.expected_events[("otUpdateApplied", entity.id, version)] += 1
        elif previous != entity:
            if previous is not None:
                self.expected_events[("removeEntity", previous.id)] += 1
            name = path_parts(path)[-1]
            event = "reciveNewDoc" if entity.kind == "doc" else "reciveNewFile"
            self.expected_events[(event, parent, entity.id, name)] += 1
        self.entities[path] = entity


def _event_signature(event: olsync.ProjectEvent) -> tuple:
    args = event.args
    if event.name in {"reciveNewDoc", "reciveNewFile", "reciveNewFolder"} and len(args) >= 2:
        node = args[1]
        if isinstance(args[0], str) and isinstance(node, dict):
            entity_id, name = node.get("_id"), node.get("name")
            if isinstance(entity_id, str) and isinstance(name, str):
                return event.name, args[0], entity_id, name
    if event.name == "removeEntity" and args and isinstance(args[0], str):
        return event.name, args[0]
    if event.name == "otUpdateApplied" and args and isinstance(args[0], dict):
        change = args[0]
        if isinstance(change.get("doc"), str) and type(change.get("v")) is int:
            return event.name, change["doc"], change["v"]
    return (event.name,)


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


def _expected_history(
    history: olsync.History, before: olsync.History, path: str, old: olsync.Entity | None, entity: olsync.Entity,
) -> bool:
    cursor = before.head
    if not history.covers(cursor):
        return False
    updates = [item for item in history.updates if item.end > cursor]
    if not updates or any(item.origin != "upload" for item in updates):
        return False
    paths = set().union(*(item.paths for item in updates))
    earlier_paths = frozenset()
    if updates[0].start < cursor:
        preceding = before.updates[-1]
        # A History row may grow when adjacent uploads share an origin. Reuse
        # only the prefix previously observed with the same range start.
        if (preceding.start != updates[0].start or preceding.origin != updates[0].origin
                or not preceding.paths.issubset(updates[0].paths)
                or set(preceding.operations) != {op for op in updates[0].operations if op[0] < cursor}):
            return False
        earlier_paths = preceding.paths
    ops = sorted((v, kind, name, new) for item in updates for v, kind, name, new in item.operations
                 if v >= cursor)
    if old is None:
        return history.head == cursor + 1 and paths == earlier_paths and ops == [(cursor, "add", path, None)]
    if old == entity and entity.kind == "doc":
        return history.head == cursor + 1 and paths == earlier_paths | {path} and not ops
    return history.head == cursor + 2 and paths == earlier_paths and ops == [
        (cursor, "remove", path, None), (cursor + 1, "add", path, None),
    ]


@dataclass(frozen=True)
class PushReadback:
    file: ProjectFile | None
    snapshot: Snapshot | None
    reason: str | None = None

    @property
    def mode(self) -> str:
        return "single_file" if self.snapshot is None else "zip_fallback"


class PushChecks:
    def __init__(
        self, remote: RemoteProject, snapshot: Snapshot, folders: dict[str, str],
        data: dict, initial_history: olsync.History | None, saved_cursor: int | None,
    ):
        self.remote = remote
        self.snapshot = snapshot
        self.folders = folders
        self.data = data
        self.history_before = initial_history
        self.cursor = initial_history.head if initial_history is not None else None
        if remote.socket is None or initial_history is None:
            self.use_zip(remote.setup_error or "project tree or History unavailable during planning")
        elif set(remote.entities) != snapshot.files.keys():
            self.use_zip("project tree and planning ZIP contain different files")
        elif saved_cursor is not None and not initial_history.covers(saved_cursor):
            # The fresh planning ZIP establishes a new starting point when the old history is gone.
            self.mark_zip("saved History version is outside the returned window")
        else:
            data["verification_mode"] = "single_file"

    def mark_zip(self, reason: str) -> None:
        self.data["verification_mode"] = "zip_fallback"
        self.data.setdefault("verification_fallback", reason)

    def use_zip(self, reason: str) -> None:
        self.mark_zip(reason)
        self.cursor = None
        self.remote.socket = None

    def zip_guard(self, reason: str, *, conflict: bool = False) -> None:
        self.use_zip(reason)
        current = self.remote.snapshot()
        _same_remote(self.snapshot, current, self.data)
        if conflict or self.remote.folders() != self.folders:
            raise SyncError("remote project changed during sync; rerun sync status")

    def guard_signals(self) -> bool:
        try:
            history = self.remote.history()
            if history.head != self.cursor or not self.remote.verify_events():
                return False
            self.history_before = history
            return True
        except SyncError as err:
            self.zip_guard(f"could not check History or WebSocket before upload ({err})")
            return True

    def before(self, path: str) -> tuple[str, olsync.Entity | None, int | None]:
        parent = "/".join(path_parts(path)[:-1])
        needs_folder = parent not in self.folders
        if needs_folder and self.cursor is not None and not self.guard_signals():
            self.zip_guard("unexpected remote version or project event before folder creation", conflict=True)
        if self.cursor is None and needs_folder:
            _same_remote(self.snapshot, self.remote.snapshot(), self.data)
        folder_id = self.remote.ensure_parent(path, self.folders)
        if self.cursor is None:
            _same_remote(self.snapshot, self.remote.snapshot(), self.data)
            return folder_id, None, None

        entity = self.remote.entities.get(path)
        planned = self.snapshot.files.get(path)
        if (entity is None) != (planned is None) or path in self.folders:
            self.zip_guard("remote target changed type or path before upload", conflict=True)
        version = None
        if entity is not None:
            try:
                file, version = self.remote.read_entity(entity)
            except SyncError:
                self.zip_guard("could not read the existing remote file before upload")
                return folder_id, None, None
            if _digest(file) != _digest(planned):
                self.zip_guard("single-file content changed before upload", conflict=True)
        if not self.guard_signals():
            self.zip_guard("unexpected remote version or project event before upload", conflict=True)
        return folder_id, entity, version

    def _after_history(self, path: str, old: olsync.Entity | None, entity: olsync.Entity) -> str | None:
        try:
            for delay in (0, 0.25, 0.5):
                if delay:
                    time.sleep(delay)
                history = self.remote.history()
                if not self.remote.verify_events():
                    return "remote project changed during sync"
                if history.head != self.cursor:
                    if _expected_history(history, self.history_before, path, old, entity):
                        self.cursor = history.head
                        return None
                    return "unexpected Overleaf History update after upload"
        except SyncError as err:
            return f"could not check History or WebSocket after upload ({err})"
        return "Overleaf History has not recorded the upload yet"

    def readback(
        self, path: str, file: ProjectFile, folder: str, old: olsync.Entity | None, version: int | None,
        entity: olsync.Entity | None,
    ) -> PushReadback:
        reason = None
        if self.cursor is not None and entity is not None:
            self.remote.expect_upload(path, folder, entity, old, version)
            try:
                actual, doc_version = self.remote.read_entity(entity)
            except SyncError:
                actual, doc_version = None, None
            if doc_version is not None and old == entity and version is not None and doc_version != version + 1:
                reason = "unexpected Overleaf document version after upload"
            else:
                reason = self._after_history(path, old, entity)
            if reason is not None:
                self.use_zip(reason)
            elif _digest(actual) == file.digest:
                return PushReadback(actual, None)
            else:
                self.mark_zip("single-file read-back unavailable or did not match SHA-256")
        else:
            self.use_zip("upload metadata or single-file verification unavailable")
        current = self.remote.snapshot()
        return PushReadback(current.files.get(path), current, reason)

    def finish(self, path: str, content: ProjectFile, checked: Snapshot | None, reason: str | None) -> None:
        self.snapshot.add(path, "file")
        self.snapshot.files[path] = content
        if checked is not None:
            _same_remote(self.snapshot, checked, self.data)
            if self.remote.folders() != self.folders:
                raise SyncError("remote folders changed during sync; rerun sync status")
        if reason and reason.startswith(("unexpected", "remote project changed")):
            raise SyncError(f"{reason}; rerun sync status")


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
    initial_history: olsync.History | None,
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
    path = None
    operations = data["operations"]
    push = PushChecks(remote, previous, folders, data, initial_history, state.remote_to_v) if any(
        entry["state"] == "push" for entry in operations
    ) else None
    try:
        for operation in operations:
            path = operation["path"]
            direction = operation["state"]
            planned_local = local.files.get(path)
            _check_policy(root, cookie_path, rules)
            if direction == "push":
                _check_local(root, path, planned_local)
                folder_id, old, version = push.before(path)
                _check_local(root, path, planned_local)
                _check_policy(root, cookie_path, rules)
                receipt = remote.upload(path, planned_local, folder_id)
                readback = push.readback(path, planned_local, folder_id, old, version, receipt)
                if _digest(readback.file) != planned_local.digest:
                    data["verification_failed"] = _entry(path, base, local, readback.snapshot)
                    if receipt is not None and receipt.kind == "doc" and readback.file is not None and (
                        readback.file.content == planned_local.content.replace(b"\r\n", b"\n")
                    ):
                        data["verification_failed"]["reason"] = "crlf_normalized"
                        raise SyncError("Overleaf normalized CRLF to LF; convert the local document to LF before retrying")
                    raise SyncError("Overleaf read-back did not match the uploaded SHA-256")
                state.remote_to_v = push.cursor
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

                target = local_target(root, path)
                atomic_write(target, content.content, root=root, check=check, create_only=planned_local is None)
                _check_local(root, path, content)

            base[path] = content.digest
            state.save(base)
            completed = {"path": path, "action": direction, "sha256": content.digest}
            if direction == "push":
                completed["verification_mode"] = readback.mode
            data["completed"].append(completed)
            if direction == "push":
                push.finish(path, content, readback.snapshot, readback.reason)
                _check_local(root, path, planned_local)

        path = None
        if pull_snapshot is not None and operations[-1]["state"] == "pull":
            # The copied snapshot and its Base are already committed. A later
            # remote change affects freshness, rather than undoing the pull.
            try:
                fresh = remote.snapshot()
                fresh_folders = remote.folders()
                for folder in fresh_folders.keys() - {""}:
                    fresh.add(folder, "directory")
            except (SyncError, OSError) as err:
                data.update(consistent=None, post_pull_verification="unavailable", verification_error=str(err))
                return ok(data)
            try:
                _same_remote(previous, fresh, data)
            except SyncError:
                data.update(consistent=False, post_pull_verification="remote_changed")
                return ok(data)
            previous = fresh
            folders = fresh_folders
            data["post_pull_verification"] = "checked"

        for folder in folders.keys() - {""}:
            previous.add(folder, "directory")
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
            with olsync.open_session(auth.data) as session, ExitStack() as socket_stack:
                remote = RemoteProject(session, project_id, rules)
                initial_history = None
                if writing and (action in {"push", "project"} or (action == "resolve" and resolution.keep == "local")):
                    remote.watch(socket_stack)
                    if remote.socket is not None:
                        try:
                            initial_history = remote.history()
                        except SyncError as err:
                            remote.setup_error = str(err)
                            remote.socket = None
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
                if action in {"status", "verify", "pull", "project", "resolve"} or wants_push:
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
                    "consistent": None if folder_error else (
                        not namespace_conflicts(local, snapshot) and local.hashes() == snapshot.hashes()
                    ),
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
                if action == "verify" and folder_error:
                    return ToolResult(ok=False, data=data, error=folder_error)
                if not writing:
                    return ok(data)
                if conflicts:
                    return ToolResult(
                        ok=False, data=data, error="sync blocked by conflicts",
                        suggestion="Resolve the listed conflicts locally or in Overleaf and rerun dry-run.",
                    )
                if folder_error:
                    return ToolResult(ok=False, data=data, error=folder_error)
                if wants_push:
                    remote.prepare_write()
                else:
                    remote.socket = None  # The pull's final namespace check needs a fresh tree.
                return _apply(
                    root, state, base, rules, cookie_path, local, remote, snapshot, folders, data, initial_history,
                )
    except (SyncError, OSError) as err:
        return fail(str(err))
