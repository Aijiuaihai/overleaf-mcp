import subprocess
from pathlib import Path

from overleaf_mcp.tools.git_sync import overleaf_status, pull_from_overleaf, push_to_overleaf


def _make_fake_remote(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    remote.mkdir()
    # -b main so the bare repo's HEAD points at main. Without this, on systems where
    # init.defaultBranch is master (older git, default Ubuntu), `git clone` of this
    # bare repo checks out HEAD=master which has no commits, leaving working tree empty.
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main"], cwd=remote, check=True)

    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=seed, check=True)
    (seed / "main.tex").write_text("\\documentclass{article}\\begin{document}hi\\end{document}\n")
    subprocess.run(["git", "add", "main.tex"], cwd=seed, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@x", "-c", "user.name=t", "commit", "-q", "-m", "init"],
        cwd=seed, check=True,
    )
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=seed, check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=seed, check=True)

    local = tmp_path / "local"
    local.mkdir()
    return remote, local


def test_pull_clones_into_empty_root(tmp_path: Path):
    remote, local = _make_fake_remote(tmp_path)
    r = pull_from_overleaf(local, str(remote), "faketok")
    assert r.ok is True
    assert (local / "main.tex").exists()


def test_push_commits_and_pushes(tmp_path: Path):
    remote, local = _make_fake_remote(tmp_path)
    pull_from_overleaf(local, str(remote), "faketok")
    (local / "main.tex").write_text("new content\n")
    r = push_to_overleaf(local, str(remote), "faketok", "update")
    assert r.ok is True


def test_status_clean_after_pull(tmp_path: Path):
    remote, local = _make_fake_remote(tmp_path)
    pull_from_overleaf(local, str(remote), "faketok")
    r = overleaf_status(local)
    assert r.ok is True
    assert r.data["dirty"] is False


def test_status_dirty_after_edit(tmp_path: Path):
    remote, local = _make_fake_remote(tmp_path)
    pull_from_overleaf(local, str(remote), "faketok")
    (local / "main.tex").write_text("edited\n")
    r = overleaf_status(local)
    assert r.ok is True
    assert r.data["dirty"] is True


