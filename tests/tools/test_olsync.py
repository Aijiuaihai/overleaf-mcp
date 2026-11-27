"""Tests for the native olsync client (patched project lookup + downloads)."""
import io
import json
import pickle
import ssl
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from overleaf_mcp.tools import olsync


@pytest.fixture
def fake_cookie(tmp_path: Path) -> Path:
    """Write a pickle at tmp_path/.olauth that looks like overleaf-sync's format."""
    (tmp_path / ".olauth").write_bytes(
        pickle.dumps({"cookie": {"overleaf_session2": "abc"}, "csrf": "xyz"})
    )
    return tmp_path / ".olauth"


class _FakeResp:
    def __init__(self, status=200, payload=None, content=b"", headers=None):
        self.status_code = status
        self._payload = payload
        self.content = content
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def iter_content(self, chunk_size):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start:start + chunk_size]

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")


def test_list_projects_parses_user_projects_endpoint(tmp_path, fake_cookie):
    payload = {
        "projects": [
            {"_id": "abc", "name": "Paper", "accessLevel": "owner"},
            {"_id": "def", "name": "Thesis 2026", "accessLevel": "readAndWrite"},
        ]
    }

    def fake_get(url, **kwargs):
        assert url.endswith("/user/projects")
        return _FakeResp(200, payload)

    with patch("overleaf_mcp.tools.olsync.requests.get", side_effect=fake_get):
        r = olsync.olsync_list_projects(tmp_path)
    assert r.ok is True
    names = [p["name"] for p in r.data["projects"]]
    assert names == ["Paper", "Thesis 2026"]
    assert r.data["projects"][0]["id"] == "abc"


def test_list_reports_missing_cookie(tmp_path):
    r = olsync.olsync_list_projects(tmp_path)
    assert r.ok is False
    assert "cookie not found" in r.error
    assert "ols login" in (r.suggestion or "")


def test_pull_requires_project_name(tmp_path, fake_cookie):
    r = olsync.olsync_pull(tmp_path)
    assert r.ok is False
    assert "project_name is required" in r.error


def test_pull_extracts_downloaded_zip(tmp_path, fake_cookie):
    # Build a fake zip containing main.tex + chapters/intro.tex
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("main.tex", b"\\documentclass{article}\n")
        zf.writestr("chapters/intro.tex", b"Hello.\n")
    zip_bytes = buf.getvalue()

    project_id = "1" * 24
    projects_payload = {
        "projects": [{"_id": project_id, "name": "MyProject", "accessLevel": "owner"}]
    }

    def fake_get(url, **kwargs):
        assert url.endswith("/user/projects")
        return _FakeResp(200, projects_payload)

    def download(_session, pid):
        assert pid == project_id
        return olsync.ok(zip_bytes)

    with (
        patch.object(olsync.requests, "get", side_effect=fake_get),
        patch.object(olsync, "download_project", side_effect=download),
        patch.object(olsync, "_fetch_project_tree", return_value=olsync.ok({
            "rootFolder": [{"_id": "2" * 24, "folders": []}],
        })),
    ):
        preview = olsync.olsync_pull(tmp_path, project_name="MyProject")
        r = olsync.olsync_pull(
            tmp_path, project_name="MyProject", dry_run=False,
            expected_plan_id=preview.data["plan_id"],
        )

    assert r.ok
    assert len(r.data["completed"]) == 2
    assert (tmp_path / "main.tex").read_text() == "\\documentclass{article}\n"
    assert (tmp_path / "chapters" / "intro.tex").read_text() == "Hello.\n"


def test_pull_rejects_zip_slip(tmp_path, fake_cookie):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../escape.tex", b"bad")
    zip_bytes = buf.getvalue()

    projects_payload = {
        "projects": [{"_id": "1" * 24, "name": "P", "accessLevel": "owner"}]
    }

    with (
        patch.object(olsync.requests, "get", return_value=_FakeResp(200, projects_payload)),
        patch.object(olsync, "download_project", return_value=olsync.ok(zip_bytes)),
    ):
        r = olsync.olsync_pull(tmp_path, project_name="P")
    assert r.ok is False
    assert "unsafe" in r.error or "escape" in r.error


