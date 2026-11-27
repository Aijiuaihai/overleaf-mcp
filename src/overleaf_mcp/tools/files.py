"""File I/O for paths inside the local LaTeX worktree."""

import os
from pathlib import Path
from typing import Any

from overleaf_mcp.tools.sync_files import (
    ProtectedPaths,
    SyncError,
    atomic_write,
    is_regular_unlinked,
    is_reparse_point,
    read_regular,
    workspace_file,
)
from overleaf_mcp.types import ToolResult, fail, ok

_TEX_EXT = {".tex", ".bib", ".cls", ".sty"}
_SKIP_DIRS = {"node_modules", ".git", ".build", "__pycache__", ".venv"}


def _count_lines(content: str) -> int:
    if not content:
        return 0
    return content.count("\n") + (0 if content.endswith("\n") else 1)


def list_tex_files(project_root: Path, cookie_path: str | None = None) -> ToolResult[list[str]]:
    root = project_root.resolve()
    if not root.is_dir():
        return fail(f"not a directory: {root}")
    protected = ProtectedPaths(root, cookie_path)
    files: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            parent = Path(dirpath)
            dirnames[:] = [
                name for name in dirnames
                if not name.startswith(".") and name not in _SKIP_DIRS
                and not protected.protected((parent / name).relative_to(root).as_posix())
                and not is_reparse_point((parent / name).lstat())
            ]
            for name in filenames:
                path = parent / name
                if path.suffix.lower() not in _TEX_EXT:
                    continue
                rel = path.relative_to(root).as_posix()
                if not protected.protected(rel) and is_regular_unlinked(path.lstat()):
                    files.append(rel)
        return ok(files)
    except (OSError, SyncError) as err:
        return fail(f"failed to list project files: {err}")


def read_tex_file(
    project_root: Path, rel_path: str, cookie_path: str | None = None,
) -> ToolResult[dict[str, Any]]:
    root = project_root.resolve()
    try:
        target = workspace_file(root, rel_path, cookie_path)
        content = read_regular(target, root=root).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, SyncError, UnicodeError, ValueError) as err:
        return fail(f"failed to read: {err}")
    return ok({"content": content, "lines": _count_lines(content)})


def write_tex_file(
    project_root: Path, rel_path: str, content: str, cookie_path: str | None = None,
) -> ToolResult[dict[str, int]]:
    root = project_root.resolve()
    try:
        target = workspace_file(root, rel_path, cookie_path)
        data = content.encode("utf-8")
        atomic_write(target, data, root=root)
    except (OSError, SyncError, UnicodeError, ValueError) as err:
        return fail(f"failed to write: {err}")
    return ok({"bytes": len(data)})
