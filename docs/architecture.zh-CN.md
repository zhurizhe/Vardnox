# Vardnox 架构与交接

> 下一阶段以 [Dot 技术设计与代码取舍](dot-design.zh-CN.md) 为准。下文描述旧路径，不能据此判断新方案已实现。

本文描述已有架构。入口投递、任务定义、协议与额度、发布对账的变更见 [P0–P3 技术设计](delegation-design.zh-CN.md)，离线实现与验证边界见[验证记录](delegation-validation.zh-CN.md)。

沿用仓库名称 Vardnox。原讨论中的 Dot 指一个用户自托管的个人 AI 实例。
每个实例只运行一种 Harness。`editions.load_harness` 根据实例配置加载指定适配器。
没有 `[models]` 时保持旧行为：用户通过 Harness 原生配置选择模型、凭据、工具和 MCP。
配置 `[models]` 后，Vardnox 按优先级为每次调用选择候选，Codex 适配器只在本次调用追加
对应模型与供应商覆盖项（不修改全局配置、不开放额外工具、密钥仍只来自环境变量）。
当前只支持 Codex CLI。明确排除 Claude Code。

## 安装与首次设置

- 统一安装入口为 `scripts/install.sh`。脚本先检查 Python 3.11+ 与 SQLite 3.35+，
  在 `${XDG_DATA_HOME:-~/.local/share}/vardnox/venv` 创建隔离虚拟环境，
  用 pip 安装当前检出，并把 `vardnox` 命令链接到 `~/.local/bin/vardnox`
  （可用 `VARDNOX_BIN_DIR` 修改）。脚本不修改 shell 配置、不安装或升级 Codex，
  也不触碰 `~/.vardnox` 中的用户数据。重复执行会重新安装同一路径的 venv 并刷新链接，
  保留既有数据。`PYTHON=/path/to/python3` 可指定解释器。
- 构建后端为仓库内 `_build_backend.py`，`pyproject.toml` 声明 `requires = []`。
  基础运行时与构建都不依赖第三方包，因此在无网络、无 setuptools 的干净 venv 中，
  `pip install .` 与 `install.sh` 均可安装（`pipx install .` 亦可；pipx 首次
  初始化自身环境时可能需要网络）。可选的 `.[slack]` 另装 Slack 官方 SDK。
- 首次设置由 `vardnox init` 完成：首次创建 `config.toml` 时检测 PATH 上的
  `codex`，找到则把绝对路径写入 `[harness].executable`，未找到则保留
  `"codex"`（安装后可按 PATH 解析）并输出离线指引。
  `vardnox init --harness-executable PATH` 可在首次设置时另选可信的本机可执行文件，
  参数接受绝对路径或 PATH 上的命令名，记录为绝对路径。已有 `config.toml` 时
  `init` 不覆盖配置，并拒绝该选项；稍后配置请直接编辑 `config.toml` 的
  `[harness]` 表后运行 `check`。
- `init` 输出列出新建文件、Harness 是否找到以及执行开关状态；真实执行始终默认关闭。
- 已验证范围：macOS arm64 上 Python 3.11、3.13、3.15 的离线干净 venv 安装与
  安装后入口运行（含 worker 执行本地替身并落库）。Linux 当前版本验证见 [运行时记录](linux-runtime-validation.zh-CN.md)。

## 指定并检查 Harness

新实例的 `config.toml` 默认如下；首次设置检测到本机 Codex 时 `executable`
记录其绝对路径，否则保留 `"codex"`。已有配置不会被 `init` 覆盖。旧配置没有
`[harness]` 时沿用 PATH 上的 Codex。也可以把下面的表追加到旧配置末尾。

```toml
execution_enabled = false
timeout_seconds = 120

[harness]
name = "codex"
executable = "codex"

[policy]
failure_threshold = 3
daily_call_limit = 10
```

- `name` 指定适配器。`executable` 可省略，默认在 PATH 查找 codex。也可指定可信程序的绝对路径，例如 `"/opt/homebrew/bin/codex"`，不附加参数。
- `python3 -m vardnox check` 执行指定程序的 `--version` 和 `exec --help`，每项最多 5 秒。只检查本机程序与必要选项，不提交任务，不验证登录、模型权限或额度。
- 预检在独立进程组运行，超时或收到用户中断时终止该组并等待直接子进程退出。该清理覆盖同组派生进程，不覆盖主动脱离该组的后台进程或工作进程遭 SIGKILL 的情况。
- 工作进程先检查本地策略。实例暂停或日预算耗尽时等待，获准后才执行 Harness 预检。预检失败则退出，待执行任务保留在队列里。运行中固定使用已检查的绝对路径，空闲时不重复启动 CLI。每轮预检、取得数据库写锁和计算到期任务后，在领取前重新读取执行开关、超时和绑定。关闭执行、配置无效或绑定变化时回滚本轮入队和规则推进并退出。已领取的任务如需中断，应停止 worker。
- 未安装 Harness 仍可初始化、预览、入队、查询和取消。执行真实任务仍须同时开启顶层 `execution_enabled` 并传入 `work --execute`。

