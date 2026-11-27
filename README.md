# Overleaf MCP

用于本地编辑、检查和同步 LaTeX 工程的 MCP 服务。Codex 或其他支持 stdio 的 MCP 客户端可以在本地处理论文，再把变更写回同一个 Overleaf Cloud 项目。免费账户可使用网页会话按固定 ID 更新现有项目，沿用该项目的分享链接和协作关系。

本 fork 在上游的 LaTeX 检查、格式化和编译工具之上，增加了多级目录同步、SHA-256 三方比较、冲突阻断、上传回读和失败重试。

## 快速开始

需要 Python 3.11+、`uv` 和有权访问目标项目的 Overleaf 账户。推送需要该项目的编辑权限。下面的命令适用于 macOS 和 Linux。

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

`ols login` 打开交互式登录窗口并把会话写入 `.olauth`。已有有效会话文件时，可以用 `uv sync --locked` 安装服务，然后配置该文件的路径。请将会话文件放在论文工作区之外。

### 2. 接入 Codex

从 Overleaf 编辑器 URL `https://www.overleaf.com/project/<id>` 复制 24 位 Project ID。保留下方命令中的引号，并替换示例 ID。首次拉取可使用空工作区。

```bash
project_id=0123456789abcdef01234567

codex mcp add overleaf \
  --env OVERLEAF_PROJECT_ROOT="$paper_dir" \
  --env OVERLEAF_PROJECT_ID="$project_id" \
  --env OVERLEAF_OLS_COOKIE="$auth_dir/.olauth" \
  -- "$repo_dir/.venv/bin/overleaf-latex-mcp"

codex mcp list
```

在其他 stdio MCP 客户端中，将 `command` 指向同一个本地可执行文件，并设置相同的环境变量。

### 3. 预览、编辑与同步

1. 调用 `sync_pull()` 预览首次拉取，记录返回的 `plan_id`。
2. 确认计划后，调用同一个工具，传入 `dry_run=false` 和 `expected_plan_id=<刚才的 plan_id>`。
3. 在本地修改论文、参考文献和图表资源。用 `sync_diff` 查看差异，再按相同方式预览并执行 `sync_push`。
4. 两边都有可同步的改动时，预览并执行 `sync_project`。最后调用 `sync_verify`。

## Overleaf 同步工具

| 工具 | 功能 |
| --- | --- |
| `sync_status` | 查看 Base、Local、Remote 三方哈希、同步方向、冲突和目录。 |
| `sync_diff(path=None)` | 查看 Remote → Local 的文本差异。可指定一个相对路径，二进制文件通过哈希比较。 |
| `sync_pull` | 拉取远端新增或修改的文件。 |
| `sync_push` | 上传本地新增或修改的文件，按需创建多级目录，写前复查并在上传后回读。 |
| `sync_project` | 同一次执行中应用两个方向上互不冲突的改动。 |
| `sync_resolve_conflict` | 处理单个冲突文件。传入 `path`、`keep="local"` 或 `"remote"`，以及 `expected_local_sha256` 和 `expected_remote_sha256`。 |
| `sync_verify` | 比较两边受管文件的 SHA-256，检查远端空目录与本地文件的路径冲突。目录查询失败时，`consistent` 为 `null`。 |

四个可写的网页同步工具默认 `dry_run=true`。实际执行需要同一工具的 `plan_id`。预览绑定工作区、Project ID、路径、文件哈希、目录标识和规则文件。复查发现计划漂移时会停止写入，需要重新预览和确认。

`sync_pull`、`sync_push` 和 `sync_project` 接受 `paths`，例如 `["chapters/method.tex"]`。预览和执行须使用相同路径。默认对整个项目规划，发现任一受管文件冲突就停止整个计划。指定路径的操作仍检查该路径和其祖先目录。

同步支持 `.tex`、`.bib`、`.sty`、`.cls`、图像和 PDF 等资源。确认执行时先读取一次源码 ZIP 来复核计划。快路径在同一条 Socket.IO 连接上保留文件树，结合 History 和实时变更事件检查远端状态。已有文件在上传前单独读取并核对 SHA-256。上传后按 Overleaf 回执的实体类型读取文本或二进制字节，因此正常情况下无需再下载整包。独立的 dry-run 另需一次规划读取。新建目录后会额外查一次服务端目录树，再上传到已确认的目录。

推送结果和每个已完成的文件会返回 `verification_mode`（`single_file` 或 `zip_fallback`）。触发 ZIP 兜底时，`verification_fallback` 说明原因。单文件读取失败或返回非 200 时会用 ZIP 复核。History 或编辑器连接持续不可用时，可以降级为逐文件的写前、写后整包校验。

