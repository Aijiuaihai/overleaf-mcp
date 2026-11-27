"""Run latexmk and translate its log into structured errors."""
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Literal

from overleaf_mcp.capability import detect_capabilities
from overleaf_mcp.tools.explain_log import explain_log
from overleaf_mcp.tools.sync_files import SyncError, atomic_write, local_target, read_regular, workspace_file
from overleaf_mcp.types import ToolResult, fail, ok

LaTeXEngine = Literal["pdflatex", "xelatex", "lualatex"]
_ENGINE_FLAGS = {"pdflatex": "-pdf", "xelatex": "-pdfxe", "lualatex": "-pdflua"}


def compile_file(
    project_root: Path,
    rel_path: str,
    engine: LaTeXEngine = "pdflatex",
    cookie_path: str | None = None,
) -> ToolResult[dict[str, Any]]:
    if engine not in _ENGINE_FLAGS:
        return fail("engine must be pdflatex, xelatex or lualatex")
    cap = detect_capabilities()["latexmk"]
    if not cap.available:
        return fail("latexmk not installed", cap.suggestion)

    root = project_root.resolve()
    try:
        target = workspace_file(root, rel_path, cookie_path)
        if not target.is_file():
            return fail("LaTeX source file does not exist")
        out_dir = local_target(root, ".build/output", create_parents=True).parent
        base = target.stem
        with tempfile.TemporaryDirectory(prefix="latexmk-", dir=out_dir) as directory:
            scratch = Path(directory)
            # Nonstop mode lets the engine finish writing its diagnostic log.
            result = subprocess.run(
                [
                    "latexmk", "-norc", _ENGINE_FLAGS[engine], "-no-shell-escape",
                    "-interaction=nonstopmode", "-file-line-error",
                    f"-outdir={scratch.relative_to(root).as_posix()}",
                    "./" + target.relative_to(root).as_posix(),
                ],
                cwd=root,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=120,
                check=False,
            )
            try:
                log = read_regular(scratch / f"{base}.log", root=root)
            except FileNotFoundError:
                log = b""
            if log:
                atomic_write(out_dir / f"{base}.log", log, root=root)
            if result.returncode == 0:
                pdf = read_regular(scratch / f"{base}.pdf", root=root)
                atomic_write(out_dir / f"{base}.pdf", pdf, root=root)
    except subprocess.TimeoutExpired:
        return fail("latexmk timed out after 120 seconds")
    except (OSError, SyncError, ValueError) as err:
        return fail(f"compile failed: {err}")

    raw_log = log.decode("utf-8", errors="replace") or (result.stdout or "") + "\n" + (result.stderr or "")
    parsed = explain_log(raw_log)
    if not parsed.ok:
        return fail("log parse failed")

    success = result.returncode == 0
    data: dict[str, Any] = {
        "success": success,
        "errors": parsed.data["errors"],
        "warnings": parsed.data["warnings"],
        "raw_log": raw_log,
    }
    if success:
        data["pdf_path"] = f".build/{base}.pdf"
    return ok(data)
