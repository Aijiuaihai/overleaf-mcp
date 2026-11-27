"""HTTP and WebSocket transport for Overleaf's authenticated web editor."""
from __future__ import annotations

import asyncio
import concurrent.futures
import html
import json
import pickle
import re
import ssl
from pathlib import Path
from typing import Any

import requests
import websockets

from overleaf_mcp.types import ToolResult, fail, ok

_PROJECT_LIST_URL = "https://www.overleaf.com/user/projects"
_DOWNLOAD_URL = "https://www.overleaf.com/project/{}/download/zip"
_UPLOAD_URL = "https://www.overleaf.com/project/{}/upload"
_EDITOR_URL = "https://www.overleaf.com/project/{}"
_FOLDER_URL = _EDITOR_URL + "/folder"
_PROJECT_ID = re.compile(r"[0-9a-f]{24}")
_CSRF_RE = re.compile(r'<meta name="ol-csrfToken" content="([^"]+)"')
_USER_AGENT = "Mozilla/5.0 overleaf-mcp"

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


def download_project(session: requests.Session, project_id: str) -> ToolResult[bytes]:
    try:
        response = session.get(
            _DOWNLOAD_URL.format(project_id), timeout=120, allow_redirects=False
        )
    except requests.RequestException:
        return fail("Overleaf ZIP download failed")
    if response.status_code != 200 or not response.content:
        return fail(f"Overleaf ZIP download returned HTTP {response.status_code}")
    return ok(response.content)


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


def _fetch_project_tree(session: requests.Session, project_id: str) -> ToolResult[dict[str, Any]]:
    """Read the tree from the editor's Socket.IO v0.9 joinProjectResponse."""

    transient_errors = (ConnectionError, requests.ConnectionError, websockets.ConnectionClosed)

    async def query_once() -> ToolResult[dict[str, Any]]:
        handshake_url = "https://www.overleaf.com/socket.io/1/"
        try:
            response = session.get(
                handshake_url, params={"projectId": project_id}, timeout=15, allow_redirects=False
            )
        except requests.exceptions.SSLError:
            return fail("could not verify the Overleaf Socket.IO handshake TLS certificate")
        except requests.ConnectionError:
            raise
        except requests.RequestException:
            return fail("Overleaf Socket.IO handshake failed")
        handshake = response.text.strip().split(":")
        if (
            response.status_code != 200
            or len(handshake) != 4
            or not re.fullmatch(r"[A-Za-z0-9_-]+", handshake[0])
            or "websocket" not in handshake[3].split(",")
        ):
            return fail(f"unexpected Overleaf Socket.IO handshake (HTTP {response.status_code})")
        socket_path = handshake_url + "websocket/" + handshake[0]
        request = session.prepare_request(requests.Request("GET", socket_path))
        try:
            async with websockets.connect(
                socket_path.replace("https:", "wss:", 1),
                additional_headers={"Cookie": request.headers.get("Cookie", "")},
                origin="https://www.overleaf.com",
                user_agent_header=_USER_AGENT,
                ssl=_websocket_tls_context(session, socket_path),
                open_timeout=15,
            ) as socket:
                async with asyncio.timeout(15):
                    while True:
                        message = await socket.recv()
                        if message == "2::":
                            await socket.send("2::")
                        if not isinstance(message, str) or not message.startswith("5:::"):
                            continue
                        event = json.loads(message[4:])
                        if not isinstance(event, dict) or event.get("name") != "joinProjectResponse":
                            continue
                        args = event.get("args")
                        project = (
                            args[0].get("project")
                            if isinstance(args, list) and args and isinstance(args[0], dict)
                            else None
                        )
                        if not isinstance(project, dict) or project.get("_id", project_id) != project_id:
                            return fail("unexpected project in Overleaf tree response")
                        return ok(project)
        except TimeoutError:
            return fail("timed out waiting for Overleaf project tree")
        except ssl.SSLCertVerificationError:
            return fail("could not verify the Overleaf WebSocket TLS certificate")
        except transient_errors:
            raise
        except (OSError, ValueError, websockets.WebSocketException):
            return fail("could not read Overleaf project tree over WebSocket")

    async def run() -> ToolResult[dict[str, Any]]:
        try:
            return await query_once()
        except transient_errors:
            await asyncio.sleep(1)
        try:
            return await query_once()
        except transient_errors:
            return fail("Overleaf project-tree connection dropped again after a read-only retry")

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(run())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(lambda: asyncio.run(run())).result()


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
        return fail(f"Overleaf folder creation returned HTTP {response.status_code}")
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
) -> tuple[bool, str]:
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
        return False, "Overleaf upload request failed"
    if response.status_code != 200:
        return False, f"Overleaf upload returned HTTP {response.status_code}"
    try:
        payload = response.json()
    except ValueError:
        return False, "Overleaf upload returned invalid JSON"
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return False, "Overleaf did not confirm the upload"
    return True, ""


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
