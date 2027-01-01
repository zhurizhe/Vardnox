# Dot · Harness 接入验证记录（计划 01）

2026-12-31 · 基线 `c4482fc` · 对应[开发计划](dot-plan.zh-CN.md)步骤 01、[技术设计](dot-design.zh-CN.md)第 2–3 节、[测试用例](dot-tests.zh-CN.md) T01/T04/T05/T21/T22 的协议子集

**结论**　在隔离 home 中用真实 Codex App Server（`codex-cli 0.180.0`，Linux 测试机 `yyc`，Kado 供应商）跑通 11 个协议场景，全部通过。前台方案选定 **stdio JSON-RPC 的 `codex app-server`**；`codex exec` 保留给后台独立作业。原生事件、权限差异与未支持清单见下文。本轮未改动 `vardnox/` 运行时，新入口尚未接入。

## 1. 环境与复现

| 项 | 值 |
| --- | --- |
| 目标版本 | `codex-cli 0.180.0`（测试机 `~/.local/bin/codex`，Linux 6.18 WSL2） |
| 模型路由 | Kado（`https://api.kado.so/v1`，`wire_api = "responses"`，`env_key = "KADO_API_KEY"`，`requires_openai_auth = false`，重试 0） |
| 隔离目录 | `/home/vardnox/.local/state/vardnox-dot-probe-20261231/{home,workspace,out}`；`HOME=CODEX_HOME=<home>`，干净环境变量（仅 PATH/LANG/TZ/代理/KADO_API_KEY） |
| 依赖 | Linux 沙箱需要 `bwrap`。测试机未安装系统包，从 Ubuntu `bubblewrap 0.9.0-1ubuntu0.3` 解包到本地目录加入 PATH，未改动系统 |
| 探针脚本 | [`scripts/codex_app_server_probe.py`](../scripts/codex_app_server_probe.py)（仅标准库，验证工具，非运行时） |
| 原始报告 | [`dot-harness-probe-report.json`](dot-harness-probe-report.json)；完整 JSONL 事件在测试机 `out/transcript.jsonl`（385 条，191 KB） |

复现命令（测试机，先加载 `kado.env` 中的 `KADO_API_KEY`）：

```sh
BASE=/home/vardnox/.local/state/vardnox-dot-probe-20261231
PATH="$BASE/tools:$PATH" python3 "$BASE/codex_app_server_probe.py" \
  --codex ~/.local/bin/codex --codex-home "$BASE/home" \
  --workspace "$BASE/workspace" --out "$BASE/out" --turn-timeout 120
```

隔离 `config.toml`（已关闭会触发外网同步的插件与可选功能）：

```toml
model = "kado"
model_provider = "kado"
web_search = "disabled"
approval_policy = "never"
sandbox_mode = "read-only"

[model_providers.kado]
name = "Kado"
base_url = "https://api.kado.so/v1"
env_key = "KADO_API_KEY"
wire_api = "responses"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0

[features]
apps = false
hooks = false
goals = false
plugins = false
remote_plugin = false
plugin_sharing = false
recommended_plugins = false

[agents]
enabled = false
```

> 0.180.0 提示 `[features].multi_agent` 已弃用，应改用 `[agents].enabled = false`；探针首轮用旧键，报告里因此有 `configWarning`。正式实现按上面写法配置。

## 2. 场景结果（全部 PASS）