def test_pull_reports_unknown_project_with_available_list(tmp_path, fake_cookie):
    payload = {"projects": [{"_id": "a", "name": "Paper", "accessLevel": "owner"}]}

    def fake_get(url, **kwargs):
        return _FakeResp(200, payload)

    with patch("overleaf_mcp.tools.olsync.requests.get", side_effect=fake_get):
        r = olsync.olsync_pull(tmp_path, project_name="Missing")
    assert r.ok is False
    assert "not found" in r.error
    assert "Paper" in (r.suggestion or "")


def test_list_reports_auth_failure_with_hint(tmp_path, fake_cookie):
    def fake_get(url, **kwargs):
        return _FakeResp(302)

    with patch("overleaf_mcp.tools.olsync.requests.get", side_effect=fake_get):
        r = olsync.olsync_list_projects(tmp_path)
    assert r.ok is False
    assert "ols login" in (r.suggestion or "")


def test_login_instructions_always_available(tmp_path):
    r = olsync.olsync_login_instructions()
    assert r.ok is True
    assert "ols login" in " ".join(r.data["instructions"])


def test_push_requires_project_name(tmp_path, fake_cookie):
    r = olsync.olsync_push(tmp_path)
    assert r.ok is False
    assert "project_name is required" in r.error


def test_push_reports_missing_cookie(tmp_path):
    r = olsync.olsync_push(tmp_path, project_name="X")
    assert r.ok is False
    assert "cookie not found" in r.error


def test_legacy_push_refuses_duplicate_names(tmp_path, fake_cookie):
    projects = [{"_id": i * 24, "name": "Duplicate"} for i in ("1", "2")]
    with patch.object(olsync.requests, "get", return_value=_FakeResp(200, {"projects": projects})):
        result = olsync.olsync_push(tmp_path, "Duplicate", dry_run=False)
    assert not result.ok and "ambiguous" in result.error


def test_cookie_pickle_cannot_execute_globals(tmp_path):
    marker = tmp_path / "pickle-executed"

    class Unsafe:
        def __reduce__(self):
            return (marker.touch, ())

    cookie = tmp_path / ".olauth"
    cookie.write_bytes(pickle.dumps({"cookie": {"overleaf_session2": Unsafe()}}))
    result = olsync._load_auth(str(cookie), tmp_path)
    assert not result.ok
    assert not marker.exists()


def test_csrf_folder_creation_and_upload_http_contract():
    project_id = "1" * 24
    parent_id = "2" * 24
    folder_id = "3" * 24
    session = Mock()
    session.get.return_value = SimpleNamespace(
        status_code=200, text='<meta name="ol-csrfToken" content="abc&amp;def">'
    )
    csrf = olsync._fetch_fresh_csrf(session, project_id)
    assert csrf.data == "abc&def"
    session.post.side_effect = [
        _FakeResp(200, {"_id": folder_id, "name": "chapters"}),
        _FakeResp(200, {"success": True, "entity_type": "doc", "entity_id": "4" * 24}),
    ]
    created = olsync._create_folder(session, project_id, csrf.data, parent_id, "chapters")
    assert created.ok and created.data == folder_id
    result = olsync._upload_single_file(
        session, project_id, csrf.data, folder_id, "chapter.tex", b"latex"
    )
    assert result.ok and result.data == olsync.Entity("4" * 24, "doc")
    create, upload = session.post.call_args_list
    assert create.args[0].endswith(f"/project/{project_id}/folder")
    assert create.kwargs["json"] == {"name": "chapters", "parent_folder_id": parent_id}
    assert upload.args[0].endswith(f"/project/{project_id}/upload")
    assert upload.kwargs["params"] == {"folder_id": folder_id}
    assert upload.kwargs["data"] == {"name": "chapter.tex", "relativePath": "null"}
    assert upload.kwargs["files"]["qqfile"] == ("chapter.tex", b"latex", "application/octet-stream")
    assert all(call.kwargs["headers"]["X-Csrf-Token"] == csrf.data for call in (create, upload))
    assert all(call.kwargs["allow_redirects"] is False for call in (create, upload))


