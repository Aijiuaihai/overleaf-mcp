import io
import json
import os
import pickle
import zipfile
from contextlib import contextmanager
from dataclasses import replace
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
        self.fast = False
        self.handshakes = 0
        self.versions = {}
        self.events = []
        self.kinds = {}
        self.reads = []
        self.before_read = lambda *_: None
        self.before_history = lambda: None
        self.history_updates = [olsync.HistoryUpdate(0, 1, None, frozenset(), ())]

        monkeypatch.setattr(olsync, "download_project", self.download)
        monkeypatch.setattr(olsync, "_fetch_project_tree", self.tree)
        monkeypatch.setattr(olsync, "ProjectSocket", self.unavailable_socket)
        monkeypatch.setattr(olsync, "_fetch_fresh_csrf", lambda *_: olsync.ok("token"))
        monkeypatch.setattr(olsync, "_create_folder", self.create)
        monkeypatch.setattr(olsync, "_upload_single_file", self.upload)

    @contextmanager
    def unavailable_socket(self, *_):
        raise project_sync.SyncError("live socket unavailable in ZIP fixtures")
        yield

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
            node = {"name": name, "_id": folder_id, "folders": [], "docs": [], "fileRefs": []}
            nodes[path] = node
            if path:
                nodes[parent]["folders"].append(node)
        if self.fast:
            for file in self.files:
                parent, _, name = file.rpartition("/")
                entity = self.entity(file)
                key = "docs" if entity.kind == "doc" else "fileRefs"
                nodes[parent][key].append({"_id": entity.id, "name": name})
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
        if self.fast:
            self.events.append(olsync.ProjectEvent("reciveNewFolder", [parent_id, {"_id": folder_id, "name": name}]))
        return olsync.ok(folder_id)

    def upload(self, _session, project_id, csrf, folder_id, name, content):
        assert project_id == PROJECT_ID
        assert csrf == "token"
        folder = next(path for path, value in self.folders.items() if value == folder_id)
        path = f"{folder}/{name}" if folder else name
        self.writes.append(("upload", path))
        existing = path in self.files
        old = self.entity(path) if existing else None
        self.files[path] = content
        if self.fast:
            new = self.entity(path)
            head = self.history_updates[-1].end
            if not existing:
                self.history_updates.append(olsync.HistoryUpdate(
                    head, head + 1, "upload", frozenset(), ((head, "add", path, None),),
                ))
                event = "reciveNewDoc" if new.kind == "doc" else "reciveNewFile"
                self.events.append(olsync.ProjectEvent(event, [folder_id, {"_id": new.id, "name": name}]))
            elif old == new and new.kind == "doc":
                version = self.versions.get(path, 0)
                self.versions[path] = version + 1
                self.history_updates.append(olsync.HistoryUpdate(head, head + 1, "upload", frozenset({path}), ()))
                self.events.append(olsync.ProjectEvent("otUpdateApplied", [{"doc": new.id, "v": version}]))
            else:
                self.history_updates.append(olsync.HistoryUpdate(
                    head, head + 2, "upload", frozenset(),
                    ((head, "remove", path, None), (head + 1, "add", path, None)),
                ))
                self.events.append(olsync.ProjectEvent("removeEntity", [old.id]))
                self.events.append(olsync.ProjectEvent("reciveNewFile", [folder_id, {"_id": new.id, "name": name}]))
        success, error = self.after_upload(path)
        if not success:
            return olsync.fail(error)
        return olsync.ok(self.entity(path) if self.fast else None)

    def entity(self, path):
        kind = self.kinds.get(path, "doc")
        # File reference IDs reflect the object revision, unlike editable docs.
        identity = path.encode() + (self.files[path] if kind == "file" else b"")
        return olsync.Entity(sha256(identity)[:24], kind)

    def enable_fast(self, monkeypatch):
        self.fast = True
        monkeypatch.setattr(olsync, "ProjectSocket", self.socket)
        monkeypatch.setattr(olsync, "fetch_history", self.history)
        monkeypatch.setattr(olsync, "download_file", self.read_file)

    @contextmanager
    def socket(self, session, project_id):
        self.handshakes += 1
        self.events.clear()
        yield SimpleNamespace(project=self.tree(session, project_id).data,
                              read_doc=self.read_doc, changes=self.drain_events)

    def drain_events(self):
        events, self.events = self.events, []
        return events

    def history(self, _session, project_id):
        assert project_id == PROJECT_ID
        failure = self.before_history()
        return olsync.fail(failure) if failure else olsync.ok(olsync.History(tuple(self.history_updates)))

    def read_doc(self, doc_id):
        return self.read("doc", doc_id)

    def read_file(self, _session, project_id, file_id):
        assert project_id == PROJECT_ID
        return self.read("file", file_id)

    def read(self, kind, entity_id):
        path = next(path for path in self.files if self.entity(path) == olsync.Entity(entity_id, kind))
        self.reads.append((kind, path))
        failure = self.before_read(kind, path)
        if failure:
            return olsync.fail(failure)
        content = self.files[path]
        return olsync.ok(olsync.Document(content, self.versions.get(path, 0)) if kind == "doc" else content)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    cookie = tmp_path / "session"
    cookie.write_bytes(pickle.dumps({"cookie": {"overleaf_session2": "sensitive"}}))
    remote = FakeProject(monkeypatch)

    def request(action, **kwargs):
        project_id = kwargs.pop("project_id", PROJECT_ID)
        return project_sync.sync(root, project_id, str(project.cookie), action, **kwargs)

    def run(action, *, dry_run=None, expected_plan_id=None, **kwargs):
        applying = dry_run is False or (dry_run is None and action == "pull")
        if applying and expected_plan_id is None:
            preview = request(action, dry_run=True, **kwargs)
            if not preview.ok:
                return preview
            expected_plan_id = preview.data["plan_id"]
        return request(
            action, dry_run=False if applying else dry_run, expected_plan_id=expected_plan_id,
            **kwargs,
        )

    def write(path, data):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def base():
        return json.loads((root / STATE_DIR / "state.json").read_text())["files"]

    project = SimpleNamespace(
        root=root, cookie=cookie, remote=remote, run=run, request=request, write=write, base=base,
    )
    return project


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
    plan_id = project.run("push", dry_run=True).data["plan_id"]
    initial = project.remote.downloads

    def concurrent_update():
        if project.remote.downloads == initial + 2:
            project.remote.files["main.tex"] = b"concurrent"

    project.remote.before_download = concurrent_update
    result = project.run("push", dry_run=False, expected_plan_id=plan_id)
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
    plan_id = project.run("pull", dry_run=True).data["plan_id"]
    initial = project.remote.downloads

    def concurrent_update():
        if project.remote.downloads == initial + 2:
            project.write("main.tex", b"concurrent local")

    project.remote.before_download = concurrent_update
    result = project.run("pull", expected_plan_id=plan_id)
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
    result = project.run("project", dry_run=False)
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
    plan_id = project.run("pull", dry_run=True).data["plan_id"]
    with state.lock():
        result = project.run("pull", expected_plan_id=plan_id)
    assert not result.ok
    assert "another sync" in result.error
    assert project.remote.downloads == 1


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

    plan_id = project.run("pull", dry_run=True).data["plan_id"]
    initial = project.remote.downloads

    def concurrent_change():
        if project.remote.downloads == initial + 3:
            project.remote.files["a.tex"] = b"remote new"

    project.remote.before_download = concurrent_change
    result = project.run("pull", expected_plan_id=plan_id)
    assert result.ok
    assert result.data["post_pull_verification"] == "remote_changed"
    assert result.data["consistent"] is False
    assert project.remote.downloads == initial + 3
    assert result.data["concurrent_remote_changes"][0]["path"] == "a.tex"
    assert {entry["path"] for entry in result.data["completed"]} == {"a.tex", "b.tex", "c.tex"}
    assert (project.root / "a.tex").read_bytes() == b"a"
    assert project.run("pull").ok
    assert (project.root / "a.tex").read_bytes() == b"remote new"