## 一次任务如何执行

| 模块 | 已实现的边界 |
| --- | --- |
| Gateway | `core/gateway.py` 提供本地 CLI，支持初始化（含首次 Harness 检测）、预览、入队、查询、取消、周期规则管理和 systemd 服务管理，以及启动工作进程 |
| Slack | `slack.py` 提供可选的[单用户私信与指定频道 @ 入口](slack.zh-CN.md)。独立进程通过 Socket Mode 收件，同一事务写任务与事件路由，按原绑定回传结果。它不调用 Harness。私信首词 `浏览` 在显式受限模式下绑定单个网页任务（见“受限浏览器模式”） |
| Scheduler | `core/scheduler.py` 以文件锁限制每个数据目录只有一个工作进程。策略放行后才生成到期任务，按到期时间、ID 顺序领取可运行任务；空闲时每两秒检查一次 |
| Policy | `core/policy.py` 管理实例及周期规则连续失败计数、人工恢复、UTC 日调用预算和本地事件。与任务共用同一 SQLite 数据库 |
| Schedule | `core/schedule.py` 解析 5 段 cron（本地时区、分钟粒度）和 `--every` 间隔，计算下一次到期时间并合并错过的触发 |
| Service | `core/service.py` 生成并管理 systemd 用户单元，`install` 校验执行开关、写入单元、执行 `daemon-reload` 和 `enable --now`，失败时回滚 |
| Governance | `core/governance.py` 每次领取前检查执行开关及超时，执行前加载当前宪法、身份、用户资料和目标 |
| Browser | `core/browser.py` 解析并校验 `[browser]`，预检 Playwright MCP 运行时，生成注入 Codex 的 `vardnox_browser` MCP 配置，并用本地槽位锁限制并发浏览器会话。`core/browser_reader.py` 实现受限单页读取器与只暴露 `read_page()` 的 stdio MCP 适配层 |
| Memory | `core/memory.py` 读取用户维护的 MEMORY.md。回复只进入任务记录，不自动写成长期记忆 |
| Supervisor | `core/supervisor.py` 在上下文就绪后、进入 `Harness.run` 前提交调用记录；多候选时每候选每任务最多一次、逐次占额并记录；仅额度耗尽/429 切换；全部不可用时暂停等待收费审批或明确失败。占额后崩溃也不退款 |
| State | `core/state.py` 用 SQLite 持久化任务、到期时间、开始与结束时间、状态、回复、错误、周期规则、多尝试账本、冷却、审批、对话分支与浏览进度（结构版本 3） |
| Models | `core/models.py` 校验 `[models]` / `[providers]`、候选权限与数据类别、凭据引用、配置指纹、冷却池与顺序选择；`vardnox models check/reset` |
| Conversation | `core/conversation.py` 从本地已成功投递的 Slack 轮次组装受限上下文；支持主线、线程分支、`新对话`、投递缺口与截断标注、网页公开上下文过滤 |
| Web Reader | `core/web_reader.py` 实现 `public_web` 模式的受控工具（`search_web`、`open_page`、`web_action`）、公开地址逐跳校验、限额、只读动作白名单、进度缓存与进程组回收 |

适配器 `editions/codex.py` 将提示词写入标准输入，使用临时会话和只读沙箱，
从临时文件读取最终回复。超时或操作员中断时终止子进程组。没有自动重试。
退出码非零、超时或空回复会让任务失败并停止工作进程，避免连续消耗额度。
启用 `[browser]` 时，适配器在每次 Codex 调用中追加 `-c mcp_servers.vardnox_browser...`
覆盖项，并先占用一个浏览器会话槽位；不修改 `~/.codex/config.toml`。

### 浏览器能力（[browser]）

Vardnox 通过 Playwright MCP 为任务提供浏览器能力，配置位于 `config.toml` 的 `[browser]` 表：

