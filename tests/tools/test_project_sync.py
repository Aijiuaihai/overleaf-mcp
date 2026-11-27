import io
import json
import os
import pickle
import zipfile
from types import SimpleNamespace

import pytest

from overleaf_mcp.tools import olsync, project_sync
from overleaf_mcp.tools.sync_files import STATE_DIR, sha256

PROJECT_ID = "1" * 24


class FakeProject:
    """Stateful editor transport with isolated fixtures and observable writes."""

    def __init__(self, monkeypatch):
        self.files = {}
        self.folders = {"": "2" * 24}
        self.writes = []
        self.downloads = 0
        self.before_download = lambda: None
        self.after_upload = lambda path: (True, "")
        self.fail_folder = False

        monkeypatch.setattr(olsync, "download_project", self.download)
        monkeypatch.setattr(olsync, "_fetch_project_tree", self.tree)
        monkeypatch.setattr(olsync, "_fetch_fresh_csrf", lambda *_: olsync.ok("token"))
        monkeypatch.setattr(olsync, "_create_folder", self.create)
        monkeypatch.setattr(olsync, "_upload_single_file", self.upload)

    def download(self, _session, project_id):
        assert project_id == PROJECT_ID
        self.downloads += 1
        self.before_download()
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for path, data in self.files.items():
                archive.writestr(path, data)
        return olsync.ok(stream.getvalue())

    def tree(self, _session, project_id):
        assert project_id == PROJECT_ID
        nodes = {}
        for path, folder_id in sorted(self.folders.items()):
            parent, _, name = path.rpartition("/")
            node = {"name": name, "_id": folder_id, "folders": []}
            nodes[path] = node
            if path:
                nodes[parent]["folders"].append(node)
        return olsync.ok({"rootFolder": [nodes[""]]})

    def create(self, _session, project_id, csrf, parent_id, name):
        assert project_id == PROJECT_ID
        assert csrf == "token"
        parent = next(path for path, folder_id in self.folders.items() if parent_id == folder_id)
        path = f"{parent}/{name}" if parent else name
        self.writes.append(("mkdir", path))
        if self.fail_folder:
            return olsync.fail("folder request failed")
        folder_id = f"{len(self.folders) + 2:024x}"
        self.folders[path] = folder_id
        return olsync.ok(folder_id)

    def upload(self, _session, project_id, csrf, folder_id, name, content):
        assert project_id == PROJECT_ID
        assert csrf == "token"
        folder = next(path for path, value in self.folders.items() if value == folder_id)
        path = f"{folder}/{name}" if folder else name
        self.writes.append(("upload", path))
        self.files[path] = content
        return self.after_upload(path)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    cookie = tmp_path / "session"
    cookie.write_bytes(pickle.dumps({"cookie": {"overleaf_session2": "sensitive"}}))
    remote = FakeProject(monkeypatch)

    def run(action, *, dry_run=None, path=None, project_id=PROJECT_ID):
        return project_sync.sync(root, project_id, str(cookie), action, dry_run=dry_run, path=path)

    def write(path, data):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def base():
        return json.loads((root / STATE_DIR / "state.json").read_text())["files"]

    return SimpleNamespace(root=root, cookie=cookie, remote=remote, run=run, write=write, base=base)


def test_recursive_preview_push_and_incremental_checksum(project):
    project.remote.files["main.tex"] = b"base\n"
    project.remote.folders["src"] = "3" * 24
    assert project.run("pull").ok
    for path, content in {
        "main.tex": b"local edit\n",
        "src/parts/intro.tex": b"nested",
        "src/parts/assets/chart.png": b"\x89PNG\0\xff",
        "src/parts/assets/vector.pdf": b"%PDF\0",
        "src/refs.bib": b"@article{x}",
        "src/paper.sty": b"style",
        "src/paper.cls": b"class",
    }.items():
        project.write(path, content)

    saved = project.base()
    plan = project.run("push")
    assert plan.ok and plan.data["dry_run"]
    assert plan.data["folders_to_create"] == ["src/parts", "src/parts/assets"]
    assert "src" in plan.data["remote_directories"]
    assert not project.remote.writes
    assert project.base() == saved
    result = project.run("push", dry_run=False)
    assert result.ok, result
    assert result.data["consistent"]
    assert len(result.data["completed"]) == 7
    assert project.remote.files["src/parts/assets/chart.png"] == b"\x89PNG\0\xff"
    assert project.base()["main.tex"] == sha256(b"local edit\n")
    project.remote.writes.clear()
    assert project.run("push", dry_run=False).data["completed"] == []
    assert not project.remote.writes