@pytest.mark.parametrize("change", ["local_add", "local_edit", "remote_edit", "rules", "folder"])
def test_confirmed_plan_rejects_drift_before_mutating(project, change):
    project.remote.files["main.tex"] = b"base"
    assert project.run("pull").ok
    project.write("main.tex", b"local")
    preview = project.request("push")
    before = project.base()
    assert preview.ok and preview.data["dry_run"]
    assert preview.data["plan_id"] == project.request("push").data["plan_id"]
    if change == "local_add":
        project.write("new-notes.md", b"private")
    elif change == "local_edit":
        project.write("main.tex", b"changed")
    elif change == "remote_edit":
        project.remote.files["main.tex"] = b"collaborator"
    elif change == "rules":
        project.write(".overleafignore", b"# comment still changes the reviewed rule file\n")
    else:
        project.remote.folders[""] = "3" * 24

    applied = project.request("push", dry_run=False, expected_plan_id=preview.data["plan_id"])
    assert not applied.ok and applied.error == "sync plan changed since preview"
    assert applied.data["plan_id"] != preview.data["plan_id"]
    assert not project.remote.writes and project.base() == before


def test_writes_require_action_specific_plan(project):
    project.write("main.tex", b"new")
    result = project.request("push", dry_run=False)
    assert not result.ok and "expected_plan_id" in result.error
    assert not project.remote.downloads
    preview_id = project.request("project").data["plan_id"]
    assert not project.request("push", dry_run=False, expected_plan_id=preview_id).ok
    assert not project.remote.writes
    assert not (project.root / STATE_DIR / "state.json").exists()