```toml
[browser]
enabled = false
headless = true
max_concurrent_sessions = 1
navigation_timeout_seconds = 30
idle_timeout_seconds = 300
command = "/path/to/node"
args = ["/path/to/@playwright/mcp/cli.js", "--executable-path", "/path/to/chromium"]

[browser.env]
LD_LIBRARY_PATH = "/path/to/sysroot/lib"
```

- `enabled` 默认 `false`。关闭时不注入任何浏览器 MCP 配置；旧配置缺少 `[browser]` 表同样视为关闭。
- `headless`、`navigation_timeout_seconds`（1–3600）、`idle_timeout_seconds`（0–86400，0 表示关闭空闲回收）
  分别映射到 `--headless`（`false` 时省略）、`--timeout-navigation` 与 `--idle-timeout`（毫秒）。
  始终追加 `--isolated`，浏览器配置仅保存在内存，不跨任务保留登录态。
- `command` 在启用时必填，接受 PATH 上的命令或绝对路径；`args` 是 Playwright MCP 启动参数前缀，
  不得包含上述受管参数。`args` 中已有的绝对路径文件会纳入运行时变更检查。
- `[browser.env]` 只传给浏览器 MCP 进程。预检直接设置子进程环境。执行时，worker 将已验证的值写入任务私有临时目录下的
  权限为 `0600` 的 `browser-env.json`，启动器读取后用 `execve` 启动 MCP。命令行只传文件路径和启动参数。
  目录位于 `<home>/runtime/codex-runs/`，权限 `0700`；`reply.txt` 也预建为 `0600`。任务正常结束、失败、
  超时或可处理的中断会删除这些受管文件（`reply.txt`、`browser-env.json`，受限模式的 `reader.sock`）。worker 遭 `SIGKILL` 后，持锁等待进程保留文件直到旧前台 Harness
  结束，供 MCP 延迟启动和重连使用，再回收文件；若整个调用进程组被终止，则由下次取得实例锁的 worker 回收。
  回收核对目录和锁文件的归属标记，只删除固定受管文件，最后删除标记；不跟随符号链接，不扫描全局临时目录，
  不删除未知文件。旧版本遗留的全局临时目录无法可靠归属，不在自动回收范围内。
- `max_concurrent_sessions`（1–16）通过 `<home>/runtime/browser/sessions/slot-N.lock` 的 `flock`
  非阻塞槽位限制同时运行的浏览器会话；槽位已满时任务以 `browser_busy` 失败。当前 worker 串行执行，
  实际并发不超过 1。
- 预检（`vardnox check`、worker 启动及每轮领取前）执行 `command args --version` 与 `--help`，
  要求返回版本且包含 `--headless`、`--isolated`、`--timeout-navigation`、`--idle-timeout`；
  启用浏览器时还要求 Codex `exec --help` 包含 `--config`。预检失败发生在领取前，队列保持不变。
- 注入的 MCP 服务器名为 `vardnox_browser`，附带 `startup_timeout_sec = 30`、
  `tool_timeout_sec = max(120, navigation_timeout_seconds * 2)` 和
  `default_tools_approval_mode = "approve"`，使非交互 `codex exec` 可自动批准该服务器工具。
- 运行中修改 `[browser]`、浏览器运行时文件变化或 Codex 可执行文件变化都会在下次领取前使 worker 退出，
  需重启 worker；未领取任务保留在队列中。
- 完整模式边界：模型通过 Codex 的 MCP 工具自主操作浏览器；Playwright MCP 运行在 Codex 沙箱之外，
  具有 worker 用户与网络权限，可访问网页并生成页面快照/文件。Codex 原生配置中的其他 MCP 服务器
  （如 `[mcp_servers.playwright]`）仍属 Harness 原生工具，不受 `[browser].enabled` 控制；
  若要让 Vardnox 成为唯一浏览器入口，应移除原生重复配置。`headless = false` 需要可用显示环境。
  浏览器进程随 Codex 进程组一起终止；主动脱离进程组的后台进程不在覆盖范围内。

### 受限浏览器模式（`[browser].mode = "slack_dm"`）

**修复目标，尚未通过常驻验收。** 受限模式复用 Codex 适配器。以下约束与[计划 B5 和 R01–R11](slack-browser-plan.zh-CN.md)共同定义验收标准。全量模式的领取前浏览预检及进程组说明不适用于此模式。