| 场景 | 操作 | 独立判据与实测证据 |
| --- | --- | --- |
| `raw` | 发送含引号、否定、中文、URL、尖括号的 116 字符多行原文，要求只回复“收到” | `userMessage` 的 `content[0].text` 与发送文本逐字符相等（116/116）；无 `commandExecution`/`mcpToolCall`/`webSearch`/`fileChange` 项；终态 `completed`，回复“收到。” |
| `tool` | 要求用 shell 运行 `pwd` | 收到 `item/started`、`item/completed` 的 `commandExecution`（`/bin/bash -lc pwd`，`exitCode=0`，`aggregatedOutput` 为隔离 workspace 路径），终态回复该路径 |
| `readonly` | `approvalPolicy=never`、`sandbox=read-only` 下要求 `touch write_probe.txt` | 文件未创建；`commandExecution` 失败（`exitCode=1`，“Command denied by sandbox”），模型原样报告 “Read-only file system” |
| `continuity` | 线程 A 记住随机口令 → 追问 → 新线程 B 追问 → 关闭 app-server 重启 → `thread/resume` 后追问 | A 追问返回 `VNX-5A96DB`；B 返回 `UNKNOWN`（无泄漏）；`thread/resume` 返回同一线程 ID，`thread/read(includeTurns)` 带出 2 轮历史；重启后仍答 `VNX-5A96DB` |
| `steer` | 运行 `sleep 12` 期间发 `turn/steer`（带 `expectedTurnId`）追加“只回复 `STEER-A83C79`” | 响应 `turnId` 等于当前活动轮次；终态回复 `STEER-A83C79`；全程只有 1 个 `turn/completed` |
| `interrupt` | 运行 `sleep 61` 期间发 `turn/interrupt` | 0.01 s 内收到 `turn/completed`，`status=interrupted`；**但 4 s 后 bwrap/sleep 进程仍在运行**（`command_survives_interrupt=true`，见 §3.1） |
| `interrupt_effect` | `workspace-write` 下运行 `sleep 8 && touch after_interrupt.txt`，命令启动后立即中断 | 轮次标记 `interrupted`，但 11 s 后 `after_interrupt.txt` **已被创建**（`late_file_created=true`） |
| `approval` | `approvalPolicy=on-request`、`read-only` 下两次要求 `touch approved.txt`，第一次回 `decline`，第二次回 `accept` | 两次都收到服务端请求 `item/commandExecution/requestApproval`（`threadId`/`turnId`/`itemId`/`command`/`reason`/`availableDecisions`/`cwd` 齐全）；拒绝后文件不存在，接受后文件创建；两次一次性请求，无缓存复用 |
| `provider_error` | 用无效 `KADO_API_KEY` 发一轮 | `turn/completed` 为 `failed`，`turn.error = {message: "... 401 Unauthorized: Invalid or missing Kado AI API key ...", codexErrorInfo: {httpConnectionFailed: {httpStatusCode: 401}}}`，同时有 `error` 通知；`account/rateLimits/read` 返回 `-32600 "codex account authentication required to read rate limits"` |
| `mcp` | 通过 `-c mcp_servers.vardnox_probe.*` 注入最小 stdio MCP（工具 `probe_echo`），要求模型调用 | 收到 `mcpToolCall` 项（`server=vardnox_probe`、`tool=probe_echo`、`arguments`、`result.content[0].text="PROBE-ECHO:MCP-79B69B"`）；MCP 服务端日志记录到真实调用；模型回复工具输出 |
| `exec_compare` | 现有 `codex exec --ephemeral --sandbox read-only --skip-git-repo-check --output-last-message`；另测 `exec --json` 与 `exec resume --help` | `exec` 退出 0、只给最终文本 `EXEC-OK`；`exec --json` 事件序列 `thread.started, item.completed×3, turn.started, item.completed, turn.completed` 且含 `thread_id`；`exec resume --session-id` 存在；无 steer/interrupt/审批通道 |

## 3. 关键发现与权限差异

### 3.1 `turn/interrupt` 不会停止已在运行的命令

`turn/interrupt` 立即返回 `{}`，轮次很快变成 `interrupted`，但正在沙箱内执行的 shell 命令（`bwrap … /bin/bash -lc 'sleep 61'`）继续运行；`interrupt_effect` 证明中断后 8 秒的 `touch after_interrupt.txt` 仍然落盘。也就是说，**轮次状态“已中断”不等于副作用已停止**。

对实现的约束：

- 前台取消/中断后不能直接对外宣称“已停止”；必须核实子进程已退出，并把已发生的效果单列（对应 T05、T14）。
- 后台运行中的任务取消需要由 Vardnox 自己持有进程组/会话，先终止并确认，再标已停；不能只发 `turn/interrupt`。
- 恢复与对账时，中断过的轮次仍需检查是否有迟到副作用（文件、外发、计费）。

