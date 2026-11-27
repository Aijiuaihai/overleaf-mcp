"""Build the FastMCP server and register v0.1 tools."""
from typing import Literal, Mapping

from mcp.server.fastmcp import FastMCP

from overleaf_mcp.capability import detect_capabilities
from overleaf_mcp.config import Config, load_config
from overleaf_mcp.tools.check_consistency import check_consistency as _check_consistency
from overleaf_mcp.tools.check_figures import check_figures as _check_figures
from overleaf_mcp.tools.check_math import check_math as _check_math
from overleaf_mcp.tools.check_packages import check_packages as _check_packages
from overleaf_mcp.tools.check_refs import find_unused_labels_and_refs as _find_unused
from overleaf_mcp.tools.check_tables import check_table as _check_table, suggest_table_fix as _suggest_table_fix
from overleaf_mcp.tools.compile import LaTeXEngine
from overleaf_mcp.tools.compile import compile_file as _compile_file
from overleaf_mcp.tools.explain_log import explain_log as _explain_log
from overleaf_mcp.tools.files import list_tex_files, read_tex_file, write_tex_file
from overleaf_mcp.tools.format import check_formatting, format_file, format_snippet
from overleaf_mcp.tools.git_sync import overleaf_status as _overleaf_status
from overleaf_mcp.tools.git_sync import pull_from_overleaf as _pull
from overleaf_mcp.tools.git_sync import push_to_overleaf as _push
from overleaf_mcp.tools.lint import lint_file
from overleaf_mcp.tools.olsync import (
    olsync_list_projects as _olsync_list,
    olsync_login_instructions as _olsync_login_info,
    olsync_pull as _olsync_pull,
    olsync_push as _olsync_push,
)
from overleaf_mcp.tools.project_sync import ConflictResolution, SyncAction, sync
from overleaf_mcp.tools.structure import get_project_structure as _get_project_structure
from overleaf_mcp.tools.zip_bridge import export_overleaf_zip as _export_zip
from overleaf_mcp.tools.zip_bridge import import_overleaf_zip as _import_zip
from overleaf_mcp.tools.sync_files import SyncError, workspace_file
from overleaf_mcp.types import fail


class ConfigError(RuntimeError):
    pass