- 配置：`mode = "slack_dm"` 加非空 `allowed_origins`（仅 `https://主机`，443 端口），要求 `headless = true`；
  `args` 拒绝 `--save-session`、`--storage-state`、`--cdp-endpoint`、`--user-data-dir` 等扩大权限或保存状态的选项。
  `[slack].enabled = true` 时若 `[browser]` 启用而 `mode` 不是 `slack_dm`，`load_browser_config`（`check` 与 worker 均调用）直接报错。
- 入口：`slack.py` 仅按静态配置和消息决定路由，不能因运行时缺失降级为普通聊天。在既有校验后解析首词 `浏览`，把规范地址写入 `browser_tasks`（与 `slack_messages` 同一事务）。
  不合规、未批准来源或频道 @ 的浏览请求创建脱敏的 `cancelled` 任务并记录固定原因码，原始链接与凭据不落库。
- 授权：`state.browser_binding(task_id, config)` 联查 `browser_tasks` 与 `slack_messages`，要求私信（`D…`）、
  配置的应用/工作区/用户一致、来源仍在 `allowed_origins`。`scheduler._run_claimed` 在领取后、占额前做受限预检
  （`harness.check_browser()`），失败只取消该浏览任务，不影响普通聊天；`supervisor.execute` 在占额事务内再次核对绑定，
  变更即取消且不占额。
- 两种受限任务均从本次私有目录启动。配置候选使用独立 `HOME`、`CODEX_HOME` 和指定的模型凭据。未配置候选时保留原生登录与接口配对。每次在同一工作目录、环境和覆盖参数下用 `codex mcp list --json` 核对唯一服务、启动命令、参数和环境。清单异常以 `browser_preflight` 停止，不启动模型。此检查发生在领取占额之后，计入本次超时，不新增一次占额。
- 读取器在握手前自检工具和资源接口。两个模式均设置 `required = true`、`startup_readiness = "connection"`，启动上限 30 秒且受任务总时限约束。模型请求中的原生函数在真实 CLI 回环验收时核对。临时配置目录的设备号和 inode 写入所有权标记，正常退出或恢复时只递归回收本次登记的目录。
- 读取：`editions/codex.py::_run_restricted` 启动 `core/browser_reader.py::ReaderSession`，在任务私有目录创建
  权限 `0600` 的 unix socket，并向 Codex 注入只暴露 `read_page`（`enabled_tools = ["read_page"]`）的 stdio MCP 适配层。
  适配层不接受参数，只把请求转发给 worker；worker 侧 `read_page()` 用最小环境白名单启动 Playwright MCP
  （追加 `--no-webmcp --block-service-workers --allowed-origins … --output-dir …`），每个任务最多导航一次并缓存结果。
  导航及每次快照都必须与绑定来源一致，最终地址随最后有效正文确定。仅有加载提示时继续等待；HTTP 4xx/5xx、登录墙、空正文、跨来源跳转和导航错误分别映射为固定失败类别；
  正文超过 12,000 字符时截断并标注。结构化读取凭据（结果类别、最终地址、标题、UTC 时间、是否截断、HTTP 状态）
  由 worker 用一次性调用标识核对任务与请求地址，成功时只将审计字段与终态同事务写入 `browser_tasks`。无标题时保留来源和时间。
- 上下文：`governance.compose_browser` 只含宪法、任务原文与浏览限制，不含身份、用户资料、目标与记忆。
- 终态：读取成功 `succeeded` + `browser_outcome = read`；页面级失败 `cancelled` + `browser_outcome = unavailable`
  （保留已占额度，不改变连续失败计数，不保存模型答案）；授权失效 `cancelled` + `browser_outcome = denied`（不占额）；
  未调用工具、记录错配和 MCP 运行时故障分别以 `browser_no_read`、`browser_record` 和 `browser_runtime` 失败，计入连续失败。
- 清理：统一任务截止时间。超时或中断先停止读取，回收独立 MCP 进程组和浏览器子进程，再释放槽位。socket 位于任务私有目录（路径过长时通过 `/tmp/vnxr-*` 短符号链接绑定，并在 `reader-link.txt` 登记）；
  `_task_files.py` 的受管文件名单包含 `reader.sock`、`reader-link.txt`，崩溃回收同时删除已登记的短符号链接，
  不删除未知文件。Playwright 输出目录以 `1733` 权限在系统临时目录创建（浏览器用户可能不同于 worker 用户，
  仅可创建不可列举），其中只有临时页面快照 YAML，由 worker 在调用结束时删除。