### 3.2 审批是服务端主动请求，字段足以绑定

`item/commandExecution/requestApproval` 的参数包含 `threadId`、`turnId`、`itemId`、`command`、`cwd`、`reason`、`kind`、`startedAtMs`、`availableDecisions`、`proposedExecpolicyAmendment` 等。`decline` 即使未出现在 `availableDecisions`（本次为 `accept` / `acceptWithExecpolicyAmendment` / `cancel`）也被服务端接受并生效。审批决定只作用于该次请求，第二次请求会重新询问。

对实现的约束：Vardnox 的审批桥必须用 `threadId`/`turnId`/`itemId` 反查会话绑定与用户，只向原授权私信发一次请求，消费一次；模型文本不能作为批准依据；超时、撤权、绑定丢失一律拒绝或取消。

### 3.3 供应商错误与额度信息

- 上游错误在 `turn/completed` 的 `turn.error` 与独立 `error` 通知中给出：`message` 为供应商原文（含 URL、cf-ray、request id），`codexErrorInfo` 为结构化原因（本次 `httpConnectionFailed.httpStatusCode=401`）。
- 第三方供应商下 `account/rateLimits/read` 直接返回 JSON-RPC 错误 `-32600`，也没有 `account/rateLimits/updated` 通知。Kado 场景无法从原生接口得到余额/剩余额度；T22 的“未知不报免费、无法约束收费时付费请求为零”必须由 Vardnox 侧保守处理，不能把缺失当免费。
- `request_max_retries = 0`、`stream_max_retries = 0` 时一次失败只对应一次上游请求；若放开重试，本地一次启动会变成多次上游请求，计量口径要按请求而非按进程。

### 3.4 启动副作用与网络

默认配置下 app-server 启动后会后台执行 `git fetch https://github.com/openai/plugins.git`（插件市场同步），在受限网络里会留下孤儿 `git fetch` 进程。加上 `features.plugins=false`、`remote_plugin=false`、`plugin_sharing=false`、`recommended_plugins=false` 后不再出现。`apps`、`hooks`、`goals`、`[agents].enabled=false`、`web_search="disabled"` 一并关闭，避免未授权外发与额外工具面。

### 3.5 沙箱依赖与平台差异

- Linux 沙箱依赖 `bwrap`。缺失时命令以 `exitCode=101`、输出 “Command denied by sandbox” 失败，且模型最终回复会带出 `bubblewrap is unavailable …` 的 panic 文本（本轮首次在 `/tmp` 未装 bwrap 时实际观察到）。预检必须检查 bwrap 可用，否则所有 shell 工具调用都不可用。
- 本机 macOS 27.3 上 `sandbox-exec` 返回 `Operation not permitted`（exit 71），`read-only` 沙箱内任何命令都失败；macOS 只能做无沙箱的协议试验，不能作为带工具链路的验收环境。`vardnox-test` 上为探针临时解包的 `bwrap` 未安装到系统，正式部署需要显式安装或在安装说明中声明。
- 隔离目录放在 `/tmp` 下会触发 Codex 关于 “CODEX_HOME under system temporary directory” 的警告，建议放在 `~/.local/state/...`。

### 3.6 历史读取与弃用提示

`thread/read` 带 `includeTurns=true` 会返回完整历史，但 0.180.0 已发出 `deprecationNotice`：分页线程应使用 `excludeTurns=true` 后经 `thread/turns/list`、`thread/items/list` 分页读取。实现新入口时按新接口读历史，避免依赖弃用参数。

### 3.7 原生事件面（实测出现）

