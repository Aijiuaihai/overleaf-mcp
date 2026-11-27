# Overleaf MCP

English | [简体中文](README.zh-CN.md)

An MCP server for editing, checking, compiling, and synchronizing LaTeX projects locally with Overleaf. Connect Codex, Claude Code, or any stdio MCP client to work on your paper locally and push changes back to the same Overleaf Cloud project — no Overleaf Premium plan required.

Built on top of [ghostiee-11/overleaf-mcp](https://github.com/ghostiee-11/overleaf-mcp), this fork adds nested-folder sync, SHA-256 three-way comparison, reviewed-plan confirmation, conflict blocking, single-file read-back verification with automatic ZIP fallback, and hardened local file protections.

## Highlights

- **Free-Tier Overleaf Cloud Sync**: Updates an existing project in place via its 24-character Project ID, preserving share links and collaborators.
- **Safe Two-Step Writes**: Every writable sync tool defaults to `dry_run=true` and returns a `plan_id` bound to workspace paths, file hashes, directory IDs, and ignore/include rules. Execution stops if anything drifts before writing.
- **Low-Traffic Single-File Verification**: Reuses one editor Socket.IO connection for the project tree and document reads (`joinDoc`), uses single-file HTTP reads for binary assets, tracks History/events for drift, and automatically falls back to ZIP verification when needed.
- **Conflict & Deletion Safety**: Detects three-way conflicts and empty-directory collisions, holds single-sided deletions instead of silently deleting files, and supports explicit per-file conflict resolution.
- **Full Local LaTeX Toolkit**: Includes 7 pure-Python static checks, `latexindent` formatting, `chktex` linting, `latexmk` compilation (`pdflatex` / `xelatex` / `lualatex`), structured log parsing, Overleaf Premium Git sync, and manual ZIP import/export.

## Quick Start

Requires Python 3.11+, [`uv`](https://docs.astral.sh/uv/), and an Overleaf account with access to the target project (edit access is required to push). Commands below are for macOS and Linux.

### 1. Install and Sign In

```bash
git clone https://github.com/Aijiuaihai/overleaf-mcp.git
cd overleaf-mcp
uv sync --locked --extra login

repo_dir="$(pwd -P)"
paper_dir="$HOME/tex/overleaf-paper"
auth_dir="$HOME/.config/overleaf-mcp"
mkdir -p "$paper_dir"
(umask 077; mkdir -p "$auth_dir"; "$repo_dir/.venv/bin/ols" login --path "$auth_dir/.olauth")
chmod 600 "$auth_dir/.olauth"
```

`ols login` opens an interactive browser window and saves your session to `.olauth`. Keep the session file outside your paper workspace. If you already have a valid `.olauth` file, install without the login extra using `uv sync --locked`.

### 2. Connect to an MCP Client

Copy the 24-character Project ID from your Overleaf editor URL (`https://www.overleaf.com/project/<id>`). An empty local directory works for the initial pull.

**Codex CLI:**

```bash
project_id=0123456789abcdef01234567

codex mcp add overleaf \
  --env OVERLEAF_PROJECT_ROOT="$paper_dir" \
  --env OVERLEAF_PROJECT_ID="$project_id" \
  --env OVERLEAF_OLS_COOKIE="$auth_dir/.olauth" \
  -- "$repo_dir/.venv/bin/overleaf-latex-mcp"

codex mcp list
```

For other stdio MCP clients (such as Claude Code or Cursor), point `command` to `$repo_dir/.venv/bin/overleaf-latex-mcp` with the same environment variables.

### 3. Preview, Edit, and Sync

1. Preview the initial download with `sync_pull()` and note the returned `plan_id`.
2. Apply it with `sync_pull(dry_run=false, expected_plan_id="<plan_id>")`.
3. Edit `.tex`, `.bib`, and figure files locally, inspect changes with `sync_diff()`, then preview and apply `sync_push`.
4. When both sides have non-conflicting changes, preview and apply `sync_project`, then confirm with `sync_verify()`.

## Overleaf Cloud Sync Tools

| Tool | Purpose |
| --- | --- |
| `sync_status` | Show Base, Local, and Remote SHA-256 states, sync directions, conflicts, and remote directories. |
| `sync_diff(path=None)` | Show unified Remote → Local text diffs (optional single relative path) and binary hash differences. |
| `sync_pull` | Pull new or updated remote files into the local workspace. |
| `sync_push` | Upload new or updated local files, create nested folders as needed, verify before writing, and read back after upload. |
| `sync_project` | Apply non-conflicting pulls and pushes in a single confirmed run. |
| `sync_resolve_conflict` | Resolve one conflicted file with `path`, `keep="local" \| "remote"`, `expected_local_sha256`, and `expected_remote_sha256`. |
| `sync_verify` | Compare managed file SHA-256 hashes and detect empty-directory/file path collisions. |
| `olsync_list_projects` | List accessible Overleaf projects (name, ID, and access level). |
| `olsync_login_instructions` | Return manual interactive steps for `ols login`. |

Legacy aliases `olsync_pull` and `olsync_push` remain available and enforce the same reviewed-plan confirmation rules.

### Sync Behavior & Safety

- **Scoped Sync**: `sync_pull`, `sync_push`, and `sync_project` accept `paths` (e.g. `["chapters/method.tex"]`). Preview and execution must pass the same `paths`. Unscoped runs block if any managed file conflicts; scoped runs still check target paths and ancestor directories.
- **Verification Modes**: Confirmed pushes take one planning ZIP, then verify uploads via single-file read-back (`verification_mode: "single_file"`) using Overleaf's returned `entity_type` (`doc` via Socket.IO `joinDoc`, `file` via HTTP). If single-file reads, History, or editor events are unavailable or ambiguous, the tool automatically falls back to ZIP and fresh directory-tree verification (`verification_mode: "zip_fallback"` with `verification_fallback`).
- **Conflicts, Deletions & Retries**:
  - Verified base hashes and the last confirmed History version (`remote_to_v`) are stored in `.overleaf-sync/state.json`.
  - Two-sided edits (or first-sync files with differing content) block sync until resolved via `sync_resolve_conflict`.
  - Single-sided deletions are held (`held_deletions`) for manual handling rather than silently deleted.
  - On partial failure, check `completed` and `stopped_at`, then generate a new plan; already matching files are skipped.
  - Overleaf normalizes CRLF to LF in editable documents. If read-back detects a CRLF-only mismatch, the tool reports `crlf_normalized` and preserves your local bytes so you can convert to LF and retry.
  - ZIP downloads automatically retry transient errors and HTTP 429 within a short backoff budget, and report `Retry-After` guidance when rate-limited.
  - Note: Overleaf's web upload endpoint does not provide atomic version preconditions, so a narrow concurrent-overwrite window remains between the final pre-write check and the upload. Sync relies on Overleaf's internal web editor endpoints, which may change without notice.

## Ignore & Include Rules

Create `.overleafignore` in the workspace root using `.gitignore` syntax to exclude files from sync:

```gitignore
/notes/
/main.pdf
*.bak
```

Session files, common credentials, Git metadata, and `.overleaf-sync/` are always protected. Common LaTeX build artifacts, temporary files, and local helper docs are excluded by default. PDFs are allowed as paper assets unless excluded (such as `/main.pdf`).

To restrict which **new** local files can be uploaded by web sync, add `.overleafinclude`:

```gitignore
/chapters/
/figures/**/*.pdf
/bibliography.bib
!/chapters/drafts/
```

Positive patterns allow new local files; `!` patterns revoke inclusion; an empty `.overleafinclude` pauses adding any new local files. Existing remote or Base-tracked files continue to sync normally, and hard protections plus `.overleafignore` always take precedence. Excluded new local files appear in `unlisted_local_files`.

## Local LaTeX Tools & Other Modes

| Category | Tools |
| --- | --- |
| Structure & File I/O | `get_project_structure`, `list_tex_files`, `read_tex_file`, `write_tex_file` |
| Static Checks | `check_math`, `check_figures`, `check_table`, `suggest_table_fix`, `check_packages`, `check_consistency`, `find_unused_labels_and_refs` |
| Formatting | `format_file`, `format_snippet`, `check_formatting` (requires `latexindent`) |
| Linting & Compilation | `lint_file` (requires `chktex`), `compile` (requires `latexmk`), `explain_log` |
| Overleaf Premium Git | `pull_from_overleaf`, `push_to_overleaf`, `overleaf_status` |
| Manual ZIP Bridge | `import_overleaf_zip`, `export_overleaf_zip` |
| Environment Check | `detect_capabilities` |

- **Workspace-Only Mode**: File tools and all 7 static checks work with just `OVERLEAF_PROJECT_ROOT` configured. Local file tools block access to credentials, Git metadata, sync state, and symlinks/hardlinks.
- **Compilation**: `compile(path, engine="pdflatex")` supports `pdflatex`, `xelatex`, and `lualatex`, outputs PDFs to `.build/`, and invokes `latexmk` with `-norc -no-shell-escape`. Formatter logs are isolated in temporary directories, and tool timeouts return structured errors.
- **Manual ZIP Bridge**: Paths are resolved relative to the workspace (rejecting `../` traversal), protected files are skipped, and overwriting differing local files requires `overwrite=true`. Exports write atomically inside the workspace. Archives are bounded (128 MiB compressed, 20,000 entries, 64 MiB per file, 256 MiB expanded total).
- **Premium Git**: Verifies both fetch and push URLs against `OVERLEAF_GIT_URL`, preserves your configured Git author identity, stages only eligible files, retries pending unpushed commits, and supports `overleaf_status(refresh=true)` with Unicode rename reporting (`renamed_files`).

## Environment Variables

| Variable | Description |
| --- | --- |
| `OVERLEAF_PROJECT_ROOT` | **Required.** Absolute path to an existing local workspace directory. |
| `OVERLEAF_PROJECT_ID` | 24-character Overleaf Project ID required by `sync_*` tools. |
| `OVERLEAF_OLS_COOKIE` | Path to the `.olauth` session file (defaults to `<root>/.olauth`). |
| `OVERLEAF_PROJECT_NAME` | Legacy project-name fallback for `olsync_pull` / `olsync_push` (stops if ambiguous). |
| `OVERLEAF_GIT_URL` / `OVERLEAF_GIT_TOKEN` | Enable Overleaf Premium Git tools when both are set. |

## Upstream & License

Forked from [ghostiee-11/overleaf-mcp](https://github.com/ghostiee-11/overleaf-mcp). See [docs/demo.md](docs/demo.md) for upstream feature demos. Licensed under the [MIT License](LICENSE). This project is independent of and not affiliated with Overleaf Ltd.