def test_recursive_pull_and_bidirectional_sync(project):
    project.remote.files = {
        "src/ch1/intro.tex": b"original\n",
        "src/ch1/assets/chart.png": b"\x89PNG\0\xff",
    }
    project.remote.folders.update({"src": "3" * 24, "src/ch1": "4" * 24})
    preview = project.run("pull", dry_run=True)
    assert preview.ok
    assert not (project.root / STATE_DIR).exists()
    assert not (project.root / "src").exists()
    assert project.run("pull").ok
    assert (project.root / "src/ch1/assets/chart.png").read_bytes() == b"\x89PNG\0\xff"
    project.remote.files["src/ch1/intro.tex"] = b"collaborator\n"
    project.write("src/local.tex", b"new")
    status = project.run("status").data
    assert {entry["state"] for entry in status["files"]} == {"pull", "push", "equal"}
    assert not project.run("verify").data["consistent"]
    result = project.run("project", dry_run=False)
    assert result.ok, result
    assert (project.root / "src/ch1/intro.tex").read_bytes() == b"collaborator\n"
    assert project.remote.files["src/local.tex"] == b"new"
    assert project.run("verify").data["consistent"]


def test_both_changed_stops_entire_plan_with_detailed_diff(project):
    project.remote.files["main.tex"] = b"base\n"
    assert project.run("pull").ok
    project.write("main.tex", b"local\n")
    project.write("untouched-by-failed-push.tex", b"new")
    project.remote.files["main.tex"] = b"remote\n"
    result = project.run("project", dry_run=False)
    assert not result.ok
    conflict = result.data["conflicts"][0]
    assert conflict["base_sha256"] == sha256(b"base\n")
    assert conflict["local_sha256"] == sha256(b"local\n")
    assert conflict["remote_sha256"] == sha256(b"remote\n")
    assert "-remote\n+local\n" in conflict["diff"]
    assert project.run("diff", path="main.tex").data["files"][0] == conflict
    assert not project.remote.writes
    assert not project.run("pull").ok
    assert (project.root / "main.tex").read_bytes() == b"local\n"


def test_first_sync_has_no_base_for_differing_copies(project):
    project.write("main.tex", b"local")
    project.remote.files["main.tex"] = b"remote"
    result = project.run("pull")
    assert not result.ok
    assert result.data["conflicts"][0]["base_sha256"] is None
    assert (project.root / "main.tex").read_bytes() == b"local"


def test_deletion_is_held_on_both_sides(project):
    project.remote.files = {"local-deleted.tex": b"base", "remote-deleted.tex": b"base"}
    assert project.run("pull").ok
    (project.root / "local-deleted.tex").unlink()
    del project.remote.files["remote-deleted.tex"]
    result = project.run("project", dry_run=False)
    assert result.ok and not result.data["consistent"]
    assert sorted(entry["path"] for entry in result.data["held_deletions"]) == [
        "local-deleted.tex", "remote-deleted.tex",
    ]
    assert project.remote.files["local-deleted.tex"] == b"base"
    assert not (project.root / "local-deleted.tex").exists()
    assert not project.remote.writes
    project.write("remote-deleted.tex", b"new local")
    assert not project.run("project", dry_run=False).ok


def test_remote_edit_between_plan_and_upload_is_preserved(project):
    project.remote.files["main.tex"] = b"base"
    assert project.run("pull").ok
    project.write("main.tex", b"local")
    initial = project.remote.downloads

    def concurrent_update():
        if project.remote.downloads == initial + 2:
            project.remote.files["main.tex"] = b"concurrent"

    project.remote.before_download = concurrent_update
    result = project.run("push", dry_run=False)
    assert not result.ok
    assert result.data["stopped_at"] == "main.tex"
    assert result.data["concurrent_remote_changes"][0]["path"] == "main.tex"
    assert project.remote.files["main.tex"] == b"concurrent"
    assert not project.remote.writes
    assert project.base()["main.tex"] == sha256(b"base")