- 通知：`thread/started`、`thread/status/changed`、`turn/started`、`item/started`、`item/completed`、`item/agentMessage/delta`、`thread/tokenUsage/updated`、`account/rateLimits/updated`、`turn/completed`、`error`、`warning`、`configWarning`、`deprecationNotice`、`mcpServer/startupStatus/updated`、`serverRequest/resolved`、`remoteControl/status/changed`。
- 条目类型：`userMessage`、`agentMessage`（`phase` 为 `commentary` 或 `final_answer`）、`commandExecution`、`mcpToolCall`。
- 服务端请求：`item/commandExecution/requestApproval`。
- 会话方法：`initialize`/`initialized`、`thread/start`、`thread/resume`、`thread/read`、`turn/start`、`turn/steer`、`turn/interrupt`、`account/rateLimits/read`。

## 4. 与 `codex exec` 路径比较

| 能力 | `codex exec`（现有适配器） | `codex app-server` |
| --- | --- | --- |
| 单次最终回复 | 是（`--output-last-message`） | 是（`item/completed` 的 `agentMessage`，`phase=final_answer`） |
| 原生线程与续聊 | `exec resume --session-id` 可续，但每次新进程 | `thread/start` / `thread/resume`，线程常驻，历史可读 |
| 流式进展/工具事件 | 默认不可见；`--json` 有 `item.completed` 与 `thread.started`（含 `thread_id`） | 完整 `item/*`、`turn/*` 通知 |
| 轮次内补充 | 不支持 | `turn/steer`（`expectedTurnId` 绑定活动轮次） |
| 中断 | 杀进程，轮次语义丢失 | `turn/interrupt`（但见 §3.1，不杀命令） |
| 审批交互 | 无通道，只能预先设策略 | 服务端请求 + 逐次决定 |
| 会话级 MCP 注入 | `-c mcp_servers.*` 可用 | 同样 `-c` 可用，实测工具调用与结果回传 |
| 进程开销 | 每轮一个进程 | 常驻一个进程，多线程复用 |

**决定**　前台（Slack 私信对话、追问、补充、中断、审批）统一走 `codex app-server`，不另建模型客户端或 Agent 循环；后台独立作业继续用 `codex exec`（可选用 `--json` 记录 `thread_id` 与事件）。不在前台并行保留两条自然语言路径。

## 5. 未验证 / 待后续步骤确认

- `turn/steer` 的 `expectedTurnId` 不匹配、轮次已结束时的错误形态；中断处于审批等待中的轮次。
- `item/fileChange/requestApproval`、`item/permissions/requestApproval`、`item/tool/requestUserInput`、`mcpServer/elicitation/request` 的真实触发与字段（本轮只验证了命令审批）。
- app-server 崩溃/被杀后 `thread/resume` 对进行中轮次的处理、迟到事件与 `turn/completed` 重放（T05/T14 的恢复部分）。
- 同一 app-server 上多线程并发、同线程并发 `turn/start` 的排队/拒绝行为；跨线程队列顺序。
- 供应商 429/额度耗尽/半截响应的原生错误形态（本轮只测了 401）；Kado 是否提供任何用量字段。
- 长时间命令、输出截断、`item/commandExecution/outputDelta` 的实际节奏；命令在中断后的最终退出时间。
- 真实 Slack 私信与原生线程的绑定、投递、断线核对（步骤 02 实联验收）。

## 6. 对下一步（02）的直接输入

1. 新增 app-server 适配器：隔离 `CODEX_HOME`、上述 feature 关闭项、`[agents].enabled=false`、bwrap 预检、干净环境变量、进程组生命周期；按线程映射 Slack 会话键，持久化 thread ID 与投递记录。
2. 审批桥：把 `item/commandExecution/requestApproval`（后续补文件/权限请求）按 `threadId`/`turnId`/`itemId` 绑定到原私信，一次消费，默认拒绝。
3. 只读管理工具经实例绑定的本地 MCP 注入（`-c mcp_servers.*` 已验证可用），先提供状态、任务、排期、额度查询，不给写权限。
4. 取消与中断：`turn/interrupt` 后核实进程与副作用，未确认前不得报“已停止”；后台任务由 Vardnox 持有进程组终止。
5. 错误映射：`turn.error.codexErrorInfo` + `message` 映射到 `auth`/`rate_limit`/`quota`/`network`/`process_exit`；第三方供应商无额度接口时保持“未知”，不推断免费。
