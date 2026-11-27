"""Manual project ZIP import and export with the shared file protections."""

import zipfile
from pathlib import Path
from typing import Any

from overleaf_mcp.tools.sync_files import (
    IgnoreRules,
    SyncError,
    atomic_write,
    local_file,
    local_snapshot,
    local_target,
    namespace_conflicts,
    zip_snapshot,
)
from overleaf_mcp.types import ToolResult, fail, ok


def import_overleaf_zip(
    project_root: Path,
    zip_path: Path,
    cookie_path: str | None = None,
    *,
    overwrite: bool = False,
) -> ToolResult[dict[str, Any]]:
    root = project_root.resolve()
    try:
        rules = IgnoreRules(root, cookie_path)
        archive = zip_snapshot(zip_path.read_bytes(), rules)
        local = local_snapshot(root, rules)
        conflicts = namespace_conflicts(local, archive)
        if not overwrite:
            conflicts.extend(
                {"path": path, "state": "existing_file_differs"}
                for path, file in archive.files.items()
                if path in local.files and local.files[path].digest != file.digest
            )
        if conflicts:
            return ToolResult(ok=False, error="ZIP import conflicts with local paths", data={
                "files_extracted": 0, "conflicts": conflicts,
            })

        for path, kind in archive.layout.items():
            if kind == "directory" and path not in local.layout:
                local_target(root, f"{path}/placeholder", create_parents=True)

        count = 0
        for path, file in archive.files.items():
            baseline = local.files.get(path)
            if baseline is not None and baseline.digest == file.digest:
                continue

            def check() -> None:
                current = local_file(root, path)
                if current != baseline or IgnoreRules(root, cookie_path).fingerprint != rules.fingerprint:
                    raise SyncError(f"local ZIP import destination changed: {path}")

            target = local_target(root, path, create_parents=True)
            check()
            atomic_write(target, file.content, check=check, create_only=baseline is None)
            count += 1
        return ok({"files_extracted": count})
    except (OSError, SyncError) as err:
        return fail(f"import failed: {err}")


def export_overleaf_zip(
    project_root: Path, out_path: Path, cookie_path: str | None = None
) -> ToolResult[dict[str, Any]]:
    root = project_root.resolve()
    entries = 0
    try:
        rules = IgnoreRules(root, cookie_path)
        output = out_path.resolve()
        if (
            (output.is_relative_to(root) and rules.protected(output.relative_to(root).as_posix()))
            or (cookie_path and output == Path(cookie_path).resolve())
            or out_path.is_symlink()
            or (out_path.exists() and out_path.stat().st_nlink != 1)
        ):
            return fail("refusing to export ZIP over a protected or linked path")
        snapshot = local_snapshot(root, rules)
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for path, file in snapshot.files.items():
                if root / path != output:
                    zf.writestr(path, file.content)
                    entries += 1
        return ok({"bytes": out_path.stat().st_size, "entries": entries})
    except (OSError, SyncError) as err:
        return fail(f"export failed: {err}")