- 边界：`allowed_origins`、`--allowed-origins` 与重定向校验都是应用层约束，受限模式本身不建立网络出口隔离；
  当前默认仍以 worker 用户和网络权限运行，不能用于常驻试用。试用前必须部署并复验主机侧隔离，例如
  用独立低权限用户运行 Playwright MCP 与 Chromium（`[browser].command` 指向降权包装脚本、`[browser.env]`
  将 HOME 指向专用目录），用 nftables 按该用户 uid 只放行到本机允许列表 CONNECT 代理，代理校验主机名与解析地址
  （拒绝私网、回环、链路本地和元数据地址），`[browser].args` 追加 `--proxy-server`。历史合成站点结果仅适用于当时的隔离环境。

### 排查执行失败

用 `python3 -m vardnox status ID` 查看单条任务的 `error`、`error_code` 和 `hint`。
启动预检失败时直接查看终端错误，任务仍在队列中。旧数据库首次打开时自动补充
`error_code` 列，保留旧错误文字，历史记录不推测类别。

| error_code | 检查方向 |
| --- | --- |
| `context`、`local_io` | 宪法和上下文文件、工作目录、临时目录及权限 |
| `auth`、`quota`、`rate_limit`、`network` | 登录凭据、账户用量、请求频率、网络连接 |
| `timeout`、`interrupted` | 先检查任务是否已产生部分结果，再决定是否重新入队 |
| `no_reply`、`invalid_reply` | 最终回复文件是否为空、编码是否为 UTF-8 |
| `browser_busy` | 浏览器会话槽位已满（达到 `max_concurrent_sessions`），确认无遗留会话后重新提交 |
| `browser_no_read` | 模型未调用 `read_page()` 或未产生可信读取记录，检查模型与 MCP 接线后重新提交 |
| `browser_record` | 读取凭据与任务绑定不一致，检查读取器日志后再决定是否重新提交 |
| `browser_denied` | 浏览授权已撤销或不再覆盖该任务；未占额，不访问网页 |
| `browser_unavailable` | 页面级读取失败（任务 `cancelled`，无模型答案）；或浏览器运行时不可用导致浏览任务被取消 |
| `browser_preflight` | 受限模式预检失败，修复浏览器运行时后重新提交浏览请求 |
| `process_exit`、`unknown` | 查看退出码或信号，检查本机 CLI 和工作环境 |

Codex 非零退出时，适配器只分析标准错误末尾最多 8 KiB 内的最后一行。
认证、额度、限流和网络类别依赖明确的英文错误提示，仅供排查。未匹配则保留
`process_exit`。原始标准错误只在临时文件中缓冲，不写入任务记录或回显。

```text
queued ──领取──> running ──> succeeded / failed / interrupted
  └──取消──> cancelled
```

只有排队中的任务能用 `cancel ID` 取消。当前任务可用 Ctrl+C 停止。
进程异常退出后，下次取得锁时把遗留的 running 标为 interrupted。
适配器启动 `editions/_wait.py` 等待进程，继承工作进程的锁文件描述符，
再启动前台 Harness。等待进程在 Harness 退出前保持该锁，即使工作进程遭到
SIGKILL，新工作进程也会报锁占用并停止领取，原任务仍显示 running。
旧调用退出后，重新启动工作进程会将原任务标为 interrupted，继续处理队列，
不会自动重放原任务。请核对旧调用可能已经产生的结果。

### 常驻进程与恢复验证

运行 `python3 -m unittest discover -s tests -p test_worker.py -v`。
测试在临时目录中启动真实工作进程，用本地程序模拟 Harness，不调用模型。
覆盖空闲后接收任务、到期顺序、单实例锁、执行失败后停队、SIGTERM 清理及
SIGKILL 后立即重启被阻止、旧调用退出后恢复。验证限于短时运行，未做长时间稳定性测试。

回归测试 `test_sigkill_blocks_restart_until_child_exits` 已在修复前失败，
修复后通过。测试确认旧子进程存活时重启失败，下一条任务保持 queued，
旧调用退出后才执行下一条，原任务只执行一次。

该机制保护前台 Harness 调用的生命周期。独立脱离的后台工具进程不在当前验证范围。
不要单独强制杀死等待进程或删除锁文件。若工作进程已被 SIGKILL，
由工作进程管理的超时也已停止，旧调用可能需要人工终止。

### 周期调度

周期规则保存在 SQLite 的 `schedules` 表中，与任务共用同一队列和单 worker。

- `vardnox schedule add TASK --every SECONDS`：间隔 60 至 31536000 秒，按原始节拍对齐推进。
- `vardnox schedule add TASK --cron "M H DOM MON DOW"`：5 段 cron，服务器本地时区、分钟粒度；
  日期与星期同时受限时按标准 cron 的 OR 规则匹配；不支持名称和秒字段。
