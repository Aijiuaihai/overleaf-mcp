"""Format LaTeX files via latexindent."""
import difflib
import subprocess
import tempfile
from pathlib import Path

from overleaf_mcp.capability import detect_capabilities
from overleaf_mcp.tools.sync_files import SyncError, atomic_write, read_regular, workspace_file
from overleaf_mcp.types import ToolResult, fail, ok


def _run_latexindent(input_path: Path) -> str:
    result = subprocess.run(
        ["latexindent", "-g", str(input_path.parent / "indent.log"), str(input_path)],
        cwd=input_path.parent,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return result.stdout


def _format_source(content: str) -> ToolResult[str]:
    cap = detect_capabilities()["latexindent"]
    if not cap.available:
        return fail("latexindent not installed", cap.suggestion)
    try:
        with tempfile.TemporaryDirectory(prefix="overleaf-latexindent-") as directory:
            source = Path(directory) / "input.tex"
            source.write_text(content, encoding="utf-8")
            formatted = _run_latexindent(source)
        if content.strip() and not formatted.strip():
            return fail("latexindent produced empty output for a non-empty input")
        return ok(formatted)
    except subprocess.TimeoutExpired:
        return fail("latexindent timed out after 30 seconds")
    except subprocess.CalledProcessError as err:
        return fail(f"latexindent failed: {err.stderr or err.stdout}")
    except (OSError, ValueError) as err:
        return fail(f"latexindent failed: {err}")


def format_snippet(code: str) -> ToolResult[dict[str, str]]:
    result = _format_source(code)
    if not result.ok:
        return result
    return ok({"formatted": result.data})


def format_file(
    project_root: Path, rel_path: str, cookie_path: str | None = None,
) -> ToolResult[dict[str, bool]]:
    root = project_root.resolve()
    try:
        target = workspace_file(root, rel_path, cookie_path)
        original = read_regular(target, root=root)
        before = original.decode("utf-8")
        formatted = _format_source(before)
        if not formatted.ok:
            return formatted
        if formatted.data == before:
            return ok({"changed": False})

        def check_unchanged() -> None:
            if read_regular(target, root=root) != original:
                raise SyncError("file changed while latexindent ran")

        atomic_write(target, formatted.data.encode("utf-8"), root=root, check=check_unchanged)
        return ok({"changed": True})
    except (OSError, SyncError, ValueError) as err:
        return fail(f"format failed: {err}")


def check_formatting(
    project_root: Path, rel_path: str, cookie_path: str | None = None,
) -> ToolResult[dict[str, str | bool]]:
    root = project_root.resolve()
    try:
        target = workspace_file(root, rel_path, cookie_path)
        before = read_regular(target, root=root).decode("utf-8")
    except (OSError, SyncError, ValueError) as err:
        return fail(f"format check failed: {err}")
    formatted = _format_source(before)
    if not formatted.ok:
        return formatted
    diff = "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            formatted.data.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
        )
    )
    return ok({"diff": diff, "would_change": formatted.data != before})
