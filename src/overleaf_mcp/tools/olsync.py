"""HTTP and WebSocket transport for Overleaf's authenticated web editor."""
from __future__ import annotations

import asyncio
import html
import json
import math
import pickle
import re
import ssl
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Thread
from typing import Any, Literal

import requests
import websockets
from requests import exceptions as http_errors
from websockets.asyncio.client import connect as websocket_connect

from overleaf_mcp.tools.sync_files import MAX_ARCHIVE_BYTES, MAX_FILE_BYTES, SyncError, path_parts
from overleaf_mcp.types import ToolResult, fail, ok

_PROJECT_LIST_URL = "https://www.overleaf.com/user/projects"
_DOWNLOAD_URL = "https://www.overleaf.com/project/{}/download/zip"
_UPLOAD_URL = "https://www.overleaf.com/project/{}/upload"
_EDITOR_URL = "https://www.overleaf.com/project/{}"
_FOLDER_URL = _EDITOR_URL + "/folder"
_FILE_URL = _EDITOR_URL + "/file/{}"
_UPDATES_URL = _EDITOR_URL + "/updates"
_PROJECT_ID = re.compile(r"[0-9a-f]{24}")
_CSRF_RE = re.compile(r'<meta name="ol-csrfToken" content="([^"]+)"')
_USER_AGENT = "Mozilla/5.0 overleaf-mcp"
_MAX_HISTORY_BYTES = 2 * 1024 * 1024

class _CookieUnpickler(pickle.Unpickler):
    """Read the data-only legacy .olauth format without executing pickle globals."""

    def find_class(self, module: str, name: str) -> Any:
        raise pickle.UnpicklingError("unsupported cookie value")


def valid_project_id(project_id: str) -> bool:
    return bool(_PROJECT_ID.fullmatch(project_id))


def _default_cookie_path(project_root: Path) -> Path:
    """Match overleaf-sync's default: `.olauth` in the sync dir."""
    return project_root / ".olauth"


def _load_auth(cookie_path: str | None, project_root: Path) -> ToolResult[dict[str, Any]]:
    path = Path(cookie_path) if cookie_path else _default_cookie_path(project_root)
    if not path.exists():
        return fail(
            f"overleaf cookie not found at {path}",
            "Run `ols login` in the project root to create it.",
        )
    try:
        with path.open("rb") as fh:
            data = _CookieUnpickler(fh).load()
    except (OSError, ValueError, EOFError, OverflowError, pickle.UnpicklingError):
        return fail("failed to read Overleaf cookie file", "Run `ols login` again.")
    cookies = data.get("cookie") if isinstance(data, dict) else None
    if not isinstance(cookies, dict) or not cookies or not all(
        isinstance(key, str) and isinstance(value, str)
        and re.fullmatch(r"[a-zA-Z0-9_!#$%&'*+.^`|~-]+", key)
        and all(32 < ord(char) < 127 and char not in ";," for char in value)
        for key, value in cookies.items()
    ):
        return fail(f"unexpected cookie format at {path}")
    return ok(data)


def _list_projects_json(auth: dict[str, Any]) -> ToolResult[list[dict[str, Any]]]:
    """Query Overleaf's current /user/projects endpoint (returns JSON)."""
    try:
        resp = requests.get(
            _PROJECT_LIST_URL,
            cookies=auth["cookie"],
            headers={"Accept": "application/json", "User-Agent": "overleaf-mcp"},
            timeout=20,
            allow_redirects=False,
        )
    except requests.RequestException:
        return fail("network error contacting Overleaf")
    if resp.status_code != 200:
        return fail(
            f"/user/projects returned {resp.status_code}",
            "Your `ols login` session may have expired — run `ols login` again.",
        )
    try:
        payload = resp.json()
    except ValueError:
        return fail("Overleaf returned non-JSON for /user/projects")
    projects = payload.get("projects") if isinstance(payload, dict) else None
    if not isinstance(projects, list) or any(not isinstance(item, dict) for item in projects):
        return fail("unexpected payload from /user/projects")
    return ok(projects)


