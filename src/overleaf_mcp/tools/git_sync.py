"""Overleaf Premium Git operations pinned to the configured remote and upstream."""

import os
import stat
import subprocess
from pathlib import Path
from typing import Any

from overleaf_mcp.security.askpass import git_auth_env
from overleaf_mcp.security.redact import redact
from overleaf_mcp.tools.sync_files import IgnoreRules, SyncError, is_reparse_point, local_target
from overleaf_mcp.types import ToolResult, fail, ok


def _run_git(
    args: list[str], cwd: Path, token: str | None = None, *, input_text: str | None = None
) -> tuple[int, str, str]:
    def invoke(env: dict[str, str]):
        # A Git HTTP redirect can otherwise send a challenge to another host.
        options = ["-c", "http.followRedirects=false"] if token is not None else []
        return subprocess.run(
            ["git", *options, *args], cwd=str(cwd), env=env, capture_output=True,
            input=input_text, encoding="utf-8", errors="surrogateescape", timeout=60,
            check=False,
        )

    if token is not None:
        with git_auth_env(token) as env:
            result = invoke(env)
    else:
        result = invoke({**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    return result.returncode, redact(result.stdout, token), redact(result.stderr, token)


def _git(
    root: Path, args: list[str], label: str, token: str | None = None,
    *, input_text: str | None = None,
) -> str:
    code, out, err = _run_git(args, root, token, input_text=input_text)
    if code:
        raise SyncError(f"{label} failed: {err.strip() or f'Git exit status {code}'}")
    return out


def _upstream(root: Path, git_url: str) -> tuple[str, str]:
    branch = _git(root, ["symbolic-ref", "--quiet", "--short", "HEAD"], "current branch").strip()
    remote = _git(root, ["config", "--get", f"branch.{branch}.remote"], "upstream remote").strip()
    ref = _git(root, ["config", "--get", f"branch.{branch}.merge"], "upstream branch").strip()
    if remote == "." or not ref.startswith("refs/heads/"):
        raise SyncError("configure a branch that tracks the Overleaf project")
    _git(root, ["check-ref-format", ref], "upstream branch")
    fetch_urls = _git(root, ["remote", "get-url", "--all", "--", remote], "fetch URL")
    push_urls = _git(root, ["remote", "get-url", "--push", "--all", "--", remote], "push URL")
    if fetch_urls.splitlines() != [git_url] or push_urls.splitlines() != [git_url]:
        raise SyncError("Git upstream fetch and push URLs must both match OVERLEAF_GIT_URL")
    return remote, ref


def _fetch(root: Path, remote: str, ref: str, token: str) -> str:
    _git(
        root, ["fetch", "--no-tags", "--no-recurse-submodules", "--", remote, ref],
        "git fetch", token,
    )
    return _git(root, ["rev-parse", "--verify", "FETCH_HEAD^{commit}"], "fetched commit").strip()


def _reject_paths(output: str, message: str, predicate) -> None:
    paths = sorted({path for path in output.split("\0") if path and predicate(path)})
    if paths:
        raise SyncError(f"{message}: {', '.join(paths[:10])}")


def _protect_checkout(root: Path, commit: str, rules: IgnoreRules) -> None:
    paths = _git(root, ["ls-tree", "-r", "--name-only", "-z", commit], "Git worktree paths")
    _reject_paths(
        paths, "Git checkout contains protected paths",
        lambda path: rules.protected(path, git_project=True),
    )


def pull_from_overleaf(
    project_root: Path, git_url: str, git_token: str, cookie_path: str | None = None
) -> ToolResult[dict[str, Any]]:
    try:
        rules = IgnoreRules(project_root.resolve(), cookie_path)
        if not (project_root / ".git").exists():
            effective = _git(
                project_root, ["ls-remote", "--get-url", "--", git_url], "clone URL",
            ).strip()
            if effective != git_url:
                return fail("Git rewrites the configured Overleaf clone URL")
            out = _git(
                project_root, ["clone", "--no-checkout", "--", git_url, "."], "git clone", git_token,
            )
            _upstream(project_root, git_url)
            _protect_checkout(project_root, "HEAD", rules)
            _git(
                project_root, ["restore", "--source=HEAD", "--staged", "--worktree", "--", "."],
                "initial checkout",
            )
            return ok({"action": "clone", "stdout": out})

        remote, ref = _upstream(project_root, git_url)
        fetched = _fetch(project_root, remote, ref, git_token)
        _protect_checkout(project_root, fetched, rules)
        out = _git(project_root, ["rebase", fetched], "git rebase")
        return ok({"action": "pull", "stdout": out})
    except (OSError, subprocess.TimeoutExpired, SyncError) as err:
        return fail(str(err))


def _check_outgoing(root: Path, fetched: str, head: str, rules: IgnoreRules) -> None:
    paths = _git(
        root,
        ["log", "-m", "--format=", "--name-only", "-z", "--diff-filter=ACMRT",
         "--no-renames", f"{fetched}..{head}"],
        "outgoing Git paths",
    )
    _reject_paths(
        paths, "outgoing Git commits contain excluded paths",
        lambda path: rules.ignored(path, git_project=True),
    )


def _excluded_worktree_path(root: Path, rules: IgnoreRules, path: str) -> bool:
    if rules.ignored(path, git_project=True):
        return True
    try:
        info = local_target(root, path).lstat()
    except FileNotFoundError:
        return False  # A tracked deletion can be staged.
    return not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or is_reparse_point(info)


def _fallback_identity(root: Path) -> list[str]:
    args = []
    for key, default in (("user.name", "overleaf-mcp"), ("user.email", "overleaf-mcp@local")):
        code, value, err = _run_git(["config", "--get", key], root)
        if code not in (0, 1):
            raise SyncError(f"could not read Git {key}: {err.strip()}")
        if not value.strip():
            args.extend(["-c", f"{key}={default}"])
    return args


def push_to_overleaf(
    project_root: Path, git_url: str, git_token: str, message: str,
    cookie_path: str | None = None,
) -> ToolResult[dict[str, Any]]:
    if not (project_root / ".git").exists():
        return fail("project root is not a git repo; call pull_from_overleaf first")
    try:
        rules = IgnoreRules(project_root.resolve(), cookie_path)
        remote, ref = _upstream(project_root, git_url)
        fetched = _fetch(project_root, remote, ref, git_token)
        _check_outgoing(project_root, fetched, "HEAD", rules)

        def excluded(path: str) -> bool:
            return _excluded_worktree_path(project_root, rules, path)
        staged_args = ["diff", "--cached", "--name-only", "-z", "--diff-filter=ACMRT", "--no-renames"]
        _reject_paths(
            _git(project_root, staged_args, "staged Git paths"),
            "Git index contains excluded paths",
            excluded,
        )
        paths = _git(
            project_root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            "Git candidate paths",
        )
        allowed = sorted({
            path for path in paths.split("\0") if path and not excluded(path)
        })
        if allowed:
            _git(
                project_root,
                ["--literal-pathspecs", "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul"],
                "git add", input_text="\0".join(allowed) + "\0",
            )
        status, _, err = _run_git(["diff", "--cached", "--quiet"], project_root)
        if status not in (0, 1):
            return fail(f"git diff failed: {err.strip()}")
        if status == 1:
            _reject_paths(
                _git(project_root, staged_args, "staged Git paths"),
                "Git index contains excluded paths",
                excluded,
            )
            _git(
                project_root,
                [*_fallback_identity(project_root), "commit", "-m", message],
                "git commit",
            )

        head = _git(project_root, ["rev-parse", "--verify", "HEAD"], "local commit").strip()
        ahead = _git(project_root, ["rev-list", "--count", f"{fetched}..{head}"], "ahead count")
        if ahead.strip() == "0":
            return ok({"pushed": False, "stdout": "no commits to push"})
        _check_outgoing(project_root, fetched, head, rules)
        if _upstream(project_root, git_url) != (remote, ref):
            return fail("Git tracking branch changed during push planning")
        out = _git(
            project_root, ["push", "--no-follow-tags", "--recurse-submodules=no", "--",
                           remote, f"{head}:{ref}"],
            "git push", git_token,
        )
        return ok({"pushed": True, "stdout": out})
    except (OSError, subprocess.TimeoutExpired, SyncError) as err:
        return fail(str(err))


def overleaf_status(
    project_root: Path, git_url: str | None = None, git_token: str | None = None,
    *, refresh: bool = False,
) -> ToolResult[dict[str, Any]]:
    if not (project_root / ".git").exists():
        return fail("project root is not a git repo")
    try:
        comparison = "@{u}"
        if refresh:
            if not git_url or not git_token:
                return fail("configured Git credentials are required to refresh status")
            remote, ref = _upstream(project_root, git_url)
            comparison = _fetch(project_root, remote, ref, git_token)
        status = _git(project_root, ["status", "--porcelain=v1", "-z"], "git status")
        code_b, branch, _ = _run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], project_root)
        code_ab, counts, _ = _run_git(
            ["rev-list", "--left-right", "--count", f"HEAD...{comparison}"], project_root,
        )
        ahead, behind = map(int, counts.split()) if code_ab == 0 else (None, None)
        changed = []
        renames = []
        records = iter(status.split("\0"))
        for record in records:
            if not record:
                continue
            state, destination = record[:2], record[3:]
            changed.append(destination)
            if "R" in state or "C" in state:
                # Porcelain v1 -z emits the destination before the original path.
                original = next(records)
                if "R" in state:
                    renames.append({"from": original, "to": destination})
        return ok({
            "dirty": bool(changed), "branch": branch.strip() if code_b == 0 else None,
            "ahead": ahead, "behind": behind, "tracking_ref_refreshed": refresh,
            "changed_files": changed, "renamed_files": renames,
        })
    except (OSError, subprocess.TimeoutExpired, SyncError) as err:
        return fail(str(err))
