from pathlib import Path

from overleaf_mcp.server import build_server


def test_local_mode_has_base_tools_and_zip_but_not_sync(tmp_path: Path):
    server, config, tool_names = build_server({"OVERLEAF_PROJECT_ROOT": str(tmp_path)})
    assert server is not None
    assert config.mode == "local"
    expected = {
        "detect_capabilities",
        "list_tex_files",
        "read_tex_file",
        "write_tex_file",
        "format_file",
        "format_snippet",
        "check_formatting",
        "lint_file",
        "get_project_structure",
        "check_math",
        "check_figures",
        "check_table",
        "suggest_table_fix",
        "check_packages",
        "check_consistency",
        "find_unused_labels_and_refs",
        "compile",
        "explain_log",
        # ZIP bridge — always present
        "import_overleaf_zip",
        "export_overleaf_zip",
        # overleaf-sync bridge — always registered, graceful-degrades if ols missing
        "olsync_pull",
        "olsync_push",
        "olsync_list_projects",
        "olsync_login_instructions",
        "sync_status",
        "sync_diff",
        "sync_pull",
        "sync_push",
        "sync_project",
        "sync_verify",
        "sync_resolve_conflict",
    }
    assert expected.issubset(set(tool_names))
    # Git sync tools must NOT be present in local mode
    for sync_tool in ("pull_from_overleaf", "push_to_overleaf", "overleaf_status"):
        assert sync_tool not in tool_names, f"{sync_tool!r} should not be registered in local mode"


def test_synced_mode_exposes_sync_tools(tmp_path: Path):
    env = {
        "OVERLEAF_PROJECT_ROOT": str(tmp_path),
        "OVERLEAF_GIT_URL": "https://git.overleaf.com/x",
        "OVERLEAF_GIT_TOKEN": "tok",
    }
    server, config, tool_names = build_server(env)
    assert server is not None
    assert config.mode == "synced"
    for sync_tool in ("pull_from_overleaf", "push_to_overleaf", "overleaf_status"):
        assert sync_tool in tool_names, f"{sync_tool!r} should be registered in synced mode"
    # ZIP bridge still present in synced mode
    assert "import_overleaf_zip" in tool_names
    assert "export_overleaf_zip" in tool_names


async def test_sync_mcp_routes_dry_run_and_bound_project(tmp_path, monkeypatch):
    from overleaf_mcp import server as server_module
    from overleaf_mcp.types import ok

    project_id = "1" * 24
    calls = []

    def sync(root, bound_id, cookie, action, *, dry_run, path, expected_plan_id, paths, resolution):
        calls.append((root, bound_id, cookie, action, dry_run, path, expected_plan_id, paths, resolution))
        return ok({"action": action})

    monkeypatch.setattr(server_module, "sync", sync)
    server, _, _ = build_server({
        "OVERLEAF_PROJECT_ROOT": str(tmp_path),
        "OVERLEAF_PROJECT_ID": project_id,
        "OVERLEAF_OLS_COOKIE": "/tmp/overleaf-test-cookie",
    })
    await server.call_tool("sync_push", {})
    await server.call_tool("sync_pull", {"dry_run": True})
    await server.call_tool("sync_status", {})
    await server.call_tool("sync_diff", {"path": "chapters/intro.tex"})
    await server.call_tool("sync_project", {
        "dry_run": False, "expected_plan_id": "a" * 64, "paths": ["chapter.tex"],
    })
    await server.call_tool("sync_verify", {})
    await server.call_tool("sync_resolve_conflict", {
        "path": "chapter.tex", "keep": "local",
        "expected_local_sha256": "1" * 64, "expected_remote_sha256": "2" * 64,
    })
    await server.call_tool("olsync_push", {"project_name": "Different project", "dry_run": False})
    assert all(call[:3] == (tmp_path, project_id, "/tmp/overleaf-test-cookie") for call in calls)
    assert [call[3:] for call in calls] == [
        ("push", True, None, None, None, None),
        ("pull", True, None, None, None, None),
        ("status", False, None, None, None, None),
        ("diff", False, "chapters/intro.tex", None, None, None),
        ("project", False, None, "a" * 64, ["chapter.tex"], None),
        ("verify", False, None, None, None, None),
        ("resolve", True, None, None, ["chapter.tex"],
         server_module.ConflictResolution("local", "1" * 64, "2" * 64)),
    ]


async def test_mcp_cannot_import_an_archive_outside_the_worktree(tmp_path):
    import json
    import zipfile

    root = tmp_path / "paper"
    root.mkdir()
    external = tmp_path / "external.zip"
    with zipfile.ZipFile(external, "w") as archive:
        archive.writestr("test.tex", "fixture")
    server, _, _ = build_server({"OVERLEAF_PROJECT_ROOT": str(root)})
    result = await server.call_tool("import_overleaf_zip", {"zip_path": str(external)})
    payload = result[1] if isinstance(result, tuple) else json.loads(result[0].text)
    assert not payload["ok"] and "path outside project root" in payload["error"]
    assert not list(root.iterdir())