def olsync_list_projects(
    project_root: Path,
    cookie_path: str | None = None,
) -> ToolResult[dict[str, Any]]:
    """Return names and IDs of projects visible to the logged-in account."""
    auth_r = _load_auth(cookie_path, project_root)
    if not auth_r.ok:
        return auth_r
    list_r = _list_projects_json(auth_r.data)
    if not list_r.ok:
        return list_r
    return ok(
        {
            "projects": [
                {
                    "name": p.get("name"),
                    "id": p.get("_id"),
                    "access_level": p.get("accessLevel"),
                }
                for p in list_r.data
            ]
        }
    )


def olsync_login_instructions() -> ToolResult[dict[str, Any]]:
    """Return manual login steps (login is interactive, not automatable)."""
    import shutil as _shutil

    ols_path = _shutil.which("ols")
    return ok(
        {
            "instructions": [
                "1. Open a terminal.",
                "2. `cd` into the directory you set as OVERLEAF_PROJECT_ROOT.",
                "3. Run: ols login",
                "4. A Qt browser window opens. Sign into Overleaf.",
                "5. The window closes itself; .olauth is written into the current dir.",
                "6. Use olsync_list_projects to find the ID and set OVERLEAF_PROJECT_ID.",
            ],
            "ols_binary_path": ols_path,
            "note": (
                "Login is interactive and cannot be driven from inside an MCP. "
                "The overleaf-mcp then reads the cookie file directly — it does "
                "not invoke the `ols` CLI for list/pull/download."
            ),
        }
    )


def _retry_after(response: requests.Response) -> float | None:
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return None
    try:
        if value.isascii() and value.isdecimal():
            return float(int(value))
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, (when - datetime.now(UTC)).total_seconds())
    except (OverflowError, TypeError, ValueError):
        return None


def _http_error(operation: str, response: requests.Response) -> str:
    message = f"{operation} returned HTTP {response.status_code}"
    if response.status_code == 429:
        delay = _retry_after(response)
        if delay is not None:
            return f"{message} (retry after {math.ceil(delay)}s)"
        return f"{message} (rate limited, try again later)"
    return message


def download_project(session: requests.Session, project_id: str) -> ToolResult[bytes]:
    retry_budget = 10.0
    for attempt in range(3):
        try:
            with session.get(
                _DOWNLOAD_URL.format(project_id), timeout=120, allow_redirects=False, stream=True,
            ) as response:
                if response.status_code == 200:
                    size = response.headers.get("Content-Length", "")
                    if size.isascii() and size.isdecimal() and (
                        len(size) > 12 or int(size) > MAX_ARCHIVE_BYTES
                    ):
                        return fail("compressed project ZIP exceeds the download size limit")
                    data = bytearray()
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if len(chunk) > MAX_ARCHIVE_BYTES - len(data):
                            return fail("compressed project ZIP exceeds the download size limit")
                        data.extend(chunk)
                    if not data:
                        return fail("Overleaf returned an empty project ZIP")
                    return ok(bytes(data))

                error = _http_error("Overleaf ZIP download", response)
                if response.status_code != 429 or attempt == 2:
                    return fail(error)
                delay = _retry_after(response)
                delay = float(2 ** attempt) if delay is None else max(0.25, delay)
        except http_errors.SSLError:
            return fail("Overleaf ZIP download failed (TLS error)")
        except (http_errors.ConnectionError, http_errors.Timeout, http_errors.ChunkedEncodingError) as err:
            error = f"Overleaf ZIP download failed ({type(err).__name__})"
            delay = float(2 ** attempt)
        except requests.RequestException as err:
            return fail(f"Overleaf ZIP download failed ({type(err).__name__})")
        if attempt == 2 or delay > retry_budget:
            return fail(error)
        retry_budget -= delay
        time.sleep(delay)
    return fail("Overleaf ZIP download retry budget exhausted")


def _fetch_fresh_csrf(session: requests.Session, project_id: str) -> ToolResult[str]:
    try:
        response = session.get(_EDITOR_URL.format(project_id), timeout=20, allow_redirects=False)
    except requests.RequestException:
        return fail("could not reach Overleaf editor page")
    if response.status_code != 200:
        return fail(f"Overleaf editor returned HTTP {response.status_code}; check login and access")
    match = _CSRF_RE.search(response.text)
    if not match:
        return fail("could not extract CSRF token from Overleaf editor")
    return ok(html.unescape(match[1]))