def _git_output(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def test_git_rejects_a_different_push_url_before_staging(tmp_path):
    remote, local = _make_fake_remote(tmp_path)
    assert pull_from_overleaf(local, str(remote), "fixture").ok
    elsewhere = tmp_path / "different.git"
    elsewhere.mkdir()
    _git_output(elsewhere, "init", "--bare", "-b", "main")
    _git_output(local, "remote", "set-url", "--push", "origin", str(elsewhere))
    (local / "main.tex").write_text("changed\n")

    assert not pull_from_overleaf(local, str(remote), "fixture").ok
    result = push_to_overleaf(local, str(remote), "fixture", "discarded")
    assert not result.ok and "URLs must both match" in result.error
    assert _git_output(local, "diff", "--cached", "--name-only") == ""
    assert _git_output(elsewhere, "for-each-ref", "refs/heads") == ""


def test_git_stages_only_eligible_paths_and_rejects_excluded_index_entries(tmp_path):
    import os

    remote, local = _make_fake_remote(tmp_path)
    assert pull_from_overleaf(local, str(remote), "fixture").ok
    (local / ".olauth").write_text("synthetic auth fixture")
    (local / "auth.other").write_text("synthetic configured auth fixture")
    os.link(local / "auth.other", local / "alias.tex")
    (local / ".overleafignore").write_text("private.md\n")
    (local / "private.md").write_text("private notes")
    (local / ".gitignore").write_text("local-build/\n")
    (local / "section.tex").write_text("shared")

    result = push_to_overleaf(
        local, str(remote), "fixture", "add section", str(local / "auth.other"),
    )
    assert result.ok and result.data["pushed"]
    assert _git_output(remote, "ls-tree", "-r", "--name-only", "main").splitlines() == [
        ".gitignore", "main.tex", "section.tex",
    ]

    _git_output(local, "add", ".olauth")
    result = push_to_overleaf(local, str(remote), "fixture", "must not publish")
    assert not result.ok and "Git index contains excluded paths" in result.error
    assert _git_output(local, "diff", "--cached", "--name-only") == ".olauth"


def test_git_rejects_excluded_content_in_an_already_committed_change(tmp_path):
    remote, local = _make_fake_remote(tmp_path)
    assert pull_from_overleaf(local, str(remote), "fixture").ok
    (local / ".envrc").write_text("synthetic excluded fixture")
    _git_output(local, "add", ".envrc")
    _git_output(local, "-c", "user.email=t@x", "-c", "user.name=t", "commit", "-m", "fixture")
    result = push_to_overleaf(local, str(remote), "fixture", "retry")
    assert not result.ok and "outgoing Git commits contain excluded paths" in result.error
    assert ".envrc" not in _git_output(remote, "ls-tree", "-r", "--name-only", "main")


def test_git_retries_committed_changes_when_worktree_is_clean(tmp_path, monkeypatch):
    from overleaf_mcp.tools import git_sync

    remote, local = _make_fake_remote(tmp_path)
    assert pull_from_overleaf(local, str(remote), "fixture").ok
    (local / "main.tex").write_text("publish on retry\n")

    run_git = git_sync._run_git

    def reject_first_push(args, cwd, token=None, **kwargs):
        if args[0] == "push":
            return 1, "", "simulated transport failure"
        return run_git(args, cwd, token, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(git_sync, "_run_git", reject_first_push)
        failed = push_to_overleaf(local, str(remote), "fixture", "committed once")
    assert not failed.ok and "git push failed" in failed.error
    assert _git_output(local, "status", "--porcelain") == ""
    pending = _git_output(local, "rev-parse", "HEAD")
    assert _git_output(remote, "rev-parse", "main") != pending
    retry = push_to_overleaf(local, str(remote), "fixture", "retry")
    assert retry.ok and retry.data["pushed"]
    assert _git_output(remote, "rev-parse", "main") == pending


def test_git_status_can_refresh_the_validated_upstream(tmp_path):
    remote, local = _make_fake_remote(tmp_path)
    assert pull_from_overleaf(local, str(remote), "fixture").ok
    seed = tmp_path / "seed"
    (seed / "main.tex").write_text("remote edit\n")
    _git_output(seed, "add", "main.tex")
    _git_output(seed, "-c", "user.email=t@x", "-c", "user.name=t", "commit", "-m", "fixture")
    _git_output(seed, "push", "origin", "main")
    assert overleaf_status(local).data["behind"] == 0
    result = overleaf_status(local, str(remote), "fixture", refresh=True)
    assert result.ok and result.data["tracking_ref_refreshed"]
    assert result.data["behind"] == 1


def test_git_pull_does_not_checkout_protected_incoming_paths(tmp_path):
    remote, local = _make_fake_remote(tmp_path)
    assert pull_from_overleaf(local, str(remote), "fixture").ok
    initial = (local / "main.tex").read_bytes()
    seed = tmp_path / "seed"
    (seed / "main.tex").write_text("remote edit\n")
    (seed / ".overleaf-sync").mkdir()
    (seed / ".overleaf-sync/state.json").write_text("synthetic state")
    _git_output(seed, "add", "-A")
    _git_output(seed, "-c", "user.email=t@x", "-c", "user.name=t", "commit", "-m", "fixture")
    _git_output(seed, "push", "origin", "main")

    result = pull_from_overleaf(local, str(remote), "fixture")
    assert not result.ok and "Git checkout contains protected paths" in result.error
    assert (local / "main.tex").read_bytes() == initial
    assert not (local / ".overleaf-sync").exists()


def test_git_push_preserves_configured_author_identity(tmp_path):
    remote, local = _make_fake_remote(tmp_path)
    assert pull_from_overleaf(local, str(remote), "fixture").ok
    _git_output(local, "config", "user.name", "Paper Author")
    _git_output(local, "config", "user.email", "paper-author@example.invalid")
    (local / "main.tex").write_text("edited\n")
    assert push_to_overleaf(local, str(remote), "fixture", "update").ok
    assert _git_output(remote, "log", "-1", "--format=%an <%ae>") == (
        "Paper Author <paper-author@example.invalid>"
    )


def test_git_status_preserves_unicode_and_reports_both_sides_of_a_rename(tmp_path):
    remote, local = _make_fake_remote(tmp_path)
    assert pull_from_overleaf(local, str(remote), "fixture").ok
    _git_output(local, "mv", "main.tex", "正文 第一章.tex")
    (local / "参考文献.bib").write_text("@article{fixture}")
    result = overleaf_status(local)
    assert result.ok
    assert set(result.data["changed_files"]) == {"正文 第一章.tex", "参考文献.bib"}
    assert result.data["renamed_files"] == [{"from": "main.tex", "to": "正文 第一章.tex"}]