def test_strict_include_only_allows_declared_new_files(project):
    project.remote.files["existing.yaml"] = b"remote initial"
    project.remote.files["held.csv"] = b"will become a held deletion"
    assert project.run("pull").ok
    del project.remote.files["held.csv"]
    project.write(".overleafinclude", b"/figures/\n!/figures/notes.md\n/.envrc\n")
    project.write(".overleafignore", b"/figures/trial.pdf\n")
    project.write("existing.yaml", b"local edit")
    project.write("figures/paper.pdf", b"figure")
    project.write("figures/trial.pdf", b"ignored")
    project.write("figures/notes.md", b"not included")
    project.write("unreviewed.md", b"private")
    project.write(".envrc", b"protected")

    preview = project.request("push")
    assert {entry["path"] for entry in preview.data["operations"]} == {
        "existing.yaml", "figures/paper.pdf",
    }
    assert preview.data["unlisted_local_files"] == ["figures/notes.md", "unreviewed.md"]
    assert [row["path"] for row in preview.data["held_deletions"]] == ["held.csv"]
    applied = project.request("push", dry_run=False, expected_plan_id=preview.data["plan_id"])
    assert applied.ok
    assert project.remote.files == {"existing.yaml": b"local edit", "figures/paper.pdf": b"figure"}


def test_include_rules_are_bound_to_the_preview(project):
    project.write("main.tex", b"new")
    project.write(".overleafinclude", b"main.tex\n")
    plan = project.request("push").data["plan_id"]
    project.write(".overleafinclude", b"# same effective scope\nmain.tex\n")
    result = project.request("push", dry_run=False, expected_plan_id=plan)
    assert not result.ok and "plan changed" in result.error
    assert not project.remote.writes


def test_file_selection_is_bound_and_allows_unrelated_conflicts_to_remain(project):
    project.remote.files["conflict.tex"] = b"base"
    assert project.run("pull").ok
    project.remote.files["conflict.tex"] = b"remote"
    project.write("conflict.tex", b"local")
    project.write("selected.tex", b"selected")
    project.write("unselected.tex", b"another local change")
    assert not project.run("push", dry_run=False).ok

    preview = project.request("push", paths=["selected.tex"])
    assert preview.ok and not preview.data["conflicts"]
    assert [op["path"] for op in preview.data["operations"]] == ["selected.tex"]
    plan_id = preview.data["plan_id"]
    assert not project.request(
        "push", dry_run=False, paths=["unselected.tex"], expected_plan_id=plan_id,
    ).ok
    result = project.request("push", dry_run=False, paths=["selected.tex"], expected_plan_id=plan_id)
    assert result.ok and not result.data["consistent"]
    assert project.remote.files == {"conflict.tex": b"remote", "selected.tex": b"selected"}


def test_scoped_pull_preserves_a_blocked_ancestor(project, tmp_path):
    (project.root / "chapters").symlink_to(tmp_path, target_is_directory=True)
    project.remote.files["chapters/main.tex"] = b"remote"
    result = project.run("pull", paths=["chapters/main.tex"])
    assert not result.ok and result.data["conflicts"][0]["path"] == "chapters"
    assert not (tmp_path / "main.tex").exists()