def _websocket_tls_context(session: requests.Session, url: str) -> ssl.SSLContext:
    """Use the same CA bundle as the HTTPS session that negotiated this socket."""
    verify = session.merge_environment_settings(url, {}, None, None, None)["verify"]
    if not verify:
        raise ValueError("WebSocket requires TLS certificate verification")
    ca_path = requests.certs.where() if verify is True else verify
    if Path(ca_path).is_dir():
        return ssl.create_default_context(capath=ca_path)
    return ssl.create_default_context(cafile=ca_path)


class _SameOriginSocket(websocket_connect):
    def process_redirect(self, exc):
        return exc  # This connection carries the editor's session cookie.


@dataclass(frozen=True)
class Entity:
    id: str
    kind: Literal["doc", "file"]


@dataclass(frozen=True)
class Document:
    content: bytes
    version: int


@dataclass(frozen=True)
class ProjectEvent:
    name: str
    args: list


_CHANGE_EVENTS = {
    "reciveNewDoc", "reciveNewFile", "reciveNewFolder", "removeEntity",
    "reciveEntityRename", "reciveEntityMove", "otUpdateApplied",
    "docRemoved", "docChanged", "fileChanged", "entityUpdated", "projectRenamed",
}


class ProjectSocket:
    """An editor connection with a background receiver for heartbeats and changes."""

    def __init__(self, session: requests.Session, project_id: str):
        if not valid_project_id(project_id):
            raise SyncError("invalid Overleaf Project ID")
        self.session = session
        self.project_id = project_id
        self.loop = asyncio.new_event_loop()
        self.thread = Thread(target=self.loop.run_forever, daemon=True)
        self.stack = AsyncExitStack()
        self.acks: dict[int, asyncio.Future] = {}
        self.events: list[ProjectEvent] = []
        self.failure: str | None = None
        self.token = 0
        self.receiver: asyncio.Task | None = None

    def _call(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()

    def __enter__(self):
        self.thread.start()
        try:
            self.project = self._call(self._open())
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_exc):
        try:
            self._call(self._close())
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join()
            self.loop.close()

    async def _close(self):
        if self.receiver is not None:
            self.receiver.cancel()
            await asyncio.gather(self.receiver, return_exceptions=True)
        await self.stack.aclose()

    async def _open(self) -> dict:
        transient = (ConnectionError, requests.ConnectionError, websockets.ConnectionClosed)
        for attempt in range(2):
            try:
                self.socket = await self.stack.enter_async_context(self._handshake())
                async with asyncio.timeout(15):
                    while True:
                        packet = await self.socket.recv()
                        event = await self._event(packet)
                        if event is None or event.name != "joinProjectResponse":
                            continue
                        envelope = event.args[0] if event.args else None
                        project = envelope.get("project") if isinstance(envelope, dict) else None
                        if not isinstance(project, dict) or project.get("_id", self.project_id) != self.project_id:
                            raise SyncError("unexpected project in Overleaf tree response")
                        self.receiver = asyncio.create_task(self._listen())
                        return project
            except (ssl.SSLCertVerificationError, http_errors.SSLError) as err:
                raise SyncError("Overleaf project-tree connection failed (TLS error)") from err
            except transient as err:
                await self.stack.aclose()
                if attempt:
                    raise SyncError("Overleaf project-tree connection dropped again after a read-only retry") from err
                await asyncio.sleep(1)
            except TimeoutError as err:
                raise SyncError("timed out waiting for Overleaf project tree") from err
            except (OSError, ValueError, requests.RequestException, websockets.WebSocketException) as err:
                raise SyncError("could not read Overleaf project tree over WebSocket") from err

    def _handshake(self):
        handshake_url = "https://www.overleaf.com/socket.io/1/"
        response = self.session.get(
            handshake_url, params={"projectId": self.project_id}, timeout=15, allow_redirects=False,
        )
        handshake = response.text.strip().split(":")
        if (
            response.status_code != 200 or len(handshake) != 4
            or not re.fullmatch(r"[A-Za-z0-9_-]+", handshake[0])
            or "websocket" not in handshake[3].split(",")
        ):
            raise SyncError(f"unexpected Overleaf Socket.IO handshake (HTTP {response.status_code})")
        socket_path = handshake_url + "websocket/" + handshake[0]
        request = self.session.prepare_request(requests.Request("GET", socket_path))
        return _SameOriginSocket(
            socket_path.replace("https:", "wss:", 1),
            additional_headers={"Cookie": request.headers.get("Cookie", "")},
            origin="https://www.overleaf.com", user_agent_header=_USER_AGENT,
            ssl=_websocket_tls_context(self.session, socket_path), open_timeout=15,
            close_timeout=2, max_size=2 * MAX_FILE_BYTES,
        )

    async def _event(self, packet: str | bytes) -> ProjectEvent | None:
        if not isinstance(packet, str):
            return None
        kind = packet.partition(":")[0]
        if kind == "2":
            await self.socket.send("2::")
        elif kind == "0":
            raise SyncError("Overleaf disconnected before sending the project tree or document")
        elif kind == "7":
            raise SyncError("Overleaf rejected the project-tree request or the document request")
        if not packet.startswith("5:::"):
            return None
        event = json.loads(packet[4:])
        if not isinstance(event, dict) or not isinstance(event.get("name"), str):
            raise SyncError("invalid Overleaf Socket.IO event")
        args = event.get("args", [])
        if not isinstance(args, list):
            raise SyncError("invalid Overleaf Socket.IO event arguments")
        if event["name"] == "connectionRejected":
            raise SyncError("Overleaf rejected the project-tree request")
        return ProjectEvent(event["name"], args)

    async def _listen(self) -> None:
        try:
            while True:
                packet = await self.socket.recv()
                if isinstance(packet, str) and packet.startswith("6:::"):
                    number, sep, payload = packet[4:].partition("+")
                    if sep and number.isascii() and number.isdecimal() and len(number) <= 10:
                        wait = self.acks.get(int(number))
                        if wait is not None and not wait.done():
                            wait.set_result(json.loads(payload))
                    continue
                event = await self._event(packet)
                if event is not None and event.name in _CHANGE_EVENTS:
                    if len(self.events) >= 512:
                        raise SyncError("too many Overleaf project changes to verify")
                    self.events.append(event)
        except (OSError, ValueError, SyncError, websockets.WebSocketException):
            self.failure = "Overleaf project WebSocket lost its change stream"
            for wait in self.acks.values():
                if not wait.done():
                    wait.set_exception(SyncError(self.failure))

    async def _rpc(self, name: str, *args) -> list:
        if self.failure:
            raise SyncError(self.failure)
        self.token += 1
        token = self.token
        future = self.loop.create_future()
        self.acks[token] = future
        try:
            event = json.dumps({"name": name, "args": args}, separators=(",", ":"))
            async with asyncio.timeout(12):
                await self.socket.send(f"5:{token}+::{event}")
                response = await future
        finally:
            del self.acks[token]
        if not isinstance(response, list) or (response and response[0] is not None):
            raise SyncError(f"Overleaf {name} did not acknowledge the document")
        return response

    async def _read_doc(self, doc_id: str) -> Document:
        if not valid_project_id(doc_id):
            raise SyncError("invalid Overleaf document ID")
        response = await self._rpc("joinDoc", doc_id, -1, {})
        try:
            if (
                len(response) < 3 or not isinstance(response[1], list)
                or not all(isinstance(line, str) and "\n" not in line for line in response[1])
                or type(response[2]) is not int or response[2] < 0
            ):
                raise SyncError("unexpected Overleaf joinDoc acknowledgement")
            # The legacy protocol packs UTF-8 bytes in Latin-1 code points.
            content = "\n".join(response[1]).encode("latin-1")
            content.decode("utf-8")
            if len(content) > MAX_FILE_BYTES:
                raise SyncError("Overleaf document exceeds the single-file size limit")
            return Document(content, response[2])
        finally:
            await self._rpc("leaveDoc", doc_id)

    def read_doc(self, doc_id: str) -> ToolResult[Document]:
        try:
            return ok(self._call(self._read_doc(doc_id)))
        except (OSError, ValueError, SyncError, websockets.WebSocketException):
            return fail("Overleaf single-document read failed")

    async def _drain(self) -> list[ProjectEvent]:
        if self.failure:
            raise SyncError(self.failure)
        events, self.events = self.events, []
        return events

    def changes(self) -> list[ProjectEvent]:
        return self._call(self._drain())