确认过的 History 版本会保存为 `remote_to_v`。旧状态文件仍可读取。返回的 History 窗口无法覆盖已保存版本时，本次规划 ZIP 会建立新的起点。History 进度或实时事件无法解释时，工具会下载 ZIP 并重新读取目录树。文件哈希和目录均与预期一致时继续执行，发现差异时停止。

`olsync_list_projects` 可列出可访问的项目名、ID 和权限，`olsync_login_instructions` 提供登录指引。兼容工具 `olsync_pull` 和 `olsync_push` 使用相同的计划确认规则。

## 冲突与重试

- 首次实际同步绑定固定 Project ID，并在 `.overleaf-sync/state.json` 记录经过验证的基准哈希。两边独立修改同一个文件时，返回冲突路径、三方哈希和可用的文本差异。首次同步遇到同名但内容不同的文件也会暂停。
- 要确认某一版本，先查看 `sync_diff`，再用两边的当前 SHA-256 预览 `sync_resolve_conflict`。若已手工合并到本地，选择 `keep="local"`，以当前本地合并稿的哈希进行确认。第三方在确认期间修改文件时会触发重新审阅。
- 部分上传失败时，根据 `completed` 和 `stopped_at` 核对进度，再生成新的计划。已一致的文件会跳过。单边删除继续挂起，由用户处理。
- 拉取结果中的 `completed` 记录已落盘并更新 Base 的文件。拉取后二次检查发现远端又有修改时，`post_pull_verification` 返回 `remote_changed`。校验请求失败时返回 `unavailable`，`consistent` 为 `null`，并附 `verification_error`。
- Overleaf 会把可编辑文档的 CRLF 转成 LF。检测到仅有这种换行差异时，工具会报告 `crlf_normalized`，并保留本地原字节与上次基准。将本地文件改为 LF 后重新预览同步。
- 网页上传缺少原子版本前置条件。最后一次复查与上传之间仍存在并发覆盖窗口。
- ZIP 下载遇到 HTTP 429 或短暂传输中断时最多重试两次，退避等待累计最多 10 秒。服务端要求等待更久时，工具会返回 `Retry-After` 所示的时长。上传或创建目录遇到 429 时也会报告建议等待时间，之后可以复查状态并生成新计划。

## 同步排除与新增文件纳入规则

在工作区根目录创建 `.overleafignore`，按 Git 风格排除路径。例如：

```gitignore
/notes/
/main.pdf
*.bak
```

会话、常见凭据、Git 元数据和同步状态始终排除。默认规则也排除常见编译产物、临时文件和本地辅助文档。PDF 默认可作为论文素材，`/main.pdf` 这类本地输出可单独排除。

需要限制网页同步纳入的新文件时，创建 `.overleafinclude`。正向模式纳入本地新增文件，`!` 模式撤销纳入。空文件表示暂停纳入全部本地新增文件。已存在于远端或 Base 的受管文件仍可同步，硬性保护和 `.overleafignore` 优先生效。未纳入的本地新增文件在 `unlisted_local_files` 中列出。

```gitignore
/chapters/
/figures/**/*.pdf
/bibliography.bib
!/chapters/drafts/
```

## 本地 LaTeX 工具与其他模式

| 场景 | 工具 |
| --- | --- |
| 项目结构与文件编辑 | `get_project_structure`、`list_tex_files`、`read_tex_file`、`write_tex_file` |
| 静态检查 | `check_math`、`check_figures`、`check_table`、`suggest_table_fix`、`check_packages`、`check_consistency`、`find_unused_labels_and_refs` |
| 格式化 | `format_file`、`format_snippet`、`check_formatting`，需要 `latexindent` |
| Lint 与本地编译 | `lint_file` 需要 `chktex`，`compile` 需要 `latexmk`，`explain_log` 将 LaTeX 日志解析成结构化结果 |
| Overleaf Premium Git | `pull_from_overleaf`、`push_to_overleaf`、`overleaf_status` |
| 手动 ZIP 导入与导出 | `import_overleaf_zip`、`export_overleaf_zip` |

可用 `detect_capabilities` 检查本机的 LaTeX 工具。只配置本地工作区也可以使用文件工具和静态检查。本地文件工具拒绝访问会话凭据、Git 元数据、同步状态和指向其他文件的链接。

`compile(path, engine="pdflatex")` 也接受 `xelatex` 和 `lualatex`，PDF 输出到 `.build/`。编译以 `-norc` 和 `-no-shell-escape` 调用 latexmk，对输入的 TeX 及其依赖仍应按受信任项目处理。格式化日志保存在临时目录，编译、格式化和检查超时时返回结构化错误。