@pytest.mark.parametrize("keep", ["local", "remote"])
def test_resolve_requires_current_hashes_then_keeps_the_reviewed_side(project, keep):
    path = "paper.tex"
    project.remote.files[path] = b"base\n"
    assert project.run("pull").ok
    project.remote.files[path] = b"remote edit\n"
    merged = b"remote edit\nlocal edit\n"
    project.write(path, merged)
    assert not project.run("push", dry_run=False).ok

    resolution = project_sync.ConflictResolution(keep, sha256(merged), sha256(b"remote edit\n"))
    kwargs = {"paths": [path], "resolution": resolution}
    preview = project.request("resolve", **kwargs)
    assert preview.ok and preview.data["resolution"]["keep"] == keep
    project.remote.files[path] = b"another remote edit\n"
    result = project.request(
        "resolve", dry_run=False, expected_plan_id=preview.data["plan_id"], **kwargs,
    )
    assert not result.ok and "no longer matches" in result.error
    assert not project.remote.writes and (project.root / path).read_bytes() == merged
    assert project.remote.files[path] == b"another remote edit\n"

    project.remote.files[path] = b"remote edit\n"
    result = project.request(
        "resolve", dry_run=False, expected_plan_id=preview.data["plan_id"], **kwargs,
    )
    expected = merged if keep == "local" else b"remote edit\n"
    assert result.ok and result.data["consistent"]
    assert project.remote.files[path] == (project.root / path).read_bytes() == expected
    assert project.base()[path] == sha256(expected)


def test_resolve_cannot_propagate_a_deletion(project):
    project.remote.files["main.tex"] = b"base"
    assert project.run("pull").ok
    (project.root / "main.tex").unlink()
    project.remote.files["main.tex"] = b"changed remotely"
    resolution = project_sync.ConflictResolution(
        "local", sha256(b""), sha256(b"changed remotely"),
    )
    result = project.request("resolve", paths=["main.tex"], resolution=resolution)
    assert not result.ok and not project.remote.writes


def test_push_zip_fallback_checks_each_write_if_socket_is_unavailable(project):
    for index in range(10):
        project.write(f"file-{index}.tex", f"file {index}\n".encode())
    plan_id = project.request("push").data["plan_id"]
    before = project.remote.downloads
    result = project.request("push", dry_run=False, expected_plan_id=plan_id)
    assert result.ok and len(result.data["completed"]) == 10
    assert project.remote.downloads - before == 21
    assert result.data["verification_mode"] == "zip_fallback"


def test_push_verifies_sent_file_even_if_the_next_folder_check_fails(project, monkeypatch):
    project.write("a.tex", b"already sent")
    project.write("b.tex", b"should be held")
    plan_id = project.request("push").data["plan_id"]
    original = project_sync.RemoteProject.ensure_parent

    def arrive_at_a_missing_folder(remote, path, folders):
        if path == "b.tex":
            raise project_sync.SyncError("next folder changed")
        return original(remote, path, folders)

    monkeypatch.setattr(project_sync.RemoteProject, "ensure_parent", arrive_at_a_missing_folder)
    result = project.request("push", dry_run=False, expected_plan_id=plan_id)
    assert not result.ok and result.error == "next folder changed"
    assert result.data["stopped_at"] == "b.tex"
    assert [item["path"] for item in result.data["completed"]] == ["a.tex"]
    assert project.base() == {"a.tex": sha256(b"already sent")}
    assert project.remote.writes == [("upload", "a.tex")]


def test_worktree_lock_is_shared_between_processes(project):
    import subprocess
    import sys

    state = project_sync.SyncState(project.root, PROJECT_ID)
    program = """
from pathlib import Path
import sys
from overleaf_mcp.tools.project_sync import SyncError, SyncState

try:
    with SyncState(Path(sys.argv[1]), sys.argv[2]).lock():
        raise SystemExit(2)
except SyncError as error:
    assert "another sync" in str(error)
"""
    with state.lock():
        subprocess.run(
            [sys.executable, "-c", program, str(project.root), PROJECT_ID],
            check=True, timeout=10,
        )


def test_verify_and_pull_detect_empty_cloud_folder_against_unlisted_local_file(project):
    project.remote.folders["figures"] = "3" * 24
    project.write(".overleafinclude", b"")
    project.write("figures", b"local file")
    verify = project.run("verify")
    assert verify.ok and not verify.data["consistent"]
    assert verify.data["conflicts"][0]["state"] == "path_conflict"
    result = project.run("pull")
    assert not result.ok and result.data["conflicts"][0]["path"] == "figures"
    assert (project.root / "figures").read_bytes() == b"local file"