def _fetch_project_tree(session: requests.Session, project_id: str) -> ToolResult[dict[str, Any]]:
    try:
        with ProjectSocket(session, project_id) as socket:
            return ok(socket.project)
    except SyncError as err:
        return fail(str(err))


def download_file(session: requests.Session, project_id: str, file_id: str) -> ToolResult[bytes]:
    if not valid_project_id(project_id) or not valid_project_id(file_id):
        return fail("invalid Overleaf file reference")
    try:
        with session.get(_FILE_URL.format(project_id, file_id), allow_redirects=False,
                         stream=True, timeout=30) as response:
            if response.status_code != 200:
                return fail(_http_error("Overleaf single-file read", response))
            if "text/html" in response.headers.get("Content-Type", "").lower():
                return fail("Overleaf single-file read returned an HTML page")
            content = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if len(chunk) > MAX_FILE_BYTES - len(content):
                    return fail("Overleaf single-file read exceeds the size limit")
                content.extend(chunk)
            return ok(bytes(content))
    except requests.RequestException:
        return fail("Overleaf single-file read failed")


@dataclass(frozen=True)
class HistoryUpdate:
    start: int
    end: int
    origin: str | None
    paths: frozenset[str]
    operations: tuple[tuple[int, str, str, str | None], ...]