- `vardnox schedule list` 输出 JSON；`schedule pause/resume/remove ID` 管理规则。
  `resume` 从当前时间重新计算下一次触发，暂停期间不补跑。
- 每条规则最多保留一条 `queued` 任务，按 `tasks.schedule_id` 的 SQLite 条件唯一索引约束。
  已有排队任务时只推进 `next_due`，保留原任务及 `last_enqueued`。实际入队时才更新
  `last_enqueued`。运行中和已结束的任务不占用待执行名额，同名规则与手工任务互不影响。
- 暂停或删除规则不会取消已有任务。恢复规则时在同一写事务内读取和更新，删除后不复用规则 ID。
  升级前先停止旧 worker。新版首次访问数据库时在事务中升级表结构，旧任务缺少来源信息，
  保留为 `schedule_id = NULL`，不猜测来源、不删除、不计入新规则上限。
- cron 最多搜索一个完整的 400 年公历周期。规则推进失败时只暂停该规则，
  `schedule list` 的 `last_error` 保留原因，成功恢复后清空。
- 夏令时切换时段按本地墙上时间计算，可能出现一次跳过或重复，不做额外补偿。
- 周期任务失败同时计入该规则和实例的连续失败次数，手工任务只计入实例。默认连续失败 3 次暂停对应范围。
  规则因连续失败自动暂停时，已排队的任务也会被跳过，其他可运行任务不受队首阻塞。
  这与只停止后续入队的手工暂停有别。完整规则见[失败与额度策略](failure-policy.zh-CN.md)。

### 调用预算与恢复

每个数据目录默认每天可尝试调用 Harness 10 次，UTC 零点换日。准备上下文失败不占额。
调用记录按任务 ID 唯一保存，子进程启动失败、超时和中断不退还额度。一次尝试可包含多次供应商请求。
升级前停止旧 worker，备份停止写入的数据目录。首次打开旧库时升级结构，保留历史数据，旧任务不追溯计费。
不要用旧版 worker 继续消费升级后的队列，旧程序不会检查新增保护。

用 `vardnox policy status` 查看用量与暂停原因，`vardnox policy events` 查看本地事件。
修复原因并核对待执行任务后，用 `vardnox policy resume` 恢复实例，`vardnox schedule resume ID` 恢复单条规则。
两者分别生效，不会清空当日用量或重放失败任务。日预算耗尽后自动等到次日，失败暂停不会随换日解除。

### 系统服务（systemd 用户服务）

`vardnox service install|status|uninstall` 管理 `~/.config/systemd/user/vardnox.service`
（遵循 `XDG_CONFIG_HOME`）。仅支持带 systemd 的 Linux；macOS 无 systemd 时 `install` 报错退出。

- `install` 要求 `config.toml` 中 `execution_enabled = true`、`timeout_seconds` 合法且 Harness 预检通过，
  否则拒绝且不写文件。生成单元后依次执行 `systemctl --user daemon-reload` 和
  `systemctl --user enable --now vardnox.service`。若启用或启动失败，按安装前状态撤销新增的启动和启用，
  恢复原单元并重新 `daemon-reload`。回滚失败会明确报告。无需数据目录即可查询或卸载单元。
- 单元使用 `Restart=on-failure`、`RestartSec=30`、`StartLimitIntervalSec=600`、
  `StartLimitBurst=5`，`WantedBy=default.target`，`WorkingDirectory` 为 `<home>/workspaces`，
  并记录安装时的 `PATH`。通过安装后的 `vardnox` 命令调用时 `ExecStart` 指向该命令；
  通过源码运行时回退为 `python -m vardnox` 并写入 `PYTHONPATH`。
- 不会覆盖非 Vardnox 管理的同名单元文件；`uninstall` 只删除带管理标记的单元，
  先 `disable --now` 再删除并 `daemon-reload`。
- 用户级服务开机自启需 `loginctl enable-linger <user>`。日志使用
  `journalctl --user -u vardnox.service`。单元文件不在数据目录内，迁移后需在目标机重新执行
  `service install`。
- 本地测试用 `systemctl` 替身验证单元内容、调用序列、拒绝与回滚。Linux 测试机已验证
  [旧版服务安装与卸载](linux-systemd-validation.zh-CN.md)及[当前版本隔离单元的联调与恢复](linux-runtime-validation.zh-CN.md)。
  600 秒内的 5 次限制按启动次数计算，包含首次启动和领取前预检失败的启动。