def test_verify_cannot_claim_consistency_without_directory_information(project, monkeypatch):
    monkeypatch.setattr(olsync, "_fetch_project_tree", lambda *_: olsync.fail("tree unavailable"))
    result = project.run("verify")
    assert not result.ok and result.error == "tree unavailable"
    assert result.data["consistent"] is None
    assert not project.run("pull").ok


def test_pull_reports_applied_files_when_post_pull_check_is_unavailable(project, monkeypatch):
    project.remote.files["main.tex"] = b"remote"
    approval = project.request("pull").data["plan_id"]
    before = project.remote.downloads
    download = project.remote.download

    def flaky(session, project_id):
        if project.remote.downloads == before + 2:
            return olsync.fail("post-pull ZIP unavailable")
        return download(session, project_id)

    monkeypatch.setattr(olsync, "download_project", flaky)
    result = project.request("pull", dry_run=False, expected_plan_id=approval)
    assert result.ok and result.data["post_pull_verification"] == "unavailable"
    assert result.data["consistent"] is None
    assert result.data["verification_error"] == "post-pull ZIP unavailable"
    assert project.base()["main.tex"] == sha256(b"remote")


def test_fast_push_uses_receipt_types_one_socket_and_only_planning_zip(project, monkeypatch):
    remote = project.remote
    remote.enable_fast(monkeypatch)
    remote.files["existing.tex"] = b"base"
    assert project.run("pull").ok
    project.write("existing.tex", b"revised")
    project.write("emoji.tex", "😀".encode())
    remote.kinds["emoji.tex"] = "file"
    project.write("nested/new.tex", b"draft")
    preview = project.run("push")
    before = remote.downloads
    result = project.request("push", dry_run=False, expected_plan_id=preview.data["plan_id"])
    assert result.ok, result
    assert result.data["consistent"] and result.data["verification_mode"] == "single_file"
    assert {row["verification_mode"] for row in result.data["completed"]} == {"single_file"}
    assert remote.downloads - before == 1 and remote.handshakes == 1
    assert remote.reads == [
        ("file", "emoji.tex"), ("doc", "existing.tex"), ("doc", "existing.tex"), ("doc", "nested/new.tex"),
    ]
    state = json.loads((project.root / STATE_DIR / "state.json").read_text())
    assert state["remote_to_v"] == remote.history_updates[-1].end


def test_same_target_drift_detected_even_with_unchanged_history_version(project, monkeypatch):
    remote = project.remote
    remote.enable_fast(monkeypatch)
    remote.files["target.tex"] = b"base"
    assert project.run("pull").ok
    project.write("target.tex", b"local")
    preview = project.run("push")

    def edit_before_read(_kind, name):
        remote.files[name] = b"remote changes not yet reflected in History"

    remote.before_read = edit_before_read
    before = remote.downloads
    result = project.request("push", dry_run=False, expected_plan_id=preview.data["plan_id"])
    assert not result.ok and result.data["verification_mode"] == "zip_fallback"
    assert result.data["concurrent_remote_changes"][0]["path"] == "target.tex"
    assert remote.downloads - before == 2 and not remote.writes


def test_unexpected_history_after_upload_uses_zip_and_checkpoints_sent_file(project, monkeypatch):
    remote = project.remote
    remote.enable_fast(monkeypatch)
    remote.files["b.tex"] = b"base"
    assert project.run("pull").ok
    project.write("a.tex", b"new")
    project.write("b.tex", b"later")
    preview = project.run("push")

    def collaborator(_path):
        remote.files["b.tex"] = b"remote edit"
        head = remote.history_updates[-1].end
        remote.history_updates.append(olsync.HistoryUpdate(head, head + 1, "editor", frozenset({"b.tex"}), ()))
        return True, ""

    remote.after_upload = collaborator
    before = remote.downloads
    result = project.request("push", dry_run=False, expected_plan_id=preview.data["plan_id"])
    assert not result.ok and result.data["verification_mode"] == "zip_fallback"
    assert result.data["concurrent_remote_changes"][0]["path"] == "b.tex"
    assert remote.downloads - before == 2 and remote.writes == [("upload", "a.tex")]
    assert project.base()["a.tex"] == sha256(b"new")


