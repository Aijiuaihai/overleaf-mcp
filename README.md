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

1. 调用 `sync_pull(dry_run=true)` 查看首次拉取计划，再以 `dry_run=false` 执行。
2. 在本地编辑论文、参考文献、宏包、样式和图表资源。可先运行静态检查或本地编译。
3. 用 `sync_diff` 检查差异。调用 `sync_push` 预览上传计划，确认后以 `dry_run=false` 执行。
4. 调用 `sync_verify` 检查本地和 Overleaf 的受管文件是否一致。两边都存在可同步改动时，用 `sync_project` 预览并执行双向计划。

## Overleaf 同步工具

| 工具 | 功能 |
| --- | --- |
| `sync_status` | 查看每个受管文件的 Base、Local、Remote SHA-256、同步方向、冲突和远端目录。 |
| `sync_diff(path=None)` | 查看 Remote → Local 的统一差异。可指定一个相对路径。二进制文件通过哈希比较。 |
| `sync_pull(dry_run=False)` | 拉取远端新增或修改的文件。传入 `dry_run=true` 可预览。 |
| `sync_push(dry_run=True)` | 增量上传本地新增或修改的文件，按需创建多级目录，并在上传后重新下载源码核对哈希。 |
| `sync_project(dry_run=True)` | 在一次执行中应用两个方向上互不冲突的改动。 |
| `sync_verify` | 比较两边的受管文件列表和 SHA-256，返回 `consistent`。 |

同步支持 `.tex`、`.bib`、`.sty`、`.cls` 以及图像、PDF 等二进制资源。推送只上传内容有变化的文件。预览会访问 Overleaf 获取当前状态，实际执行时会重新计算计划。

`olsync_list_projects` 可查看会话可访问的项目名、ID 和权限，`olsync_login_instructions` 提供登录指引。`olsync_pull` 和 `olsync_push` 仍可调用，并使用相同的同步检查。

## 冲突处理与重试

首次实际同步通过计划检查后，工作区绑定到固定 Project ID。`.overleaf-sync/state.json` 保存受管文件经过核对的基准哈希（Base）。同步时会将 Base 与本地内容（Local）、远端内容（Remote）对照。

- 同一路径在两边被修改成不同内容时，实际同步会返回冲突路径、三方哈希和可用的文本差异，并停止本次写入。首次同步时，两边已有的同名不同内容也按冲突处理。
- 处理冲突时，可以先保存两个版本，再在本地或 Overleaf 确定最终内容。同步工具会保留待处理的单边删除。跨端删除和自动合并需要人工处理。
- 上传前会复查远端状态，上传后会回读并逐文件保存已确认的哈希。如果中途失败，可根据 `completed` 和 `stopped_at` 查看进度，再预览重试。两端已经一致的文件会跳过上传。
- 网页上传接口缺少原子的版本前置条件。最后一次复查与上传之间仍存在并发覆盖窗口。Overleaf 返回 HTTP 429 时，等待限流解除后重新查看状态再重试。

## 同步排除规则

在论文工作区根目录创建 `.overleafignore`，使用与 `.gitignore` 相同的通配规则。例如，可以排除以下路径。

```gitignore
/notes/
/main.pdf
*.bak
```

Git 元数据、会话文件、常见凭据和同步状态文件始终排除。默认规则还排除常见 LaTeX 编译产物、临时文件和本地辅助文档。请在规则中添加这篇论文特有的敏感文件和本地输出。PDF 可能是插图素材，因此默认纳入，`/main.pdf` 这类编译输出可单独排除。

## 本地 LaTeX 工具与其他模式

| 场景 | 工具 |
| --- | --- |
| 项目结构与文件编辑 | `get_project_structure`、`list_tex_files`、`read_tex_file`、`write_tex_file` |
| 静态检查 | `check_math`、`check_figures`、`check_table`、`suggest_table_fix`、`check_packages`、`check_consistency`、`find_unused_labels_and_refs` |
| 格式化 | `format_file`、`format_snippet`、`check_formatting`，需要 `latexindent` |
| Lint 与本地编译 | `lint_file` 需要 `chktex`，`compile` 需要 `latexmk`，`explain_log` 将 LaTeX 日志解析成结构化结果 |
| Overleaf Premium Git | `pull_from_overleaf`、`push_to_overleaf`、`overleaf_status` |
| 手动 ZIP 导入与导出 | `import_overleaf_zip`、`export_overleaf_zip` |

可用 `detect_capabilities` 检查本机的 LaTeX 工具。只配置本地工作区也可以使用文件工具和静态检查。手动 ZIP 导入会解包到工作区，三方冲突检查适用于 `sync_*`。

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
| 同一文件出现两端改动 | 返回三方哈希和行级差异。push、pull 和双向同步均停止，重新下载确认两边改动仍在。 |
| 推送进行中发生远端编辑 | 独立会话在规划后修改云端文件，上传前复查发现哈希变化并停止。 |
| 删除、排除规则与部分失败 | 本地删除被挂起。重新下载的远端 ZIP 确认排除了测试凭据、忽略的文档和编译产物。在客户端注入第二个文件的上传失败后，重试仅上传待完成的文件。 |

最终 `sync_verify` 确认 9 个受管文件一致。真机验收针对 Overleaf Cloud。同步使用 Overleaf 网页编辑器的内部接口，服务端接口变更可能影响兼容性。

## 开发

```bash
uv sync --locked --extra dev
uv run pytest
uv run ruff check .
```

安装 `latexindent`、`chktex` 和 `latexmk` 可运行相应的集成测试。自动化测试使用本地样例和模拟的 Overleaf 响应，云端验收单独进行。

## 上游与许可

本项目 fork 自 [ghostiee-11/overleaf-mcp](https://github.com/ghostiee-11/overleaf-mcp)。上游功能演示见 [docs/demo.md](docs/demo.md)，项目采用 [MIT 许可证](LICENSE)。本项目独立于 Overleaf Ltd.。
