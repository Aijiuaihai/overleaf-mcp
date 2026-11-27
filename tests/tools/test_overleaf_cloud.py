"""Opt-in live regression against an explicitly named, disposable Cloud project."""

from __future__ import annotations

import base64
import json
import os
import time
from collections import deque
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import requests

from overleaf_mcp.server import build_server
from overleaf_mcp.tools import olsync
from overleaf_mcp.tools.project_sync import RemoteProject
from overleaf_mcp.tools.sync_files import IgnoreRules


class ProjectMetadata(HTMLParser):
    def __init__(self, html: str):
        super().__init__()
        self.fields: dict[str, str] = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            fields = dict(attrs)
            if fields.get("name") in {"ol-projectName", "ol-project_id"}:
                self.fields[fields["name"]] = fields.get("content") or ""


async def test_confirmed_sync_and_resolution_on_overleaf_cloud(tmp_path, monkeypatch):
    project_id = os.getenv("OVERLEAF_CLOUD_TEST_PROJECT_ID")
    name = os.getenv("OVERLEAF_CLOUD_TEST_PROJECT_NAME")
    cookie = os.getenv("OVERLEAF_CLOUD_TEST_COOKIE")
    if not (project_id and name and cookie):
        pytest.skip("requires the three OVERLEAF_CLOUD_TEST_* settings for a test project")
    assert olsync.valid_project_id(project_id)
    assert name.startswith("MCP Cloud Sync Smoke "), "Use a dedicated project with the test name prefix"

    prefix = f"regression-{uuid4().hex[:12]}-"
    paper, figure, notes = prefix + "paper.tex", prefix + "figure.tex", prefix + "notes.md"
    empty_folder = prefix + "empty-folder"
    binary = prefix + "binary.png"
    root_path = f"/project/{project_id}"
    zip_path = root_path + "/download/zip"
    zip_times: deque[float] = deque()
    zip_downloads = 0
    handshakes = 0
    uploads = []
    session_send = requests.Session.send
    upload_file = olsync._upload_single_file
    create_folder = olsync._create_folder
    verified_target = False

    def send(session, request, **kwargs):
        url = urlsplit(request.url)
        assert url.scheme == "https" and url.netloc == "www.overleaf.com"
        query = parse_qs(url.query)
        assert (
            (request.method == "GET" and (
                url.path in {root_path, zip_path, root_path + "/updates"}
                or (url.path.startswith(root_path + "/file/")
                    and olsync.valid_project_id(url.path.rsplit("/", 1)[-1]))
            ))
            or (request.method == "GET" and url.path == "/socket.io/1/"
                and query.get("projectId") == [project_id])
            or (request.method == "POST" and url.path in {
                root_path + "/upload", root_path + "/folder",
            } and verified_target)
        ), "out-of-scope Cloud request"
        nonlocal zip_downloads, handshakes
        if url.path == "/socket.io/1/":
            handshakes += 1
        attempts = 4 if request.method == "GET" else 1
        for attempt in range(attempts):
            if url.path == zip_path:
                while zip_times and time.monotonic() - zip_times[0] >= 61:
                    zip_times.popleft()
                if len(zip_times) >= 9:
                    time.sleep(max(0, 61 - (time.monotonic() - zip_times.popleft())))
                zip_times.append(time.monotonic())
            try:
                response = session_send(session, request, **kwargs)
            except (requests.ConnectionError, requests.Timeout):
                if attempt == attempts - 1:
                    raise
                time.sleep(2 ** attempt)
                continue
            if response.status_code != 429 or attempt == attempts - 1 or url.path != zip_path:
                if url.path == zip_path and response.status_code == 200:
                    zip_downloads += 1
                return response
            header = response.headers.get("Retry-After", "")
            delay = max(61, int(header)) if header.isdecimal() else 61
            if delay > 180:
                return response
            response.close()
            time.sleep(delay)

    def upload(session, target, csrf, folder, filename, content):
        assert target == project_id and folder == root_folder and filename.startswith(prefix)
        uploads.append(filename)
        return upload_file(session, target, csrf, folder, filename, content)

    def create(session, target, csrf, parent, folder_name):
        assert target == project_id and parent == root_folder and folder_name == empty_folder
        return create_folder(session, target, csrf, parent, folder_name)

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr(olsync, "_upload_single_file", upload)
    monkeypatch.setattr(olsync, "_create_folder", create)
    credentials = olsync._load_auth(cookie, tmp_path)
    assert credentials.ok, credentials.error
    server, _, _ = build_server({
        "OVERLEAF_PROJECT_ROOT": str(tmp_path), "OVERLEAF_PROJECT_ID": project_id,
        "OVERLEAF_OLS_COOKIE": cookie,
    })

    async def call(tool, expected=True, **params):
        result = await server.call_tool(tool, params)
        if isinstance(result, tuple):
            payload = result[1]
        elif isinstance(result, dict):
            payload = result
        else:
            payload = json.loads(result[0].text)
        assert payload["ok"] is expected, (
            payload.get("error"),
            (payload.get("data") or {}).get("verification_mode"),
            (payload.get("data") or {}).get("verification_fallback"),
        )
        return payload

    async def apply(tool, plan, **params):
        return (await call(tool, dry_run=False, expected_plan_id=plan["plan_id"], **params))["data"]

    with olsync.open_session(credentials.data) as editor:
        page = editor.get(olsync._EDITOR_URL.format(project_id), timeout=20, allow_redirects=False)
        assert page.status_code == 200
        metadata = ProjectMetadata(page.text).fields
        assert metadata == {"ol-project_id": project_id, "ol-projectName": name}
        verified_target = True
        remote = RemoteProject(editor, project_id, IgnoreRules(tmp_path, cookie))
        root_folder = remote.folders()[""]
        baseline = await apply("sync_pull", (await call("sync_pull"))["data"])
        originals = {row["path"]: row["sha256"] for row in baseline["completed"]}
        print("Cloud pull established the baseline", flush=True)

        (tmp_path / ".overleafinclude").write_text(f"/{prefix}*.tex\n/{binary}\n")
        (tmp_path / paper).write_text("% baseline\n")
        stale = (await call("sync_push"))["data"]
        (tmp_path / figure).write_text("% another eligible file\n")
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg=="
        )
        (tmp_path / binary).write_bytes(png)
        (tmp_path / notes).write_text("synthetic private notes")
        (tmp_path / ".envrc").write_text("synthetic, no credentials")
        rejected = await call("sync_push", False, dry_run=False, expected_plan_id=stale["plan_id"])
        assert "plan changed" in rejected["error"] and not uploads
        plan = (await call("sync_push"))["data"]
        assert plan["unlisted_local_files"] == [notes]
        before = zip_downloads
        sockets_before = handshakes
        result = await apply("sync_push", plan)
        assert set(uploads) == {paper, figure, binary}
        assert len(result["completed"]) == 3
        assert result["verification_mode"] == "single_file", (
            result.get("verification_fallback"),
            [step["verification_mode"] for step in result["completed"]],
            zip_downloads - before,
        )
        assert zip_downloads - before == 1 and handshakes - sockets_before == 1
        print("Cloud three writes used one planning ZIP and one Socket.IO handshake", flush=True)

        csrf = remote.prepare_write()
        assert upload(editor, project_id, csrf, root_folder, paper, b"% collaborator A\n").ok
        (tmp_path / paper).write_text("% collaborator A and my local edit\n")
        blocked = (await call("sync_project"))["data"]
        assert blocked["conflicts"][0]["path"] == paper
        refused = await call("sync_project", False, dry_run=False, expected_plan_id=blocked["plan_id"])
        assert refused["error"] == "sync blocked by conflicts"

        (tmp_path / figure).write_text("% independent local update\n")
        scope = {"paths": [figure]}
        scoped = (await call("sync_push", **scope))["data"]
        assert not scoped["conflicts"]
        assert [row["path"] for row in (await apply("sync_push", scoped, **scope))["completed"]] == [figure]

        async def review_resolution():
            difference = (await call("sync_diff", path=paper))["data"]["files"][0]
            args = {
                "path": paper, "keep": "local", "expected_local_sha256": difference["local_sha256"],
                "expected_remote_sha256": difference["remote_sha256"],
            }
            return args, (await call("sync_resolve_conflict", **args))["data"]

        args, reviewed = await review_resolution()
        assert upload(editor, project_id, csrf, root_folder, paper, b"% collaborator B\n").ok
        count = len(uploads)
        rejected = await call(
            "sync_resolve_conflict", False, dry_run=False, expected_plan_id=reviewed["plan_id"], **args,
        )
        assert "no longer matches" in rejected["error"] and len(uploads) == count
        (tmp_path / paper).write_text("% collaborator B and my local edit\n")
        args, reviewed = await review_resolution()
        applied = await apply("sync_resolve_conflict", reviewed, **args)
        assert [row["path"] for row in applied["completed"]] == [paper]
        verified = (await call("sync_verify"))["data"]
        assert verified["consistent"]
        remote_digests = {row["path"]: row["remote_sha256"] for row in verified["files"]}
        assert all(remote_digests[path] == digest for path, digest in originals.items())
        assert set(remote_digests) == set(originals) | {paper, figure, binary}
        print("Cloud scoped sync, stale resolution rejection, resolution and final SHA-256 passed", flush=True)

        created = olsync._create_folder(editor, project_id, csrf, root_folder, empty_folder)
        assert created.ok, created.error
        conflict_path = tmp_path / empty_folder
        conflict_path.write_text("synthetic file at a remote directory path")
        try:
            checked = (await call("sync_verify"))["data"]
            assert checked["consistent"] is False
            assert any(row["path"] == empty_folder and row["state"] == "path_conflict"
                       for row in checked["conflicts"])
            pull_plan = (await call("sync_pull"))["data"]
            refused = await call("sync_pull", False, dry_run=False, expected_plan_id=pull_plan["plan_id"])
            assert refused["error"] == "sync blocked by conflicts"
            assert conflict_path.read_text() == "synthetic file at a remote directory path"
        finally:
            conflict_path.unlink()
        assert (await call("sync_verify"))["data"]["consistent"]
        print("Cloud verify and pull detected the empty directory collision", flush=True)