## 用户数据与迁移

```text
~/.vardnox/                  # 可由 VARDNOX_HOME 或 --home 指定
├── config.toml              # 默认禁用执行，单次超时 120 秒
├── constitution/
│   ├── CONSTITUTION.md
│   └── domains/              # 预留，尚未自动加载
├── identity/{IDENTITY,USER}.md
├── goals/GOALS.md
├── memory/MEMORY.md
├── tasks/state.sqlite3      # 任务首次入队或查询时创建
├── workspaces/              # Harness 工作目录
├── skills/                  # 预留，尚未自动安装
└── runtime/                 # 本机工作锁与浏览器会话槽位，可重建
```

迁移时停止工作进程和其他写入，确认旧 Harness 也已退出，复制除 runtime 外的整个
用户目录，保留私有权限。SQLite 的关联文件如 `-wal`、`-shm` 存在也应一并复制。
目标机在启动工作进程前将复制后的 `config.toml` 中顶层
`execution_enabled` 改为 `false`。运行 `init` 补齐目录，再用 `status`
和 `preview` 核对队列与上下文。确认后再按需启用执行。
另行配置 Harness 的凭据、模型和原生工具。原生会话与缓存不在迁移范围内。

离线迁移测试 `python3 -m unittest discover -s tests -p test_migration.py`
使用临时目录验证停止写入后的复制、任务记录、SQLite 完整性及源和副本的独立性。
基线 `5fb2bb2` 已完成[macOS 到 Linux 的隔离跨机验证](migration-validation.zh-CN.md)，
核对合成资料、六张应用表、待办单次执行及停写备份恢复。服务恢复与运行中备份仍未验证。
含绝对路径的 Harness 配置可能需要在目标机修改。备份包含明文任务和个人资料，应限制访问。

## 当前限制与下一步

- 本地单用户、可信目录。任务、回复和记忆明文存储。宪法作为提示词传入，硬限制只有程序实际检查和 Harness 实际执行的部分。只读参数无法替代对原生工具、钩子及数据外发的审查。
- 预览展示 Vardnox 拼接的文本。入队后若资料发生变化，执行时使用新内容。Harness 还可能添加自身上下文。
- 支持立即、延迟一次性任务和周期规则（`--every` 或 5 段 cron）。worker 为前台常驻进程；Linux 上可用 `service install` 安装 systemd 用户服务，macOS 与无 systemd 环境需自行保持进程运行。浏览器能力通过 `[browser]` 配置与 Playwright MCP 注入接入；Slack 私信浏览要求显式 `mode = "slack_dm"` 与来源清单，且不提供网络出口隔离。Slack 私信及可选指定频道入口需单独启动，暂不支持 Web 或跨会话恢复。实际费用和剩余额度未知。
- 安装脚本面向 macOS/Linux 的 POSIX shell。Linux 基线 77 项测试与第 8 步隔离候选包 103 项测试均通过，离线冒烟通过；隔离 systemd 启停、故障恢复与启动限流已实测。Windows 与开机自启未验证。
- [失败与额度策略](failure-policy.zh-CN.md)只限制本实例的 Harness 尝试次数。告警仅在本地保存和输出，未接入外部通知。
- 源码基线 `2c6cda5` 已在隔离常驻 systemd worker 下完成一次 Codex/Kado 浏览器任务并落库。任务结束后仍有 4 个 Git 抓取进程，停止临时单元后退出。该次调用未采到 Node MCP 环境，默认密钥过滤行为仍为 NOT_TESTED。实际额度消耗未知。故障与浏览器实验中真实 Codex、真实 MCP 和 Harness 替身的范围见[运行时记录](linux-runtime-validation.zh-CN.md)。

## 后续设计（尚未实现）

第 11 步已完成 [Gemini CLI 0.25.2 离线评估](harness-evaluation.zh-CN.md)，覆盖非交互调用、本地读文件、配置隔离和接入差异。当前实现仍只加载 Codex，新增适配器的优先级等待第 12 步决定。

1. 增加第二个适配器时复用相同的检查、执行接口及个人数据。候选包括 DeepSeek、Gemini 和 WorkBuddy，逐个验证非交互能力、模型配置和分发条件。每个实例只加载所选适配器。
2. 拟提供 `harness list`、`harness status` 和 `harness switch`。切换前暂停领取，等当前任务完成或由用户中止。先验证新环境再保存绑定，失败时保留原配置。切换后由用户复核待执行任务再恢复，原生会话不承诺迁移。