def test_upload_error_does_not_echo_request_or_response_secrets():
    session = Mock()
    session.post.side_effect = olsync.requests.ConnectionError("csrf-token-should-stay-private")
    result = olsync._upload_single_file(session, "p", "token", "folder", "p.tex", b"data")
    assert not result.ok and result.error == "Overleaf upload request failed"
    session.post.side_effect = None
    session.post.return_value = _FakeResp(200, ["unexpected JSON"])
    assert not olsync._upload_single_file(session, "p", "token", "folder", "p.tex", b"data").ok


def test_socket_tree_handshake_reuses_session_cookie_and_answers_heartbeat(monkeypatch):
    session = olsync.open_session({"cookie": {"overleaf_session2": "abc"}})
    project_id = "1" * 24
    handshake = Mock(return_value=SimpleNamespace(status_code=200, text="sid:20:60:websocket"))
    monkeypatch.setattr(session, "get", handshake)
    project = {"_id": project_id, "rootFolder": [{"_id": "2" * 24}]}
    messages = iter(["1::", "2::", "5:::" + json.dumps({
        "name": "joinProjectResponse", "args": [{"project": project}],
    })])

    class Socket:
        sent = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def recv(self):
            message = next(messages, None)
            if message is None:
                await olsync.asyncio.Future()
            return message

        async def send(self, message):
            self.sent.append(message)

    socket = Socket()
    connect = Mock(return_value=socket)
    monkeypatch.setattr(olsync, "_SameOriginSocket", connect)
    result = olsync._fetch_project_tree(session, project_id)
    assert result.ok and result.data == project
    assert handshake.call_args.kwargs["params"] == {"projectId": project_id}
    assert connect.call_args.args[0] == "wss://www.overleaf.com/socket.io/1/websocket/sid"
    assert connect.call_args.kwargs["additional_headers"]["Cookie"] == "overleaf_session2=abc"
    assert socket.sent == ["2::"]
    tls_context = connect.call_args.kwargs["ssl"]
    assert tls_context.check_hostname and tls_context.verify_mode == ssl.CERT_REQUIRED


def test_unexpected_socket_handshake_does_not_attempt_upgrade(monkeypatch):
    session = Mock()
    session.get.return_value = SimpleNamespace(status_code=200, text="<!doctype html>")
    connect = Mock()
    monkeypatch.setattr(olsync, "_SameOriginSocket", connect)
    result = olsync._fetch_project_tree(session, "1" * 24)
    assert not result.ok
    connect.assert_not_called()


def test_socket_tls_uses_the_same_ca_bundle_as_requests(monkeypatch, tmp_path):
    session = olsync.open_session({"cookie": {"overleaf_session2": "abc"}})
    bundle = tmp_path / "overleaf-custom-ca.pem"
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    factory = Mock()
    monkeypatch.setattr(olsync.ssl, "create_default_context", factory)
    assert olsync._websocket_tls_context(
        session, "https://www.overleaf.com/socket.io/1/websocket/sid"
    ) is factory.return_value
    factory.assert_called_once_with(cafile=str(bundle))