def build_server(env: Mapping[str, str]) -> tuple[FastMCP, Config, list[str]]:
    cfg_result = load_config(env)
    if not cfg_result.ok:
        raise ConfigError(
            f"{cfg_result.error}"
            + (f" — {cfg_result.suggestion}" if cfg_result.suggestion else "")
        )
    config = cfg_result.data
    server = FastMCP("overleaf-mcp")
    tool_names: list[str] = []

    def _register(name: str, description: str):
        def decorator(fn):
            tool_names.append(name)
            return server.tool(name=name, description=description)(fn)
        return decorator

    @_register("detect_capabilities", "Report which LaTeX binaries are available.")
    def _detect_capabilities() -> dict:
        return {k: v.__dict__ for k, v in detect_capabilities().items()}

    @_register("list_tex_files", "List .tex/.bib/.cls/.sty files in the project.")
    def _list_tex_files() -> dict:
        return list_tex_files(config.project_root, config.ols_cookie_path).model_dump()

    @_register("read_tex_file", "Read a .tex file; returns content and line count.")
    def _read_tex_file(path: str) -> dict:
        return read_tex_file(config.project_root, path, config.ols_cookie_path).model_dump()

    @_register("write_tex_file", "Atomically write content to a file.")
    def _write_tex_file(path: str, content: str) -> dict:
        return write_tex_file(config.project_root, path, content, config.ols_cookie_path).model_dump()

    @_register("format_file", "Run latexindent on a file, modifying it in place.")
    def _format_file(path: str) -> dict:
        return format_file(config.project_root, path, config.ols_cookie_path).model_dump()

    @_register("format_snippet", "Format a LaTeX snippet without touching disk.")
    def _format_snippet(code: str) -> dict:
        return format_snippet(code).model_dump()

    @_register("check_formatting", "Dry-run latexindent; return unified diff.")
    def _check_formatting(path: str) -> dict:
        return check_formatting(config.project_root, path, config.ols_cookie_path).model_dump()

    @_register("lint_file", "Run chktex; return structured warnings.")
    def _lint_file(path: str) -> dict:
        return lint_file(config.project_root, path, config.ols_cookie_path).model_dump()

    def _read_rel(path: str) -> tuple[bool, dict]:
        r = read_tex_file(config.project_root, path, config.ols_cookie_path)
        if not r.ok:
            return False, r.model_dump()
        return True, {"file": path, "content": r.data["content"]}

    @_register("get_project_structure", "Detect main file, sections, bib, inputs, classes.")
    def _t_get_project_structure() -> dict:
        return _get_project_structure(config.project_root, config.ols_cookie_path).model_dump()

    @_register("check_math", "Check math for brackets, \\left/\\right, align column drift.")
    def _t_check_math(path: str) -> dict:
        ok_, payload = _read_rel(path)
        if not ok_:
            return payload
        return _check_math(payload["file"], payload["content"]).model_dump()

    @_register("check_figures", "Check figures for caption/label/centering/float/width.")
    def _t_check_figures(path: str) -> dict:
        ok_, payload = _read_rel(path)
        if not ok_:
            return payload
        return _check_figures(payload["file"], payload["content"]).model_dump()

    @_register("check_table", "Validate tabular column counts.")
    def _t_check_table(path: str) -> dict:
        ok_, payload = _read_rel(path)
        if not ok_:
            return payload
        return _check_table(payload["file"], payload["content"]).model_dump()

    @_register("suggest_table_fix", "Suggest column spec matching widest row.")
    def _t_suggest_table_fix(path: str) -> dict:
        ok_, payload = _read_rel(path)
        if not ok_:
            return payload
        return _suggest_table_fix(payload["file"], payload["content"]).model_dump()

    @_register("check_packages", "Detect duplicate/conflicting/missing packages.")
    def _t_check_packages(path: str) -> dict:
        ok_, payload = _read_rel(path)
        if not ok_:
            return payload
        return _check_packages(payload["file"], payload["content"]).model_dump()

    @_register("check_consistency", "Cross-file heading case, quotes, dashes.")
    def _t_check_consistency() -> dict:
        return _check_consistency(config.project_root, config.ols_cookie_path).model_dump()

    @_register("find_unused_labels_and_refs", "Dangling refs, unused labels, orphan bib.")
    def _t_find_unused() -> dict:
        return _find_unused(config.project_root, config.ols_cookie_path).model_dump()

    @_register("compile", "Run latexmk on a LaTeX file; returns PDF path or parsed errors.")
    def _t_compile(path: str, engine: LaTeXEngine = "pdflatex") -> dict:
        return _compile_file(config.project_root, path, engine, config.ols_cookie_path).model_dump()

    @_register("explain_log", "Parse a LaTeX log into structured errors with suggestions.")
    def _t_explain_log(log_text: str) -> dict:
        return _explain_log(log_text).model_dump()

    # ZIP bridge — available in every mode
    @_register("import_overleaf_zip", "Import a ZIP from the workspace; differing files need overwrite=true.")
    def _t_import_zip(zip_path: str, overwrite: bool = False) -> dict:
        try:
            source = workspace_file(config.project_root, zip_path, config.ols_cookie_path)
        except (OSError, SyncError, ValueError) as err:
            return fail(str(err)).model_dump()
        return _import_zip(
            config.project_root, source, config.ols_cookie_path, overwrite=overwrite,
        ).model_dump()

    @_register("export_overleaf_zip", "Write a project archive to a path inside the workspace.")
    def _t_export_zip(out_path: str) -> dict:
        from pathlib import Path as _P
        return _export_zip(config.project_root, _P(out_path), config.ols_cookie_path).model_dump()

    # Git sync — only when configured
    if config.mode == "synced" and config.git_url and config.git_token:
        git_url = config.git_url
        git_token = config.git_token

        @_register("pull_from_overleaf", "Clone or pull --rebase the Overleaf project.")
        def _t_pull() -> dict:
            return _pull(config.project_root, git_url, git_token, config.ols_cookie_path).model_dump()

        @_register("push_to_overleaf", "Commit eligible files and push pending commits to the bound Git remote.")
        def _t_push(message: str) -> dict:
            return _push(
                config.project_root, git_url, git_token, message, config.ols_cookie_path,
            ).model_dump()

        @_register("overleaf_status", "Git status; refresh=true fetches the configured upstream.")
        def _t_status(refresh: bool = False) -> dict:
            return _overleaf_status(config.project_root, git_url, git_token, refresh=refresh).model_dump()

    def _sync(
        action: SyncAction, *, dry_run: bool = False, path: str | None = None,
        expected_plan_id: str | None = None, paths: list[str] | None = None,
        resolution: ConflictResolution | None = None,
    ) -> dict:
        return sync(
            config.project_root, config.ols_project_id, config.ols_cookie_path,
            action, dry_run=dry_run, path=path, expected_plan_id=expected_plan_id,
            paths=paths, resolution=resolution,
        ).model_dump()

    @_register("sync_status", "Show Base, Local and Remote SHA-256 states and the sync plan.")
    def _t_sync_status() -> dict:
        return _sync("status")

    @_register("sync_diff", "Show unified text diffs and SHA-256 differences for managed files.")
    def _t_sync_diff(path: str | None = None) -> dict:
        return _sync("diff", path=path)

    @_register("sync_pull", "Pull remote changes with three-way conflict checks.")
    def _t_sync_pull(
        dry_run: bool = True, expected_plan_id: str | None = None, paths: list[str] | None = None,
    ) -> dict:
        return _sync("pull", dry_run=dry_run, expected_plan_id=expected_plan_id, paths=paths)

    @_register("sync_push", "Plan or apply incremental uploads and verify them by reading back.")
    def _t_sync_push(
        dry_run: bool = True, expected_plan_id: str | None = None, paths: list[str] | None = None,
    ) -> dict:
        return _sync("push", dry_run=dry_run, expected_plan_id=expected_plan_id, paths=paths)

    @_register("sync_project", "Plan or apply safe two-way sync without deleting files.")
    def _t_sync_project(
        dry_run: bool = True, expected_plan_id: str | None = None, paths: list[str] | None = None,
    ) -> dict:
        return _sync("project", dry_run=dry_run, expected_plan_id=expected_plan_id, paths=paths)

    @_register("sync_resolve_conflict", "Resolve one reviewed conflict by keeping the chosen side.")
    def _t_sync_resolve_conflict(
        path: str, keep: Literal["local", "remote"], expected_local_sha256: str,
        expected_remote_sha256: str, dry_run: bool = True, expected_plan_id: str | None = None,
    ) -> dict:
        return _sync(
            "resolve", paths=[path], dry_run=dry_run, expected_plan_id=expected_plan_id,
            resolution=ConflictResolution(keep, expected_local_sha256, expected_remote_sha256),
        )

    @_register("sync_verify", "Verify local and remote managed bytes by SHA-256.")
    def _t_sync_verify() -> dict:
        return _sync("verify")

    # Existing callers can use the legacy names with the same guarded implementation.
    @_register(
        "olsync_pull",
        "Pull remote changes into project_root (legacy alias for sync_pull).",
    )
    def _t_olsync_pull(
        project_name: str | None = None, dry_run: bool = True, expected_plan_id: str | None = None,
    ) -> dict:
        if config.ols_project_id:
            if project_name and project_name != config.ols_project_name:
                return fail("project_name cannot override the configured Project ID").model_dump()
            return _sync("pull", dry_run=dry_run, expected_plan_id=expected_plan_id)
        name = project_name or config.ols_project_name
        return _olsync_pull(
            config.project_root,
            project_name=name,
            cookie_path=config.ols_cookie_path,
            dry_run=dry_run,
            expected_plan_id=expected_plan_id,
        ).model_dump()

    @_register(
        "olsync_push",
        "Plan or push local changes to Overleaf (legacy alias for sync_push).",
    )
    def _t_olsync_push(
        project_name: str | None = None, dry_run: bool = True, expected_plan_id: str | None = None,
    ) -> dict:
        if config.ols_project_id:
            if project_name and project_name != config.ols_project_name:
                return fail("project_name cannot override the configured Project ID").model_dump()
            return _sync("push", dry_run=dry_run, expected_plan_id=expected_plan_id)
        name = project_name or config.ols_project_name
        return _olsync_push(
            config.project_root,
            project_name=name,
            cookie_path=config.ols_cookie_path,
            dry_run=dry_run,
            expected_plan_id=expected_plan_id,
        ).model_dump()

    @_register(
        "olsync_list_projects",
        "List Overleaf projects visible to the logged-in ols session.",
    )
    def _t_olsync_list() -> dict:
        return _olsync_list(
            config.project_root,
            cookie_path=config.ols_cookie_path,
        ).model_dump()

    @_register(
        "olsync_login_instructions",
        "Return manual steps to run `ols login` (interactive — not automatable from MCP).",
    )
    def _t_olsync_login_info() -> dict:
        return _olsync_login_info().model_dump()

    return server, config, tool_names