### 下一阶段：多模型、审批、连续对话与公开网页（结构版本 3）

- **数据库**：`State` 升级到 `PRAGMA user_version = 3`。`call_attempts` 改为多行账本（`id` 主键、`attempt_no`、`alias`、`model`、`outcome`、`error_code`、`finished_at`），旧单次记录迁移为 `outcome='legacy'`；新增 `model_cooldowns`、`approvals`、`conversation_branches` 表；`tasks` 增加 `conv_key`、`data_class`；`slack_messages` 增加事件时间、对话键、分支、父分支、根消息、类型等字段；`browser_tasks` 增加 `web_mode`、`web_query`、`sources`、`progress`。迁移在单写事务中完成，可中断重试。
- **多模型配置**：`[models]` + `[[models.candidates]]` + `[providers.<name>]`，字段与校验见[需求规格](requirements-next.zh-CN.md)与[Slack 产品文档](slack.zh-CN.md)。候选配置指纹用于绑定收费审批；审批后配置变化即拒绝调用。
- **尝试与切换**：`supervisor.execute` 固定本轮提示词，逐次在写事务中检查开关/绑定/暂停/预算/总时限/审批并占额；仅 `quota` 与 `rate_limit` 继续下一候选；其他失败立即终止且不切换。`_execute_legacy` 保留无 `[models]` 时的原单次行为。
- **收费审批**：自动候选耗尽且有收费候选时任务转 `awaiting_approval` 并释放资源；Slack 私信审批线程记录在 `approvals`（含候选、模型、指纹、原因、上下文范围、费用、有效期、消息 ts）；精确指令仅在该线程由授权用户消费。获批后任务重新入队，调用前同一事务内复核并消费授权。本地任务用 `vardnox approval` 审批。
- **连续对话**：Slack 入口写入 `conv_key`/`branch_id` 等；`conversation.build_history` 只取成功且 `delivery='sent'` 的 `chat`/`browser` 轮次，限制长度并标注截断/投递缺口；`新对话` 递增分支并立即返回控制回复，不调用模型；公开网页任务只带 `browser` 轮次与来源。
- **公开网页**：`browser.mode = "public_web"` 与 `slack_dm` 并存。`core/web_reader.py` 的 stdio MCP 适配层只提供三个业务工具，两种受限模式的隔离和原生资源函数例外见[需求 R5](requirements-next.zh-CN.md#6-r5-自主搜索与跨站浏览)；worker 侧 `WebSession` 启动独立 Playwright MCP 进程、逐跳校验公开地址、限制站点/页面/动作数、拒绝登录与写入类控件、保存可信进度并在结束时终止整个进程组。子资源与网络出口隔离仍属部署层职责。


## 可选共享任务库（schema 7）

默认部署仍然是单 home、单 Worker；未配置 `task_queue` 时原有命令和行为不变。
共享模式由管理员显式启用。研究库升级时保留已有任务、排期、调用和研究策略账本，新增聊天策略账户，不合并旧聊天库。两个可信控制进程使用独立 home、配置、模型及运行目录，指向同一个已存在的 SQLite 文件：

```toml
[task_queue]
role = "research" # 另一个 home 设为 "chat"
database = "/absolute/private/shared-task-db/state.sqlite3"
```

共享数据库只应挂载给可信控制进程。模型/Harness 子进程必须在 OS 沙箱内无法读取共享目录、另一角色的身份/历史/凭据，也不能通过网络、父进程文件描述符或 `/proc` 绕过。只有具备这些隔离条件的部署才启用共享模式，不能把共享目录直接暴露给不可信工具。角色锁按数据库路径及角色区分，模型调用和失败额度分别持久化；旧无角色 Worker 拒绝打开已进入共享模式的库。同角色一个执行器、不同角色可同时执行。每个角色的恢复只影响该角色任务和请求。内部定时规则归所属角色，委派周期规则由聊天控制器物化。Slack 状态总览为确定性读取，背景任务详情仅提供状态及时间、故障类别，不显示任务原文或结果。

生产迁移：先停队列写入和执行器并确认没有未结束的调用，对研究库做 SQLite 一致性备份，归档旧聊天库；验证副本升级和逐表保留，配置两个角色且更新独立部署脚本的查询、额度和监控路径，再启动各角色并验收。不可让 schema 6 或更旧的执行器连接到升级后的库。回退时先停止所有写入并使用迁移前备份；若已产生新任务，必须保留升级库并决定如何回退，不能覆盖新增记录。
