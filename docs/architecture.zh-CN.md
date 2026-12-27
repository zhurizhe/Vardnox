# Vardnox 架构与交接

沿用仓库名称 Vardnox。原讨论中的 Dot 指一个用户自托管的个人 AI 实例。
每个实例只运行一种 Harness。`editions.load_harness` 根据实例配置加载指定适配器，
核心不枚举供应商，也不按任务切换模型。用户通过 Harness 原生配置选择模型、
凭据、工具和 MCP。当前只支持 Codex CLI。明确排除 Claude Code。

## 安装与首次设置

- 统一安装入口为 `scripts/install.sh`。脚本先检查 Python 3.11+ 与 SQLite 3.35+，
  在 `${XDG_DATA_HOME:-~/.local/share}/vardnox/venv` 创建隔离虚拟环境，
  用 pip 安装当前检出，并把 `vardnox` 命令链接到 `~/.local/bin/vardnox`
  （可用 `VARDNOX_BIN_DIR` 修改）。脚本不修改 shell 配置、不安装或升级 Codex，
  也不触碰 `~/.vardnox` 中的用户数据。重复执行会重新安装同一路径的 venv 并刷新链接，
  保留既有数据。`PYTHON=/path/to/python3` 可指定解释器。
- 构建后端为仓库内 `_build_backend.py`，`pyproject.toml` 声明 `requires = []`。
  运行时与构建都不依赖第三方包，因此在无网络、无 setuptools 的干净 venv 中，
  `pip install .` 与 `install.sh` 均可安装（`pipx install .` 亦可；pipx 首次
  初始化自身环境时可能需要网络）。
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
| Scheduler | `core/scheduler.py` 以文件锁限制每个数据目录只有一个工作进程。策略放行后才生成到期任务，按到期时间、ID 顺序领取可运行任务；空闲时每两秒检查一次 |
| Policy | `core/policy.py` 管理实例及周期规则连续失败计数、人工恢复、UTC 日调用预算和本地事件。与任务共用同一 SQLite 数据库 |
| Schedule | `core/schedule.py` 解析 5 段 cron（本地时区、分钟粒度）和 `--every` 间隔，计算下一次到期时间并合并错过的触发 |
| Service | `core/service.py` 生成并管理 systemd 用户单元，`install` 校验执行开关、写入单元、执行 `daemon-reload` 和 `enable --now`，失败时回滚 |
| Governance | `core/governance.py` 每次领取前检查执行开关及超时，执行前加载当前宪法、身份、用户资料和目标 |
| Browser | `core/browser.py` 解析并校验 `[browser]`，预检 Playwright MCP 运行时，生成注入 Codex 的 `vardnox_browser` MCP 配置，并用本地槽位锁限制并发浏览器会话 |
| Memory | `core/memory.py` 读取用户维护的 MEMORY.md。回复只进入任务记录，不自动写成长期记忆 |
| Supervisor | `core/supervisor.py` 在上下文就绪后、进入 `Harness.run` 前提交调用记录。占额后崩溃也不退款。调用结束后记录结果或中断 |
| State | `core/state.py` 用 SQLite 持久化任务、到期时间、开始与结束时间、状态、回复、错误以及周期规则 |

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
  超时或可处理的中断会删除这两个受管文件。worker 遭 `SIGKILL` 后，持锁等待进程保留文件直到旧前台 Harness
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
- 边界：模型通过 Codex 的 MCP 工具自主操作浏览器；Playwright MCP 运行在 Codex 沙箱之外，
  具有 worker 用户与网络权限，可访问网页并生成页面快照/文件。Codex 原生配置中的其他 MCP 服务器
  （如 `[mcp_servers.playwright]`）仍属 Harness 原生工具，不受 `[browser].enabled` 控制；
  若要让 Vardnox 成为唯一浏览器入口，应移除原生重复配置。`headless = false` 需要可用显示环境。
  浏览器进程随 Codex 进程组一起终止；主动脱离进程组的后台进程不在覆盖范围内。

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
- 支持立即、延迟一次性任务和周期规则（`--every` 或 5 段 cron）。worker 为前台常驻进程；Linux 上可用 `service install` 安装 systemd 用户服务，macOS 与无 systemd 环境需自行保持进程运行。浏览器能力通过 `[browser]` 配置与 Playwright MCP 注入接入；未接入 Web、消息渠道或跨会话恢复。实际费用和剩余额度未知。
- 安装脚本面向 macOS/Linux 的 POSIX shell。Linux 基线 77 项测试与第 8 步隔离候选包 103 项测试均通过，离线冒烟通过；隔离 systemd 启停、故障恢复与启动限流已实测。Windows 与开机自启未验证。
- [失败与额度策略](failure-policy.zh-CN.md)只限制本实例的 Harness 尝试次数。告警仅在本地保存和输出，未接入外部通知。
- 源码基线 `2c6cda5` 已在隔离常驻 systemd worker 下完成一次 Codex/Kado 浏览器任务并落库。任务结束后仍有 4 个 Git 抓取进程，停止临时单元后退出。该次调用未采到 Node MCP 环境，默认密钥过滤行为仍为 NOT_TESTED。实际额度消耗未知。故障与浏览器实验中真实 Codex、真实 MCP 和 Harness 替身的范围见[运行时记录](linux-runtime-validation.zh-CN.md)。

## 后续设计（尚未实现）

第 11 步已完成 [Gemini CLI 0.25.2 离线评估](harness-evaluation.zh-CN.md)，覆盖非交互调用、本地读文件、配置隔离和接入差异。当前实现仍只加载 Codex，新增适配器的优先级等待第 12 步决定。

1. 增加第二个适配器时复用相同的检查、执行接口及个人数据。候选包括 DeepSeek、Gemini 和 WorkBuddy，逐个验证非交互能力、模型配置和分发条件。每个实例只加载所选适配器。
2. 拟提供 `harness list`、`harness status` 和 `harness switch`。切换前暂停领取，等当前任务完成或由用户中止。先验证新环境再保存绑定，失败时保留原配置。切换后由用户复核待执行任务再恢复，原生会话不承诺迁移。
