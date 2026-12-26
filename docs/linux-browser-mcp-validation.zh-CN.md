# Linux 测试机 Harness 浏览器连接验收（Playwright MCP）

> 历史验收记录。结论仅适用于本文所列基线及运行条件。
> 当前实现基线 `f47220c` 的 Linux 更新与常驻真实浏览器验收为 NOT_TESTED，见 [交接索引](handoff.zh-CN.md)。
> 后续：Vardnox 已新增 `[browser]` 配置并管理浏览器 MCP 注入，见 [Vardnox 浏览器能力验收](linux-browser-vardnox-validation.zh-CN.md)。本文保留为原生 MCP 接入阶段的历史记录。

日期：2026-12-26（北京时间）
项目基线：`3f982386381eab569db51cd6fade036b1eff39b0`（本轮未修改仓库代码）
最终状态：**PASS**——真实模型任务经 Vardnox worker 调用 Playwright MCP 浏览器工具完成，结果与实时页面一致。

## 1. 目标与边界

将 Playwright MCP 接入测试机上已经跑通的 Codex CLI Harness（`codex-cli 0.180.0`，Kado 提供方，模型 `kado`，`wire_api = "responses"`），由模型自行决定如何操作浏览器。验收任务为：

> 打开 GitHub Trending，读取排名前五的项目，访问各项目主页，整理项目名称、地址和主要功能。

验收标准是模型真正调用浏览器完成任务，而不是依靠自身知识生成答案。本轮不开发 Vardnox 专属浏览器工具，也不修改 Vardnox 代码；只调整服务器上的 Harness 原生 MCP 配置与 Vardnox 运行配置。

## 2. 环境与安装

服务器为 Ubuntu 24.04.5 LTS / WSL2 x86_64，此前已验证 Chromium + Playwright Python 可用（见 2026-12-26 工作记录），但无 Node.js/npm。

| 组件 | 版本 | 位置与来源 |
| --- | --- | --- |
| Node.js | v22.24.0 | `~/.local/share/node`，官方 Linux x64 包经 npmmirror 下载并校验 SHA-256；`~/.local/bin/{node,npm,npx}` 为符号链接 |
| npm | 10.9.9 | 随 Node.js |
| `@playwright/mcp` | 0.0.88 | `~/.local/share/playwright-mcp`，经 npmmirror 安装（`--save-exact`） |
| Playwright（MCP 依赖） | 1.67.0-alpha-2026-12-17 | 随 `@playwright/mcp` 安装 |
| Chromium | 161.0.8219.4（`chromium-1260`） | 复用 `~/.cache/ms-playwright` 已有浏览器，通过 `--executable-path` 指定 |
| 系统库 | 预解包 sysroot | 复用 `~/playwright-verify/sysroot`，通过 MCP 进程环境 `LD_LIBRARY_PATH` 提供 |

## 3. 配置变更

### 3.1 Codex 原生 MCP 配置

备份原文件为证据目录下的 `config.before.toml`，在 `~/.codex/config.toml` 追加：

```toml
[mcp_servers.playwright]
command = "/home/vardnox/.local/share/node/bin/node"
args = [
  "/home/vardnox/.local/share/playwright-mcp/node_modules/@playwright/mcp/cli.js",
  "--headless",
  "--isolated",
  "--executable-path",
  "/home/vardnox/.cache/ms-playwright/chromium-1260/chrome-linux64/chrome",
  "--timeout-navigation",
  "120000",
  "--output-dir",
  "/home/vardnox/.local/state/vardnox-browser-mcp-20261226/output",
  "--save-session",
]
startup_timeout_sec = 30
tool_timeout_sec = 180
default_tools_approval_mode = "approve"

[mcp_servers.playwright.env]
LD_LIBRARY_PATH = "/home/vardnox/playwright-verify/sysroot/usr/lib/x86_64-linux-gnu"
```

说明：

- `--headless --isolated`：无显示器环境运行，浏览器配置仅保存在内存，不落盘。
- `--save-session`：每次运行在输出目录生成 `session-<时间戳>/session.md`，记录每次浏览器工具调用的参数与结果，用于核验模型确实操作了浏览器。
- `default_tools_approval_mode = "approve"`：非交互 `codex exec` 下自动批准该 MCP 服务器的工具调用。
- `codex mcp list` / `codex mcp get playwright` 能正确识别该配置。

### 3.2 Vardnox 配置

`~/.vardnox/config.toml` 的 `timeout_seconds` 由 `120` 调整为 `600`（备份为 `vardnox.config.before.toml`）。原因是验收任务实际耗时 344.81 秒，原 120 秒会在浏览器任务中途超时。`vardnox check` 通过。

## 4. 验证过程与证据

### 4.1 确定性 MCP 探测（不经过模型）

`mcp_probe.py` 通过 stdio 直接与 MCP 服务器完成 `initialize`、`tools/list`、`tools/call`：

- 返回 25 个工具：`browser_navigate`、`browser_snapshot`、`browser_click`、`browser_find`、`browser_evaluate`、`browser_take_screenshot` 等。
- `browser_navigate` 打开 `https://example.com` 成功，耗时 1.14 秒，返回标题 `Example Domain` 与页面快照，输出目录生成 `page-*.yml`。

### 4.2 诊断性 `codex exec --json`

在证据目录 `diag1/` 直接以 Vardnox 相同的沙箱参数运行一次小任务（打开 example.com 并报告标题）：