@dataclass(frozen=True)
class History:
    updates: tuple[HistoryUpdate, ...]

    @property
    def head(self) -> int:
        return self.updates[-1].end

    def covers(self, version: int) -> bool:
        return self.updates[0].start <= version <= self.head


def _history_path(path: Any) -> str:
    if not isinstance(path, str):
        raise SyncError("invalid path in Overleaf History")
    path = path.removeprefix("/")
    path_parts(path)
    return path


def _parse_history(payload: Any) -> History:
    items = payload.get("updates") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        raise SyncError("Overleaf History is empty or malformed")
    updates = []
    for item in items:
        if not isinstance(item, dict):
            raise SyncError("malformed Overleaf History entry")
        start, end = item.get("fromV"), item.get("toV")
        paths, ops = item.get("pathnames"), item.get("project_ops")
        meta = item.get("meta", {})
        if (
            type(start) is not int or type(end) is not int or not 0 <= start < end
            or not isinstance(paths, list) or not isinstance(ops, list) or not isinstance(meta, dict)
        ):
            raise SyncError("malformed Overleaf History entry")
        origin = meta.get("origin")
        kind = origin.get("kind") if isinstance(origin, dict) else None
        parsed_ops = []
        for op in ops:
            if not isinstance(op, dict) or type(op.get("atV")) is not int or not start <= op["atV"] < end:
                raise SyncError("malformed Overleaf History project operation")
            keys = op.keys() - {"atV"}
            if len(keys) != 1 or not keys.issubset({"add", "remove", "rename"}):
                raise SyncError("unknown Overleaf History project operation")
            action = next(iter(keys))
            value = op[action]
            if not isinstance(value, dict):
                raise SyncError("malformed Overleaf History project operation")
            new_path = _history_path(value.get("newPathname")) if action == "rename" else None
            parsed_ops.append((op["atV"], action, _history_path(value.get("pathname")), new_path))
        updates.append(HistoryUpdate(start, end, kind, frozenset(map(_history_path, paths)), tuple(parsed_ops)))
    updates.sort(key=lambda update: update.start)
    if any(left.end != right.start for left, right in zip(updates, updates[1:])):
        raise SyncError("Overleaf History versions are discontinuous")
    return History(tuple(updates))


