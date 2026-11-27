"""Lint LaTeX files via chktex."""
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from overleaf_mcp.capability import detect_capabilities
from overleaf_mcp.tools.sync_files import SyncError, read_regular, workspace_file
from overleaf_mcp.types import ToolResult, fail, ok


def lint_file(
    project_root: Path, rel_path: str, cookie_path: str | None = None,
) -> ToolResult[dict[str, Any]]:
    cap = detect_capabilities()["chktex"]
    if not cap.available:
        return fail("chktex not installed", cap.suggestion)
    root = project_root.resolve()
    try:
        target = workspace_file(root, rel_path, cookie_path)
        source = read_regular(target, root=root)
        with tempfile.TemporaryDirectory(prefix="overleaf-chktex-") as directory:
            result = subprocess.run(
                ["chktex", "-q", "-I0", "-f", "%l:%c:%n:%m\n"],
                cwd=directory,
                input=source,
                capture_output=True,
                timeout=30,
                check=False,
            )
    except subprocess.TimeoutExpired:
        return fail("chktex timed out after 30 seconds")
    except (OSError, SyncError, ValueError) as err:
        return fail(f"lint failed: {err}")
    warnings: list[dict[str, Any]] = []
    for raw in result.stdout.decode("utf-8", errors="replace").splitlines():
        parts = raw.strip().split(":", 3)
        if len(parts) < 4:
            continue
        try:
            line = int(parts[0])
            column = int(parts[1])
        except ValueError:
            continue
        warnings.append(
            {
                "line": line,
                "column": column,
                "code": parts[2],
                "message": parts[3].strip(),
            }
        )
    return ok({"warnings": warnings})