def test_single_read_falls_back_to_one_zip_and_resumes_fast_push(project, monkeypatch):
    remote = project.remote
    remote.enable_fast(monkeypatch)
    remote.kinds["alpha.tex"] = "file"
    project.write("alpha.tex", "😀".encode())
    project.write("beta.tex", b"draft")
    remote.before_read = lambda kind, _: "HTTP 302" if kind == "file" else None
    preview = project.run("push")
    before = remote.downloads
    result = project.request("push", dry_run=False, expected_plan_id=preview.data["plan_id"])
    assert result.ok, result
    assert result.data["verification_mode"] == "zip_fallback"
    assert [step["verification_mode"] for step in result.data["completed"]] == ["zip_fallback", "single_file"]
    assert remote.downloads - before == 2 and remote.handshakes == 1


def test_crlf_server_normalization_has_specific_error_and_no_base_commit(project, monkeypatch):
    remote = project.remote
    remote.enable_fast(monkeypatch)
    project.write("alpha.tex", b"a\r\nb\r\n")
    project.write("beta.tex", b"preserve")
    preview = project.run("push")

    def normalize(path):
        remote.files[path] = remote.files[path].replace(b"\r\n", b"\n")
        return True, ""

    remote.after_upload = normalize
    before = remote.downloads
    result = project.request("push", dry_run=False, expected_plan_id=preview.data["plan_id"])
    assert not result.ok and "normalized CRLF to LF" in result.error
    assert result.data["verification_failed"]["reason"] == "crlf_normalized"
    assert (project.root / "alpha.tex").read_bytes() == b"a\r\nb\r\n"
    assert project.base() == {} and remote.writes == [("upload", "alpha.tex")]
    assert remote.downloads - before == 2


def test_truncated_history_window_uses_fresh_planning_zip_and_saves_new_cursor(project, monkeypatch):
    remote = project.remote
    remote.enable_fast(monkeypatch)
    assert project.run("pull").ok
    state = project.root / STATE_DIR / "state.json"
    previous = json.loads(state.read_text())
    previous["remote_to_v"] = 1
    state.write_text(json.dumps(previous))
    remote.history_updates = [olsync.HistoryUpdate(50, 51, None, frozenset(), ())]
    project.write("new.tex", b"test")
    preview = project.run("push")
    before = remote.downloads
    result = project.request("push", dry_run=False, expected_plan_id=preview.data["plan_id"])
    assert result.ok and result.data["verification_mode"] == "zip_fallback"
    assert result.data["completed"][0]["verification_mode"] == "single_file"
    assert "outside the returned window" in result.data["verification_fallback"]
    assert remote.downloads - before == 1
    assert json.loads(state.read_text())["remote_to_v"] == 52


def test_websocket_event_blocks_unrelated_edit_before_upload_while_history_lags(project, monkeypatch):
    remote = project.remote
    remote.enable_fast(monkeypatch)
    remote.files["notes.tex"] = b"initial"
    assert project.run("pull").ok
    project.write("new.tex", b"local")
    preview = project.run("push")
    before = remote.downloads

    calls = 0

    def before_guard():
        nonlocal calls
        calls += 1
        if calls == 2:
            remote.files["notes.tex"] = b"live update"
            remote.events.append(olsync.ProjectEvent("otUpdateApplied", [
                {"doc": remote.entity("notes.tex").id, "v": 0},
            ]))

    remote.before_history = before_guard
    result = project.request("push", dry_run=False, expected_plan_id=preview.data["plan_id"])
    assert not result.ok and not remote.writes
    assert result.data["concurrent_remote_changes"][0]["path"] == "notes.tex"
    assert result.data["verification_mode"] == "zip_fallback"
    assert remote.downloads - before == 2


def test_grouped_history_accounts_for_observed_prefix_but_rejects_unexplained_paths():
    known = olsync.History((olsync.HistoryUpdate(2, 4, "upload", frozenset({"other.tex"}), ()),))
    entity = olsync.Entity("1" * 24, "doc")

    def history(paths, head=5):
        return olsync.History((olsync.HistoryUpdate(2, head, "upload", frozenset(paths), ()),))

    expected = {"other.tex", "target.tex"}
    validate = project_sync._expected_history
    assert validate(history(expected), known, "target.tex", entity, entity)
    assert not validate(history(expected | {"outside.tex"}), known, "target.tex", entity, entity)
    assert not validate(history(expected, head=6), known, "target.tex", entity, entity)