手动 ZIP 导入和导出使用工作区内的路径，导入会跳过受保护路径。覆盖本地已有的不同内容需要显式传入 `overwrite=true`。ZIP 导入和 Cloud 下载接受最多 128 MiB 的压缩包。ZIP 解析接受最多 20,000 个条目，受管文件解压后每个最多 64 MiB，合计最多 256 MiB。导出使用临时文件和原子替换。

Premium Git 会核对上游的 fetch 和 push URL，使用现有 Git 作者配置，再暂存合格文件。已提交但未推送的改动可以重试。可调用 `overleaf_status(refresh=true)` 查询实时上游状态，重命名会在 `renamed_files` 中返回原路径和新路径。

### 环境变量

| 变量 | 用途 |
| --- | --- |
| `OVERLEAF_PROJECT_ROOT` | 必填，已存在的本地工作区绝对路径。 |
| `OVERLEAF_PROJECT_ID` | `sync_*` 所需的 Overleaf Project ID。 |
| `OVERLEAF_OLS_COOKIE` | 会话文件路径。默认读取工作区中的 `.olauth`。 |
| `OVERLEAF_PROJECT_NAME` | 旧版 `olsync_pull` / `olsync_push` 的名称回退配置。同名项目会导致停止。 |
| `OVERLEAF_GIT_URL` / `OVERLEAF_GIT_TOKEN` | 同时配置时启用 Premium Git 工具。 |

## Overleaf Cloud 真机验收

在独立测试项目中完成了以下验收。远端改动通过单独的已认证编辑器会话提交。

| 场景 | 实测结果 |
| --- | --- |
| 下载、嵌套上传与回读 | 下载 `main.tex`，创建三层目录，上传嵌套的 `.tex` 和 `.png`。重新下载 ZIP 后核对 SHA-256，更新已有文档后再次通过 `sync_verify`。 |
| 增量与双向同步 | 无改动重跑上传 0 个文件。双向预览保持两边原样，执行时完成一次拉取和一次上传。 |
| 单文件回读 | 一次确认执行上传两个文档和一个 PNG，只下载一次规划 ZIP，并复用一次 Socket.IO 握手。 |
| 单文件读取兜底 | 在 Cloud 上传时注入二进制回读 302。该文件额外下载一次 ZIP 完成验证，后续文档继续使用单文件回读。 |
| 同一文件出现两端改动 | 返回三方哈希和行级差异。push、pull 和双向同步均停止，重新下载确认两边改动仍在。 |
| 推送进行中发生远端编辑 | 独立会话在实际执行的写前检查期间修改同一测试文件。工具通过 ZIP 复核后停止上传，两端编辑均保留。 |
| 删除、排除规则与部分失败 | 本地删除被挂起。重新下载的远端 ZIP 确认排除了测试凭据、忽略的文档和编译产物。在客户端注入第二个文件的上传失败后，重试仅上传待完成的文件。 |
| 远端空目录与本地同名文件 | 在独立测试项目中新建空目录。`sync_verify` 报告路径冲突，`sync_pull` 阻止执行。本地测试文件移除后，两端文件哈希一致。 |

真机验收针对 Overleaf Cloud。同步使用 Overleaf 网页编辑器的内部接口，服务端接口变更可能影响兼容性。

## 开发

```bash
uv sync --locked --extra dev
uv run pytest
uv run ruff check .
```

安装 `latexindent`、`chktex` 和 `latexmk` 可运行相应的集成测试。日常测试使用本地样例和模拟的 Overleaf 响应。可以在已知的独立测试项目上运行可选的 Cloud 回归。项目名称须有 `MCP Cloud Sync Smoke ` 前缀，运行前请给出该测试项目的实际 ID 和全名。

```bash
OVERLEAF_CLOUD_TEST_PROJECT_ID='独立测试项目的 24 位 ID' \
OVERLEAF_CLOUD_TEST_PROJECT_NAME='MCP Cloud Sync Smoke 独立测试项目名称' \
OVERLEAF_CLOUD_TEST_COOKIE='/absolute/path/to/.olauth' \
uv run pytest -q -s tests/tools/test_overleaf_cloud.py
```

测试会核对编辑器返回的项目 ID 和名称，只创建和更新该次运行生成的测试文件与目录。

## 上游与许可

本项目 fork 自 [ghostiee-11/overleaf-mcp](https://github.com/ghostiee-11/overleaf-mcp)。上游功能演示见 [docs/demo.md](docs/demo.md)，项目采用 [MIT 许可证](LICENSE)。本项目独立于 Overleaf Ltd.。