- 耗时 23 秒，退出码 0。
- 事件流出现 `mcp_tool_call server=playwright tool=browser_navigate args={'url': 'https://example.com'}`，状态 `completed`，无错误。
- 最终回复 `The page title is **Example Domain**.`

说明 Kado 模型经 Codex responses 接口可以发起 MCP 工具调用。stderr 有一条模型元数据回退警告（`Model metadata for kado not found`）与一条通用审批提示，均未阻止工具执行。

### 4.3 验收任务（经 Vardnox worker）

通过正式 Vardnox 数据目录提交用户给定的原始任务文本，执行一次 `vardnox work --execute --once`：

- 任务 ID 2，`status = succeeded`，`error`/`error_code` 为空，开始 18:17:36，结束 18:23:21，耗时 344.81 秒，worker 退出码 0。
- SQLite `PRAGMA integrity_check` 返回 `ok`，任务记录与 CLI 输出一致。

结果（Vardnox 落库原文摘要）：

| 排名 | 项目 | 地址 | 主要功能 |
| --- | --- | --- | --- |
| 1 | dsh-Go | https://github.com/ccch1mneyyy/dsh-Go | DeepSeek Harness 社区客户端，可在 Android、iOS、鸿蒙、Windows、macOS、Linux 运行编码 Agent，支持本地/远程控制电脑、插件、MCP 与手机自动化 |
| 2 | demolab | https://github.com/google-gemini/demolab | Google Gemini 团队维护，收录用于构建 Gemini 模型演示的 Skills、提示词与脚本 |
| 3 | open-code-review | https://github.com/alibaba/open-code-review | 阿里巴巴开源的代码审查工具，确定性流水线 + LLM Agent 混合架构，行级评论，内置 NPE、线程安全、XSS、SQL 注入等规则，兼容 OpenAI 与 Anthropic |
| 4 | mlflow | https://github.com/mlflow/mlflow | 开源 AI 工程平台，用于调试、评估、监控与优化 Agent、LLM 和 ML 应用，支持成本控制与数据访问管理 |
| 5 | ui-ux-pro-max-skill | https://github.com/nextlevelbuilder/ui-ux-pro-max-skill | 面向 AI 编程 Agent 的 UI/UX 设计技能，提供跨平台设计系统、配色、字体搭配、页面模式与行业规则 |

### 4.4 真实调用浏览器的证据

- 验收运行对应新的 MCP 会话目录 `output/session-1798280261391/session.md`（571 KB），共记录 **11 次工具调用**：
  - 6 次 `browser_navigate`：依次打开 `https://github.com/trending` 及上述 5 个项目主页；
  - 5 次 `browser_find`：在 Trending 与项目主页快照中检索 `stars today`、`Skills`、`Highlights`、`features`、`palette` 等关键词。
- 每次导航结果均包含对应页面 URL、页面标题与页面快照；任务提示中未指定任何工具名，由模型自行选择 `browser_navigate` 与 `browser_find`。
- 结果中的功能细节可在会话快照中找到页面原文对应，例如 `HarmonyOS`、`thread-safety`、`SQL injection`、`OpenAI & Anthropic compatible`、`design intelligence`、`palette`，说明内容来自浏览器读取的页面而非模型记忆。
- 独立抓取的实时 GitHub Trending（任务开始前约 18:17 用 curl 保存 `ground_truth/trending.html`）前五名与结果完全一致：`ccch1mneyyy/dsh-Go`、`google-gemini/demolab`、`alibaba/open-code-review`、`mlflow/mlflow`、`nextlevelbuilder/ui-ux-pro-max-skill`。
- 任务结束后未发现残留的 Chromium、Playwright 或 `codex exec` 进程。

## 5. 证据位置

服务器 `/home/vardnox/.local/state/vardnox-browser-mcp-20261226/`：

- `summary.json`：版本、配置变更、任务记录、工具调用与对照数据的汇总。
- `output/session-1798280261391/session.md`：验收任务的 Playwright MCP 完整会话日志。
- `output/session-1798280203213/session.md`：诊断运行会话日志。
- `ground_truth/trending.html`、`trending.json`：独立抓取的 Trending 对照数据。
- `diag1/events.jsonl`、`diag1/stderr.log`：诊断 `codex exec --json` 事件流。
- `mcp_probe.py`、`inspect_sessions.py`、`verify_result.py`、`make_summary.py`：探测与核验脚本。
- `config.before.toml`、`vardnox.config.before.toml`：修改前配置备份。

## 6. 局限与待确认

- 本轮为一次性 worker 验收，未在 systemd 常驻服务下复测浏览器任务；常驻模式下仍需保证 worker 环境有 `KADO_API_KEY`。
- 仅验证 Kado 模型与 Playwright MCP 的组合；未测试其他模型、需登录的网站、文件上传/下载或长时间连续浏览。
- GitHub Trending 页面在无登录状态下有若干控制台错误，不影响快照读取。
- `--output-dir` 指向本次验证目录，`--save-session` 会持续累积会话日志；如长期使用可改为稳定目录并定期清理。
- 每次浏览器任务会消耗 Kado 额度，且耗时明显高于纯文本任务（本次约 5 分 45 秒）。
- Codex 对 `kado` 模型打印元数据回退警告，属提示信息，本轮未观察到功能影响。