def test_local_edit_between_pull_plan_and_write_is_preserved(project):
    project.remote.files["main.tex"] = b"base"
    assert project.run("pull").ok
    project.remote.files["main.tex"] = b"remote"
    initial = project.remote.downloads

    def concurrent_update():
        if project.remote.downloads == initial + 2:
            project.write("main.tex", b"concurrent local")

    project.remote.before_download = concurrent_update
    result = project.run("pull")
    assert not result.ok and "local file changed" in result.error
    assert (project.root / "main.tex").read_bytes() == b"concurrent local"


@pytest.mark.parametrize("saved_but_unacknowledged", [False, True])
def test_partial_upload_retries_from_downloaded_remote_state(project, saved_but_unacknowledged):
    for name in ("a.tex", "b.tex", "c.tex"):
        project.write(name, name.encode())

    def fail_second(path):
        if path != "b.tex":
            return True, ""
        if not saved_but_unacknowledged:
            del project.remote.files[path]
        return False, "connection lost"

    project.remote.after_upload = fail_second
    result = project.run("push", dry_run=False)
    assert not result.ok and result.data["stopped_at"] == "b.tex"
    assert [file["path"] for file in result.data["completed"]] == ["a.tex"]
    assert project.base() == {"a.tex": sha256(b"a.tex")}
    project.remote.after_upload = lambda path: (True, "")
    project.remote.writes.clear()
    retry = project.run("push", dry_run=False)
    assert retry.ok, retry
    expected = ["c.tex"] if saved_but_unacknowledged else ["b.tex", "c.tex"]
    assert project.remote.writes == [("upload", path) for path in expected]
    assert len(project.base()) == 3


def test_readback_mismatch_does_not_confirm_file_or_continue(project):
    project.write("a.tex", b"intended")
    project.write("b.tex", b"later")

    def modify(path):
        project.remote.files[path] = b"different"
        return True, ""

    project.remote.after_upload = modify
    result = project.run("push", dry_run=False)
    assert not result.ok and result.data["stopped_at"] == "a.tex"
    assert result.data["verification_failed"]["remote_sha256"] == sha256(b"different")
    assert project.base() == {}
    assert "b.tex" not in project.remote.files
    assert not project.run("push", dry_run=False).ok


def test_credential_and_auxiliary_exclusions_apply_on_both_sides(project):
    project.cookie = project.root / "account.dat"
    project.cookie.write_bytes(pickle.dumps({"cookie": {"overleaf_session2": "sensitive"}}))
    os.link(project.cookie, project.root / "same-bytes.tex")
    (project.root / "linked.tex").symlink_to(project.cookie)
    ignored = [
        ".olauth", ".env", "account.dat", "nested/.env.production", "nested/cert.pem",
        ".git/config", ".build/main.pdf", "main.aux", "out.tmp", "AGENTS.md", "notes/local.md",
    ]
    for path in ignored:
        if path != "account.dat":
            project.write(path, b"local private data")
        project.remote.files[path] = b"remote ignored data"
    project.write(".overleafignore", b"notes/*\n!notes/keep.md\n!.env\n!account.dat\n")
    project.write("notes/keep.md", b"shared")
    project.write("main.tex", b"paper")
    result = project_sync.sync(
        project.root, PROJECT_ID, str(project.cookie), "project", dry_run=False
    )
    assert result.ok, result
    assert set(file["path"] for file in result.data["files"]) == {"main.tex", "notes/keep.md"}
    assert set(project.remote.files) == {*ignored, "main.tex", "notes/keep.md"}
    assert (project.root / ".env").read_bytes() == b"local private data"
    assert b"sensitive" not in (project.root / STATE_DIR / "state.json").read_bytes()
    diff = project_sync.sync(project.root, PROJECT_ID, str(project.cookie), "diff", path="account.dat")
    assert not diff.ok and "excluded" in diff.error


