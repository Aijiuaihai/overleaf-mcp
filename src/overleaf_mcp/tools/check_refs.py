"""Detect dangling \\ref, unused \\label, and uncited bib entries."""
import re
from pathlib import Path

from overleaf_mcp.checks.findings import Finding
from overleaf_mcp.parse.tokens import strip_comments
from overleaf_mcp.tools.files import list_tex_files, read_tex_file
from overleaf_mcp.types import ToolResult, ok

_COMMAND_RE = re.compile(
    r"\\(?:(?P<label>label)|(?P<ref>ref|eqref|pageref|cref|Cref|autoref)"
    r"|(?P<cite>cite|citep|citet|parencite|textcite|autocite|footcite|nocite))"
    r"\*?\s*(?:\[[^\]]*\]\s*){0,2}\{(?P<keys>[^{}]+)\}"
)


def find_unused_labels_and_refs(project_root: Path, cookie_path: str | None = None) -> ToolResult[list[dict]]:
    list_r = list_tex_files(project_root, cookie_path)
    if not list_r.ok:
        return list_r

    findings: list[Finding] = []
    labels: dict[str, dict] = {}
    refs: dict[str, list[dict]] = {}
    cites: set[str] = set()

    for rel in [f for f in list_r.data if f.endswith(".tex")]:
        read = read_tex_file(project_root, rel, cookie_path)
        if not read.ok:
            return read
        content = strip_comments(read.data["content"])
        line, cursor = 1, 0
        for match in _COMMAND_RE.finditer(content):
            line += content.count("\n", cursor, match.start())
            cursor = match.start()
            keys = [key.strip() for key in match["keys"].split(",")]
            if match["label"]:
                labels[match["keys"].strip()] = {"file": rel, "line": line}
            elif match["ref"]:
                for key in keys:
                    refs.setdefault(key, []).append({"file": rel, "line": line})
            else:
                cites.update(keys)


    for key, occs in refs.items():
        if key not in labels:
            for occ in occs:
                findings.append(
                    Finding(
                        file=occ["file"], line=occ["line"], code="REF_DANGLING",
                        message=f"\\ref{{{key}}} has no matching \\label{{{key}}}",
                        severity="error",
                    )
                )

    for key, pos in labels.items():
        if key not in refs:
            findings.append(
                Finding(
                    file=pos["file"], line=pos["line"], code="LABEL_UNUSED",
                    message=f"\\label{{{key}}} is never referenced", severity="info",
                )
            )

    bib_keys: dict[str, dict] = {}
    for rel in [f for f in list_r.data if f.endswith(".bib")]:
        read = read_tex_file(project_root, rel, cookie_path)
        if not read.ok:
            return read
        content = strip_comments(read.data["content"])
        for i, line in enumerate(content.splitlines(), 1):
            m = re.match(r"^@\w+\s*\{\s*([^,\s]+)", line)
            if m:
                bib_keys[m.group(1)] = {"file": rel, "line": i}
    for key, pos in bib_keys.items():
        if key not in cites and "*" not in cites:
            findings.append(
                Finding(
                    file=pos["file"], line=pos["line"], code="BIB_UNUSED",
                    message=f'bib entry "{key}" is never cited', severity="info",
                )
            )

    return ok([f.to_dict() for f in findings])
