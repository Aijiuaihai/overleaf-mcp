# Overleaf MCP

[English](README.md) | 简体中文

用于本地编辑、静态检查、编译和同步 LaTeX 工程的 MCP 服务。接入 Codex、Claude Code 或任意支持 stdio 的 MCP 客户端后，Agent 可以在本地处理论文并安全写回同一个 Overleaf Cloud 项目，免费账户即可使用。

本项目基于 [ghostiee-11/overleaf-mcp](https://github.com/ghostiee-11/overleaf-mcp) 开发，在原有 LaTeX 检查、格式化与编译能力之上，增加了多级目录同步、SHA-256 三方比较、计划确认机制、冲突阻断、单文件回读校验（含 ZIP 自动兜底）以及更严格的本地文件安全防护。

## 核心特性

- **免费账户直连 Overleaf Cloud**：通过 24 位 Project ID 原地更新现有项目，完整保留分享链接与协作者关系。
- **两步式安全写入**：所有可写同步工具默认 `dry_run=true`，返回绑定工作区路径、文件哈希、目录 ID 与过滤规则的 `plan_id`；执行前若检测到任何漂移立即停止写入。
- **低流量单文件校验**：复用单条编辑器 Socket.IO 连接维护文件树与文本读取（`joinDoc`），二进制素材走单文件 HTTP 读取，结合 History 与实时事件监控远端变更，异常时自动降级到整包 ZIP 兜底。
- **冲突与删除保护**：自动识别双端修改冲突与远端空目录路径冲突，单边删除默认挂起不静默删除，支持按指定哈希逐文件显式解决冲突。
- **完整本地 LaTeX 工具链**：内置 7 项纯 Python 静态检查、`latexindent` 格式化、`chktex` 静态 lint、`latexmk` 多引擎编译（`pdflatex` / `xelatex` / `lualatex`）、结构化日志解析、Overleaf Premium Git 同步以及手动 ZIP 导入导出。

## 快速开始

需要 Python 3.11+、[`uv`](https://docs.astral.sh/uv/) 以及有权访问目标项目的 Overleaf 账户（推送需要编辑权限）。以下命令适用于 macOS 与 Linux。

### 1. 安装并登录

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

`ols login` 会打开交互式浏览器窗口并将登录会话写入 `.olauth`。请将会话文件存放在论文工作区之外。如果已有有效 `.olauth` 文件，可直接用 `uv sync --locked` 安装。

### 2. 接入 MCP 客户端

从 Overleaf 编辑器 URL（`https://www.overleaf.com/project/<id>`）复制 24 位 Project ID。首次拉取可以直接使用空目录。

**Codex CLI：**

```bash
project_id=0123456789abcdef01234567

codex mcp add overleaf \
  --env OVERLEAF_PROJECT_ROOT="$paper_dir" \
  --env OVERLEAF_PROJECT_ID="$project_id" \
  --env OVERLEAF_OLS_COOKIE="$auth_dir/.olauth" \
  -- "$repo_dir/.venv/bin/overleaf-latex-mcp"

codex mcp list
```

在其他支持 stdio 的 MCP 客户端（如 Claude Code、Cursor 等）中，将 `command` 指向 `$repo_dir/.venv/bin/overleaf-latex-mcp` 并配置相同的环境变量即可。

### 3. 预览、编辑与同步

1. 调用 `sync_pull()` 预览首次拉取，记录返回的 `plan_id`。
2. 确认无误后执行 `sync_pull(dry_run=false, expected_plan_id="<plan_id>")`。
3. 在本地修改 `.tex`、`.bib` 和图表文件，用 `sync_diff()` 检查差异，再以相同方式预览并执行 `sync_push`。
4. 两端均有无冲突改动时，预览并执行 `sync_project`，最后用 `sync_verify()` 确认一致。

## Overleaf Cloud 同步工具

| 工具 | 功能 |
| --- | --- |
| `sync_status` | 查看 Base、Local、Remote 三方 SHA-256 状态、同步方向、冲突与远端目录。 |
| `sync_diff(path=None)` | 查看 Remote → Local 的文本统一差异（可指定单个相对路径），二进制文件按哈希对比。 |
| `sync_pull` | 将远端新增或修改的文件拉取到本地工作区。 |
| `sync_push` | 上传本地新增或修改的文件，按需创建多级目录，写前复查并在上传后回读校验。 |
| `sync_project` | 在同一次确认执行中应用双向互不冲突的改动。 |
| `sync_resolve_conflict` | 显式处理单个冲突文件，需传入 `path`、`keep="local" \| "remote"` 以及双端期望 SHA-256。 |
| `sync_verify` | 校验双端受管文件 SHA-256，并检查远端空目录与本地文件的路径冲突。 |
| `olsync_list_projects` | 列出当前登录会话可访问的项目名称、ID 与权限级别。 |
| `olsync_login_instructions` | 返回手动运行 `ols login` 的交互式步骤指引。 |

兼容别名 `olsync_pull` 与 `olsync_push` 仍保留，并遵循相同的计划确认规则。

### 同步机制与安全保障

- **路径作用域**：`sync_pull`、`sync_push` 和 `sync_project` 支持传入 `paths`（如 `["chapters/method.tex"]`），预览与执行须使用相同路径。默认对整个项目规划，任一受管文件冲突即阻断；指定路径时仍会检查目标路径及其祖先目录。
- **单文件校验与 ZIP 兜底**：确认推送时先拉取一次规划 ZIP，随后按 Overleaf 上传回执返回的 `entity_type` 执行单文件回读（`doc` 走 Socket.IO `joinDoc`，`file` 走单文件 HTTP 读取，`verification_mode: "single_file"`）。当单文件读取、History 或实时事件不可用或出现歧义时，自动降级为整包 ZIP 与服务端目录树复核（`verification_mode: "zip_fallback"`，并在 `verification_fallback` 中说明原因）。
- **冲突、删除与重试**：
  - 经过验证的基准哈希与最新确认的 History 版本号（`remote_to_v`）保存在 `.overleaf-sync/state.json`。
  - 双端同时修改（或首次同步遇到同名不同内容的文件）会阻断同步，需通过 `sync_resolve_conflict` 显式确认保留版本。
  - 单边删除不会静默同步，而是记录在 `held_deletions` 中交由用户自行决定。
  - 部分上传失败时可根据 `completed` 与 `stopped_at` 核对进度并重新预览，已一致的文件会自动跳过。
  - Overleaf 会将可编辑文档中的 CRLF 自动转为 LF。若回读发现仅存在此类换行差异，工具会报告 `crlf_normalized` 并保留本地原字节，转为 LF 后重新预览同步即可。
  - ZIP 下载遇到短暂网络波动或 HTTP 429 时会自动进行有限次退避重试，限流时间较长时会返回服务端 `Retry-After` 建议等待时长。
  - 说明：Overleaf 网页上传接口本身不提供原子版本前置条件，最后一次写前复查与上传之间仍存在极短并发窗口；同步依赖 Overleaf 网页编辑器内部接口，服务端接口变动可能影响兼容性。

## 排除与新增文件纳入规则

在工作区根目录创建 `.overleafignore`（Git 语法）以排除无需同步的路径：

```gitignore
/notes/
/main.pdf
*.bak
```

登录会话、常见凭据、Git 元数据与 `.overleaf-sync/` 始终受到硬性保护；常见编译产物、临时文件与本地辅助文档默认排除。PDF 默认作为论文素材参与同步，如需排除本地编译产物（如 `/main.pdf`）可显式写入忽略规则。

若要限制网页同步纳入的**本地新增文件**，可在根目录创建 `.overleafinclude`：

```gitignore
/chapters/
/figures/**/*.pdf
/bibliography.bib
!/chapters/drafts/
```

正向规则纳入新增文件，`!` 规则撤销纳入，空文件表示暂停纳入所有本地新增文件。已存在于远端或 Base 中的受管文件不受影响，硬性保护与 `.overleafignore` 始终优先。未纳入的本地新增文件会列在 `unlisted_local_files` 中。

## 本地 LaTeX 工具与其他同步模式

| 分类 | 工具 |
| --- | --- |
| 结构解析与文件读写 | `get_project_structure`、`list_tex_files`、`read_tex_file`、`write_tex_file` |
| 静态检查 | `check_math`、`check_figures`、`check_table`、`suggest_table_fix`、`check_packages`、`check_consistency`、`find_unused_labels_and_refs` |
| 格式化 | `format_file`、`format_snippet`、`check_formatting`（需安装 `latexindent`） |
| Lint 与本地编译 | `lint_file`（需安装 `chktex`）、`compile`（需安装 `latexmk`）、`explain_log` |
| Overleaf Premium Git | `pull_from_overleaf`、`push_to_overleaf`、`overleaf_status` |
| 手动 ZIP 导入导出 | `import_overleaf_zip`、`export_overleaf_zip` |
| 环境探测 | `detect_capabilities` |

- **纯本地模式**：仅配置 `OVERLEAF_PROJECT_ROOT` 即可使用文件工具与全部 7 项静态检查。本地文件工具同样拒绝访问凭据、Git 元数据、同步状态以及符号链接/硬链接。
- **本地编译与格式化**：`compile(path, engine="pdflatex")` 支持 `pdflatex`、`xelatex` 与 `lualatex`，PDF 输出至 `.build/`，并以 `-norc -no-shell-escape` 调用 `latexmk`。格式化日志隔离在临时目录，外部工具超时均返回结构化错误。
- **手动 ZIP 导入导出**：相对路径以工作区为基准（拒绝 `../` 越界），导入自动跳过受保护路径，覆盖已有不同内容需显式传 `overwrite=true`；导出限制在工作区内并采用原子写入。压缩包解析设有安全上限（压缩包 128 MiB、20,000 个条目、单文件 64 MiB、总解压 256 MiB）。
- **Premium Git**：同时校验上游 fetch 与 push URL，保留本机已配置的 Git 作者信息，仅暂存合格文件，支持重试已提交未推送的改动；`overleaf_status(refresh=true)` 支持实时拉取上游状态，并在 `renamed_files` 中准确返回 Unicode 重命名记录。

## 环境变量

| 变量 | 用途 |
| --- | --- |
| `OVERLEAF_PROJECT_ROOT` | **必填**，已存在的本地工作区绝对路径。 |
| `OVERLEAF_PROJECT_ID` | `sync_*` 工具所需的 24 位 Overleaf Project ID。 |
| `OVERLEAF_OLS_COOKIE` | `.olauth` 会话文件路径（默认读取工作区根目录的 `.olauth`）。 |
| `OVERLEAF_PROJECT_NAME` | 旧版 `olsync_pull` / `olsync_push` 的项目名称回退配置（重名会停止）。 |
| `OVERLEAF_GIT_URL` / `OVERLEAF_GIT_TOKEN` | 同时配置时启用 Overleaf Premium Git 同步工具。 |

## 上游与许可

本项目 fork 自 [ghostiee-11/overleaf-mcp](https://github.com/ghostiee-11/overleaf-mcp)，上游功能演示见 [docs/demo.md](docs/demo.md)。采用 [MIT 许可证](LICENSE) 发布，本项目独立于 Overleaf Ltd.。