def test_socket_tree_retries_a_connection_reset_with_a_new_handshake(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    session = olsync.open_session({"cookie": {"overleaf_session2": "abc"}})
    project_id = "1" * 24
    project = {"_id": project_id, "rootFolder": [{"_id": "2" * 24}]}
    handshake = Mock(side_effect=[
        SimpleNamespace(status_code=200, text="first:20:60:websocket"),
        SimpleNamespace(status_code=200, text="second:20:60:websocket"),
    ])
    monkeypatch.setattr(session, "get", handshake)
    socket = MagicMock()
    socket.__aenter__.return_value = socket
    socket.recv = AsyncMock(side_effect=["5:::" + json.dumps({
        "name": "joinProjectResponse", "args": [{"project": project}],
    }), olsync.websockets.ConnectionClosed(None, None)])
    connect = Mock(side_effect=[ConnectionResetError(), socket])
    monkeypatch.setattr(olsync, "_SameOriginSocket", connect)
    backoff = AsyncMock()
    monkeypatch.setattr(olsync.asyncio, "sleep", backoff)

    result = olsync._fetch_project_tree(session, project_id)

    assert result.ok and result.data == project
    assert handshake.call_count == 2
    assert [call.args[0].rsplit("/", 1)[-1] for call in connect.call_args_list] == ["first", "second"]
    backoff.assert_awaited_once_with(1)


def test_zip_download_retries_a_short_rate_limit(monkeypatch):
    session = Mock()
    session.get.side_effect = [
        _FakeResp(429, headers={"Retry-After": "2"}),
        _FakeResp(200, content=b"zip"),
    ]
    sleep = Mock()
    monkeypatch.setattr(olsync.time, "sleep", sleep)
    result = olsync.download_project(session, "1" * 24)
    assert result.ok and result.data == b"zip"
    sleep.assert_called_once_with(2)
    assert session.get.call_count == 2 and session.get.call_args.kwargs["stream"]


def test_zip_download_returns_long_retry_hint_without_blocking(monkeypatch):
    session = Mock()
    session.get.return_value = _FakeResp(429, headers={"Retry-After": "60"})
    sleep = Mock()
    monkeypatch.setattr(olsync.time, "sleep", sleep)
    result = olsync.download_project(session, "1" * 24)
    assert not result.ok and "retry after 60s" in result.error
    sleep.assert_not_called()
    session.get.assert_called_once()


def test_zip_download_limits_streams_without_content_length(monkeypatch):
    session = Mock()
    session.get.return_value = _FakeResp(200, content=b"abcd")
    monkeypatch.setattr(olsync, "MAX_ARCHIVE_BYTES", 3)
    result = olsync.download_project(session, "1" * 24)
    assert not result.ok and "download size limit" in result.error


def test_rate_limited_mutations_report_retry_after_without_replaying_requests():
    session = Mock()
    session.post.return_value = _FakeResp(429, headers={"Retry-After": "12"})
    pid, folder = "1" * 24, "2" * 24
    result = olsync._create_folder(session, pid, "csrf", folder, "chapters")
    assert not result.ok and "retry after 12s" in result.error
    assert session.post.call_count == 1
    result = olsync._upload_single_file(session, pid, "csrf", folder, "main.tex", b"tex")
    assert not result.ok and "retry after 12s" in result.error
    assert session.post.call_count == 2


@pytest.mark.parametrize("frame, expected", [
    ("7:::not authorized", "rejected the project-tree request"),
    ("0::", "disconnected before sending"),
])
def test_project_tree_reports_socket_errors_without_waiting_for_timeout(monkeypatch, frame, expected):
    from unittest.mock import AsyncMock, MagicMock

    session = olsync.open_session({"cookie": {"overleaf_session2": "abc"}})
    monkeypatch.setattr(session, "get", Mock(
        return_value=SimpleNamespace(status_code=200, text="sid:20:60:websocket"),
    ))
    socket = MagicMock()
    socket.__aenter__.return_value = socket
    socket.recv = AsyncMock(side_effect=[frame, AssertionError("unexpected read after error frame")])
    connect = Mock(return_value=socket)
    monkeypatch.setattr(olsync, "_SameOriginSocket", connect)
    result = olsync._fetch_project_tree(session, "1" * 24)
    assert not result.ok and expected in result.error
    socket.recv.assert_awaited_once()
    connect.assert_called_once()


def test_zip_download_retries_interrupted_body_without_reusing_partial_bytes(monkeypatch):
    import requests

    interrupted = _FakeResp(200)

    def iter_interrupted(**kwargs):
        yield b"partial"
        raise requests.exceptions.ChunkedEncodingError("transport interrupted")

    monkeypatch.setattr(interrupted, "iter_content", iter_interrupted)
    session = Mock()
    session.get.side_effect = [interrupted, _FakeResp(200, content=b"fresh")]
    sleep = Mock()
    monkeypatch.setattr(olsync.time, "sleep", sleep)

    result = olsync.download_project(session, "1" * 24)
    assert result.ok and result.data == b"fresh"
    sleep.assert_called_once_with(1)


def test_history_parses_aggregated_updates_and_structural_paths():
    session = Mock()
    payload = {
        "updates": [
            {"fromV": 3, "toV": 5, "pathnames": [], "meta": {"origin": {"kind": "upload"}},
             "project_ops": [{"atV": 3, "remove": {"pathname": "figs/img.png"}},
                             {"atV": 4, "add": {"pathname": "figs/img.png"}}]},
            {"fromV": 1, "toV": 3, "pathnames": ["./invalid.tex"], "project_ops": []},
        ],
    }
    session.get.return_value = _FakeResp(200, content=json.dumps(payload).encode())
    assert not olsync.fetch_history(session, "1" * 24).ok
    payload["updates"][1]["pathnames"] = ["/main.tex"]
    session.get.return_value = _FakeResp(200, content=json.dumps(payload).encode())
    result = olsync.fetch_history(session, "1" * 24)
    assert result.ok
    assert result.data.head == 5 and result.data.covers(1) and not result.data.covers(0)
    assert result.data.updates[0].paths == {"main.tex"}
    assert result.data.updates[1].origin == "upload"
    assert result.data.updates[1].operations == (
        (3, "remove", "figs/img.png", None), (4, "add", "figs/img.png", None),
    )
    assert session.get.call_args.kwargs["allow_redirects"] is False
    payload["updates"][1]["toV"] = 2
    session.get.return_value = _FakeResp(200, content=json.dumps(payload).encode())
    assert not olsync.fetch_history(session, "1" * 24).ok


@pytest.mark.parametrize("payload", [{}, {"updates": []}, {"updates": {"toV": 1}}])
def test_invalid_or_empty_history_does_not_provide_a_cursor(payload):
    session = Mock()
    session.get.return_value = _FakeResp(200, content=json.dumps(payload).encode())
    assert not olsync.fetch_history(session, "1" * 24).ok


def test_binary_read_rejects_redirect_without_forwarding_cookies():
    session = Mock()
    session.get.return_value = _FakeResp(
        302, headers={"Location": "https://s3.amazonaws.com/test?X-Amz-Signature=redacted"},
    )
    result = olsync.download_file(session, "1" * 24, "2" * 24)
    assert not result.ok and "HTTP 302" in result.error
    session.get.assert_called_once()
    assert session.get.call_args.kwargs["allow_redirects"] is False


def test_live_socket_reads_two_documents_on_one_connection(monkeypatch):
    session = olsync.open_session({"cookie": {"overleaf_session2": "synthetic"}})
    project_id = "1" * 24
    monkeypatch.setattr(session, "get", Mock(return_value=SimpleNamespace(
        status_code=200, text="sid:20:60:websocket",
    )))
    ids = ["2" * 24, "3" * 24]

    class Socket:
        async def __aenter__(self):
            self.frames = olsync.asyncio.Queue()
            self.calls = []
            self.frames.put_nowait("5:::" + json.dumps({
                "name": "joinProjectResponse", "args": [{"project": {"_id": project_id}}],
            }))
            return self

        async def __aexit__(self, *_exc):
            pass

        async def recv(self):
            return await self.frames.get()

        async def send(self, packet):
            number, event = packet[2:].split("+::", 1)
            command = json.loads(event)
            self.calls.append((command["name"], command["args"][0]))
            reply = [None, ["中文".encode().decode("latin-1"), ""], 3] if command["name"] == "joinDoc" else []
            self.frames.put_nowait(f"6:::{number}+" + json.dumps(reply))

    wire = Socket()
    connect = Mock(return_value=wire)
    monkeypatch.setattr(olsync, "_SameOriginSocket", connect)
    with olsync.ProjectSocket(session, project_id) as active:
        for doc_id in ids:
            result = active.read_doc(doc_id)
            assert result.ok and result.data == olsync.Document("中文\n".encode(), 3)
    connect.assert_called_once()
    assert wire.calls == [(verb, doc_id) for doc_id in ids for verb in ("joinDoc", "leaveDoc")]
