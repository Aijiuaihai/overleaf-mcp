# Changelog

All notable changes to this project are documented here. This project adheres to
[Semantic Versioning](https://semver.org/).

## Unreleased

- Bind every web sync write to the SHA-256 ID of its reviewed dry-run.
- Add optional strict inclusion of new local files, path-scoped sync, and explicit
  single-file conflict resolution with reviewed hashes for both copies.
- Apply shared path protection to ZIP import and pin Premium Git operations to
  the configured upstream. Retry pending Git commits without requiring a new edit.
- Reuse one editor WebSocket for push checks and route read-back by the upload
  receipt's entity type. Use History and project events to detect drift, retain
  the planning ZIP, and fall back when single-file verification is unavailable.
- Persist the confirmed History version and surface ZIP fallback and CRLF
  normalization in sync results.
- Continue after ambiguous History or editor events when a fresh ZIP and
  server tree agree. Refresh the server tree after creating directories.
- Resolve relative ZIP import paths from the project root.
- Add opt-in live regression coverage for a separately identified Cloud test project.
- Protect credentials and project metadata in local tools, and confine ZIP
  output to the workspace with atomic writes and bounded archive reads.
- Report remote empty-directory collisions in pull and verify. Distinguish
  applied pulls from post-pull freshness checks.
- Back off ZIP reads on rate limits and interrupted transfers, report mutation
  retry hints, and surface legacy Socket.IO errors and disconnects.
- Preserve configured Git author details and Unicode rename paths. Submit the
  Git token only to password prompts.
- Support XeLaTeX and LuaLaTeX, report LaTeX tool timeouts, isolate formatter
  logs, and recognize citations with optional arguments. Remove unused Socket.IO
  client dependencies.

## 1.0.1 — 2026-07-06

### Fixed

- **Images now render on the PyPI project page.** The README referenced images
  with repo-relative paths (`docs/*.png`), which PyPI cannot resolve. Switched to
  absolute `raw.githubusercontent.com` URLs so the hero, screenshot, before/after,
  architecture, and logo images display on both PyPI and GitHub.

## 1.0.0 — 2026-07-06

First public release, published to PyPI as
[`overleaf-latex-mcp`](https://pypi.org/project/overleaf-latex-mcp/).

### Highlights

- **MCP server for Overleaf + LaTeX.** Plug it into Claude Code, GitHub Copilot,
  Google Antigravity, or any MCP stdio client and let the agent read, draft,
  lint, format, fix, compile, and sync your LaTeX project.
- **Free-tier Overleaf sync.** Native `olsync_pull` / `olsync_push` work without
  Overleaf Premium, so an agent can do `pull → edit → push` in one turn. Premium
  git sync and a manual ZIP round-trip are also supported.
- **24 MCP tools**, including 7 pure-Python static checks (math brackets,
  align-column drift, figure completeness, table column match, package conflicts,
  heading-case consistency, dangling refs / unused labels / uncited entries).
- **Graceful degradation.** `latexindent`, `chktex`, and `latexmk` are optional;
  missing binaries are reported via `detect_capabilities` and the server always
  starts.
- **Log translation.** `explain_log` turns cryptic LaTeX compile output into
  structured errors with one-line fixes.

### Install

```bash
uvx overleaf-latex-mcp            # run without installing
uv tool install overleaf-latex-mcp
pipx install overleaf-latex-mcp
```

### Notes

- The PyPI distribution is named `overleaf-latex-mcp` (the name `overleaf-mcp` is
  held by an unrelated project); the import package remains `overleaf_mcp`.
- Requires Python 3.11+.
