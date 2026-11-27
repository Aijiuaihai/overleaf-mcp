"""Manual project ZIP import and export with the shared file protections."""

import zipfile
from pathlib import Path
from typing import Any

from overleaf_mcp.tools.sync_files import (
    MAX_ARCHIVE_BYTES,
    IgnoreRules,
    SyncError,
    atomic_output,
    atomic_write,
    ensure_local_directory,
    local_file,
    local_snapshot,
    local_target,
    namespace_conflicts,
    read_regular,
    workspace_file,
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
    if not zip_path.is_absolute():
        zip_path = root / zip_path
    try:
        rules = IgnoreRules(root, cookie_path)
        zip_root = root if zip_path.is_relative_to(root) else None
        archive = zip_snapshot(read_regular(zip_path, root=zip_root, limit=MAX_ARCHIVE_BYTES), rules)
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
                ensure_local_directory(root, path)

        count = 0
        for path, file in archive.files.items():
            baseline = local.files.get(path)
            if baseline is not None and baseline.digest == file.digest:
                continue

            def check() -> None:
                current = local_file(root, path)
                if current != baseline or IgnoreRules(root, cookie_path).fingerprint != rules.fingerprint:
                    raise SyncError(f"local ZIP import destination changed: {path}")

            target = local_target(root, path)
            check()
            atomic_write(target, file.content, root=root, check=check, create_only=baseline is None)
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
        output = workspace_file(root, out_path, cookie_path)
        rules = IgnoreRules(root, cookie_path)
        snapshot = local_snapshot(root, rules, excluding={output.relative_to(root).as_posix()})
        with atomic_output(output, root=root) as stream:
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                for path, file in snapshot.files.items():
                    archive.writestr(path, file.content)
                    entries += 1
            size = stream.tell()
        return ok({"bytes": size, "entries": entries})
    except (OSError, SyncError, ValueError) as err:
        return fail(f"export failed: {err}")