@pytest.mark.parametrize("path", ["new.tex", "nested/new.tex"])
def test_history_advance_before_write_can_fall_back_and_continue(project, monkeypatch, path):
    remote = project.remote
    remote.enable_fast(monkeypatch)
    project.write(path, b"new")
    approval = project.run("push").data["plan_id"]
    calls = 0

    def delayed_history():
        nonlocal calls
        calls += 1
        if calls == 2:
            head = remote.history_updates[-1].end
            remote.history_updates.append(olsync.HistoryUpdate(
                head, head + 1, "editor", frozenset({"previously-reverted.tex"}), (),
            ))

    remote.before_history = delayed_history
    result = project.request("push", dry_run=False, expected_plan_id=approval)
    assert result.ok, result
    assert result.data["verification_mode"] == "zip_fallback"
    assert result.data["consistent"]
    assert remote.files[path] == b"new"


@pytest.mark.parametrize("signal", ["history", "websocket"])
def test_ambiguous_upload_signal_uses_zip_and_continues_with_next_file(project, monkeypatch, signal):
    remote = project.remote
    remote.enable_fast(monkeypatch)
    remote.kinds["a.tex"] = "file"
    remote.files["a.tex"] = b"original binary"
    assert project.run("pull").ok
    project.write("a.tex", "😀".encode())
    project.write("b.tex", b"second upload")
    approval = project.run("push").data["plan_id"]

    def ambiguous_signal(path):
        if path == "a.tex" and signal == "history":
            last = remote.history_updates[-1]
            remote.history_updates[-1] = replace(last, paths=frozenset({path}))
        if path == "a.tex" and signal == "websocket":
            # A delayed repeat of our own event is ambiguous at this point.
            remote.events.append(remote.events[-1])
        return True, ""

    remote.after_upload = ambiguous_signal
    result = project.request("push", dry_run=False, expected_plan_id=approval)
    assert result.ok, result
    assert result.data["verification_mode"] == "zip_fallback"
    reason = "History update" if signal == "history" else "WebSocket event"
    assert reason in result.data["verification_fallback"]
    assert [entry["path"] for entry in result.data["completed"]] == ["a.tex", "b.tex"]
    assert remote.writes == [("upload", "a.tex"), ("upload", "b.tex")]
    assert result.data["consistent"]


@pytest.mark.parametrize("tree_change", [None, "missing", "replaced"])
def test_nested_push_checks_fresh_server_tree_after_mkdir(project, monkeypatch, tree_change):
    remote = project.remote
    remote.enable_fast(monkeypatch)
    leaf = "new/deeper"
    path = leaf + "/main.tex"
    project.write(path, b"nested source")
    approval = project.run("push").data["plan_id"]
    tree_queries = []

    def query_tree(session, project_id):
        tree_queries.append(list(remote.writes))
        return remote.tree(session, project_id)

    def create(session, project_id, csrf, parent_id, name):
        result = remote.create(session, project_id, csrf, parent_id, name)
        if result.ok and name == "deeper":
            if tree_change == "missing":
                del remote.folders[leaf]
            elif tree_change == "replaced":
                remote.folders[leaf] = "a" * 24
        return result

    monkeypatch.setattr(olsync, "_fetch_project_tree", query_tree)
    monkeypatch.setattr(olsync, "_create_folder", create)
    result = project.request("push", dry_run=False, expected_plan_id=approval)
    created = [("mkdir", "new"), ("mkdir", leaf)]
    if tree_change is None:
        assert result.ok and result.data["verification_mode"] == "single_file", result
        assert remote.writes == created + [("upload", path)]
    else:
        assert not result.ok and "remote target folder changed before upload" in result.error
        assert remote.writes == created
    assert tree_queries == [created]


def test_zip_readback_checks_fresh_folders_even_with_live_socket(project, monkeypatch):
    remote = project.remote
    remote.enable_fast(monkeypatch)
    remote.kinds["a.png"] = "file"
    remote.before_read = lambda kind, _: "HTTP 302" if kind == "file" else None
    project.write("a.png", b"image")
    project.write("b.tex", b"later")
    approval = project.run("push").data["plan_id"]

    def add_empty_folder(path):
        if path == "a.png":
            remote.folders["external-empty"] = "a" * 24
        return True, ""

    remote.after_upload = add_empty_folder
    result = project.request("push", dry_run=False, expected_plan_id=approval)
    assert not result.ok and "remote folders changed" in result.error
    assert [item["path"] for item in result.data["completed"]] == ["a.png"]
    assert remote.writes == [("upload", "a.png")]