def fetch_history(session: requests.Session, project_id: str) -> ToolResult[History]:
    if not valid_project_id(project_id):
        return fail("invalid Overleaf Project ID")
    try:
        with session.get(_UPDATES_URL.format(project_id), params={"min_count": 25},
                         timeout=12, stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                return fail(_http_error("Overleaf History", response))
            body = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if len(chunk) > _MAX_HISTORY_BYTES - len(body):
                    return fail("Overleaf History response exceeds the size limit")
                body.extend(chunk)
            return ok(_parse_history(json.loads(body)))
    except SyncError as err:
        return fail(str(err))
    except (ValueError, requests.RequestException):
        return fail("Overleaf History request failed")


def _write_headers(project_id: str, csrf: str) -> dict[str, str]:
    return {
        "X-Csrf-Token": csrf,
        "Origin": "https://www.overleaf.com",
        "Referer": _EDITOR_URL.format(project_id),
        "X-Requested-With": "XMLHttpRequest",
    }


def _create_folder(
    session: requests.Session, project_id: str, csrf: str, parent_id: str, name: str
) -> ToolResult[str]:
    try:
        response = session.post(
            _FOLDER_URL.format(project_id),
            json={"name": name, "parent_folder_id": parent_id},
            headers=_write_headers(project_id, csrf),
            timeout=30,
            allow_redirects=False,
        )
    except requests.RequestException:
        return fail("Overleaf folder creation request failed")
    if response.status_code not in (200, 201):
        return fail(_http_error("Overleaf folder creation", response))
    try:
        folder = response.json()
    except ValueError:
        return fail("Overleaf returned invalid JSON for folder creation")
    if (
        not isinstance(folder, dict)
        or folder.get("name") != name
        or not isinstance(folder.get("_id"), str)
        or not valid_project_id(folder["_id"])
    ):
        return fail("Overleaf returned an unexpected folder creation response")
    return ok(folder["_id"])


def _upload_single_file(
    session: requests.Session,
    project_id: str,
    csrf: str,
    folder_id: str,
    remote_name: str,
    content: bytes,
) -> ToolResult[Entity | None]:
    try:
        response = session.post(
            _UPLOAD_URL.format(project_id),
            params={"folder_id": folder_id},
            data={"name": remote_name, "relativePath": "null"},
            files={"qqfile": (remote_name, content, "application/octet-stream")},
            headers=_write_headers(project_id, csrf),
            timeout=60,
            allow_redirects=False,
        )
    except requests.RequestException:
        return fail("Overleaf upload request failed")
    if response.status_code != 200:
        return fail(_http_error("Overleaf upload", response))
    try:
        payload = response.json()
    except ValueError:
        return fail("Overleaf upload returned invalid JSON")
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return fail("Overleaf did not confirm the upload")
    entity_id, kind = payload.get("entity_id"), payload.get("entity_type")
    if not isinstance(entity_id, str) or not valid_project_id(entity_id) or kind not in ("doc", "file"):
        return ok(None)  # Acknowledged write, with insufficient metadata for single-file verification.
    return ok(Entity(entity_id, kind))


def open_session(auth: dict[str, Any]) -> requests.Session:
    session = requests.Session()
    for name, value in auth["cookie"].items():
        session.cookies.set(name, value, domain=".overleaf.com", path="/", secure=True)
    session.headers.update({"User-Agent": _USER_AGENT, "Cache-Control": "no-cache"})
    return session


def _legacy_sync(
    project_root: Path, project_name: str | None, cookie_path: str | None,
    action, dry_run: bool, expected_plan_id: str | None,
):
    """Resolve an unambiguous legacy name and run the same guarded sync."""
    from overleaf_mcp.tools.project_sync import sync

    if not project_name:
        return fail("project_name is required", "Set OVERLEAF_PROJECT_ID to bind a project directly.")
    auth = _load_auth(cookie_path, project_root)
    if not auth.ok:
        return auth
    projects = _list_projects_json(auth.data)
    if not projects.ok:
        return projects
    matches = [project for project in projects.data if project.get("name") == project_name]
    if not matches:
        names = [project.get("name") for project in projects.data]
        return fail(f"project {project_name!r} not found", f"Available projects: {names}")
    if len(matches) != 1:
        return fail("project name is ambiguous", "Set OVERLEAF_PROJECT_ID explicitly.")
    return sync(
        project_root, matches[0].get("_id"), cookie_path, action, dry_run=dry_run,
        expected_plan_id=expected_plan_id,
    )


def olsync_pull(
    project_root: Path,
    project_name: str | None = None,
    cookie_path: str | None = None,
    *,
    dry_run: bool = True,
    expected_plan_id: str | None = None,
) -> ToolResult[dict[str, Any]]:
    return _legacy_sync(project_root, project_name, cookie_path, "pull", dry_run, expected_plan_id)


def olsync_push(
    project_root: Path,
    project_name: str | None = None,
    cookie_path: str | None = None,
    *,
    dry_run: bool = True,
    expected_plan_id: str | None = None,
) -> ToolResult[dict[str, Any]]:
    return _legacy_sync(project_root, project_name, cookie_path, "push", dry_run, expected_plan_id)