@pytest.mark.parametrize("remote_path", ["secret/doc.tex", "MAIN.tex", "main.tex/ch1.tex"])
def test_symlinks_case_and_file_directory_conflicts_are_never_written(project, tmp_path, remote_path):
    target = tmp_path / "outside"
    target.mkdir()
    (project.root / "secret").symlink_to(target, target_is_directory=True)
    project.write("main.tex", b"local")
    project.remote.files[remote_path] = b"remote"
    result = project.run("pull")
    assert not result.ok
    assert result.data["conflicts"][0]["state"] == "path_conflict"
    assert not list(target.iterdir())
    assert (project.root / "main.tex").read_bytes() == b"local"


def test_folder_and_project_id_guards(project):
    project.write("chapters/deep/main.tex", b"new")
    project.remote.fail_folder = True
    result = project.run("push", dry_run=False)
    assert not result.ok and result.data["stopped_at"] == "chapters/deep/main.tex"
    assert not project.remote.files
    assert project.remote.writes == [("mkdir", "chapters")]
    result = project.run("verify", project_id="9" * 24)
    assert not result.ok and "different Project ID" in result.error
    project.remote.fail_folder = False
    assert project.run("push", dry_run=False).ok


def test_parallel_worktree_sync_does_not_write(project):
    state = project_sync.SyncState(project.root, PROJECT_ID)
    with state.lock():
        result = project.run("pull")
    assert not result.ok
    assert "another sync" in result.error
    assert not project.remote.downloads


def test_malformed_zip_validates_before_writing_any_file(project):
    project.remote.files = {"valid.tex": b"valid", "../outside.tex": b"invalid"}
    result = project.run("pull")
    assert not result.ok and "unsafe" in result.error
    assert not (project.root / "valid.tex").exists()


def test_remote_change_after_upload_preserves_checkpoint_and_stops_next_upload(project):
    project.remote.files = {"b.tex": b"remote base"}
    assert project.run("pull").ok
    project.write("a.tex", b"new")
    project.write("b.tex", b"local B")

    def concurrent_change(path):
        assert path == "a.tex"
        project.remote.files["b.tex"] = b"collaborator B"
        return True, ""

    project.remote.after_upload = concurrent_change
    result = project.run("push", dry_run=False)
    assert not result.ok
    assert [entry["path"] for entry in result.data["completed"]] == ["a.tex"]
    assert result.data["concurrent_remote_changes"][0]["path"] == "b.tex"
    assert project.remote.writes == [("upload", "a.tex")]
    assert project.base()["a.tex"] == sha256(b"new")
    assert project.remote.files["b.tex"] == b"collaborator B"


def test_status_reports_empty_remote_folders_and_can_still_read_if_socket_is_down(
    project, monkeypatch
):
    project.remote.folders["empty"] = "3" * 24
    assert project.run("status").data["remote_directories"] == ["empty"]
    monkeypatch.setattr(olsync, "_fetch_project_tree", lambda *_: olsync.fail("tree unavailable"))
    project.write("deep/new.tex", b"new")
    plan = project.run("push")
    assert plan.ok and plan.data["folder_query_error"] == "tree unavailable"
    assert plan.data["folders_to_create"] is None
    result = project.run("push", dry_run=False)
    assert not result.ok
    assert not project.remote.writes


def test_pull_reads_one_zip_for_multiple_files_and_detects_later_remote_change(project):
    project.remote.files = {"a.tex": b"a", "b.tex": b"b", "c.tex": b"c"}

    def concurrent_change():
        if project.remote.downloads == 3:
            project.remote.files["a.tex"] = b"remote new"

    project.remote.before_download = concurrent_change
    result = project.run("pull")
    assert not result.ok
    assert project.remote.downloads == 3
    assert result.data["concurrent_remote_changes"][0]["path"] == "a.tex"
    assert {entry["path"] for entry in result.data["completed"]} == {"a.tex", "b.tex", "c.tex"}
    assert (project.root / "a.tex").read_bytes() == b"a"
    assert project.run("pull").ok
    assert (project.root / "a.tex").read_bytes() == b"remote new"
