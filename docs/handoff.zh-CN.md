# Vardnox 工作交接

交接日期 2026-12-26 · 开发版本 `0.1.0.dev0` · 仓库基线 `main@c60db36`
（第一阶段骨架 `ee36156`，安装与首次设置 `0b4ed88`，周期调度与系统服务 `b68686a`，调度与系统服务修复 `3f98238`，浏览器接入 `c60db36`）

**当前阶段：本地骨架、统一安装与首次设置、内置周期调度、systemd 用户服务管理与浏览器能力接入已实现，
通过离线复验。** 浏览器能力在 Linux 测试机上通过一次真实任务验证（单次 worker），systemd 常驻服务下
的浏览器任务、真实 Codex 长期运行和跨机器迁移仍待验证。
失败策略以草稿形式记录在 [failure-policy.zh-CN.md](failure-policy.zh-CN.md)，待确认。

## 1. 项目目标

Vardnox 是一个轻量、自托管、可常驻的个人 AI 系统。用户在本机维护宪法、身份、个人资料、目标和记忆，提交即时或延迟任务，并在同一处查看执行状态和结果。

- **Vardnox** 管理个人上下文、任务队列、周期规则、执行开关、超时、结果记录和 systemd 用户服务。个人数据集中在独立目录，便于停机复制和迁移。
- **Harness** 是实际调用模型的执行环境，用户通过其原生配置管理模型、凭据、工具和 MCP。每个实例固定一个 Harness。当前仅支持 Codex CLI，项目明确排除 Claude Code。许可证以仓库文件为准。[LICENSE](../LICENSE)
- **首阶段交付** 是本地单用户 CLI 和串行 worker。默认关闭真实执行。用户显式开启后，worker 才可领取并执行任务。宪法作为上下文传给 Harness，实际约束来自程序检查与 Harness 的执行环境。[架构说明](architecture.zh-CN.md)

## 2. 当前进度与证据

| 领域 | 进展 | 证据与适用范围 |
| --- | --- | --- |
| 本地 CLI 和任务状态 | `init`、`preview`、`enqueue`、`status`、`cancel`、`check`、`work` 已实现。支持即时和延迟一次性任务，任务及回复写入 SQLite。 | 本轮测试覆盖初始化保留原数据、到期顺序、取消、执行开关和旧数据库兼容。[入口](../vardnox/core/gateway.py) · [任务状态](../vardnox/core/state.py) |
| 个人上下文 | 执行时读取宪法、身份、资料、目标和用户维护的 `MEMORY.md`。任务回复保存在任务记录里。 | 本轮离线测试核对预览和传入 Harness 的上下文。入队后编辑资料，执行时会读取新内容。领域宪法和 Skills 目录为预留。[上下文构建](../vardnox/core/governance.py) |
| Codex 适配器 | 支持 PATH 或绝对路径绑定，启动时预检。执行使用临时会话和只读沙箱，支持错误分类、超时与中断处理。 | 本轮以临时数据目录运行 `check`，本机 `codex-cli 0.179.0` 通过版本和必要参数检查。预检不验证登录、模型访问或额度。[适配器](../vardnox/editions/codex.py) |
| 串行、失败和恢复 | 同一数据目录只允许一个 worker。任务执行失败后 worker 退出，失败或中断的任务需人工复核后重新提交。 | 本轮通过预检进程清理、空闲唤醒、SIGTERM，以及 SIGKILL 后旧前台调用退出前阻止重启的测试。主动脱离进程组的后台进程和长时间稳定性待验证。[调度器](../vardnox/core/scheduler.py) · [worker 测试](../tests/test_worker.py) · [预检测试](../tests/test_preflight.py) |
| 安装与首次设置 | `scripts/install.sh` 统一安装入口和仓库内零依赖构建后端 `_build_backend.py`。`init` 首次创建配置时检测 PATH 上的 `codex` 并记录绝对路径；未找到时保留 `"codex"` 并输出离线指引；`--harness-executable` 可另选；重复 `init` 保留配置与数据；真实执行默认关闭。 | 本轮在临时 HOME 下以干净 venv 离线安装（Python 3.11.13 / 3.13.12 / 3.15.2），安装后的入口在仓库外完成初始化、离线命令、重复安装保留数据，并用本地替身完成 worker 执行落库。`tests/test_install.py`、`tests/test_runtime.py` 覆盖。Linux 未验证。[安装脚本](../scripts/install.sh) · [构建后端](../_build_backend.py) · [初始化](../vardnox/home.py) |
| 周期调度 | 新增 `schedules` 表与 `vardnox schedule add/list/pause/resume/remove`。支持 `--every SECONDS`（60 秒起，保持原始节拍）和 5 段 `--cron`（本地时区、分钟粒度、标准 DOM/DOW OR 规则）。worker 每轮把到期规则物化为一条任务并推进 `next_due`；停止或忙碌期间错过的多次触发合并为一次立即执行，不补跑多次；`resume` 从当前时间重新计算。 | `tests/test_schedule.py` 覆盖 cron 解析与非法表达式、CLI 管理、错过合并与暂停不物化；`tests/test_worker.py` 新增真实 worker 测试：定时任务自动执行一次、推进 `next_due`、空闲轮询不重复入队。夏令时切换时段不做额外补偿。[周期计算](../vardnox/core/schedule.py) · [状态](../vardnox/core/state.py) |
| 系统服务与失败策略 | 新增 `vardnox service install/status/uninstall`，管理 systemd 用户单元 `~/.config/systemd/user/vardnox.service`。单元使用 `Restart=on-failure`、`RestartSec=30`、`StartLimitBurst=5`、`StartLimitIntervalSec=600`。`install` 要求执行开启且 Harness 预检通过，拒绝覆盖非 Vardnox 管理的单元，systemctl 失败时回滚。失败策略草稿见文档。 | `tests/test_service.py` 用本地替身 `systemctl` 验证单元内容、调用序列、拒绝条件、回滚、状态与卸载；macOS 无 systemd，Linux 真机启停、重启、linger 待实测。失败策略默认值待用户确认。[服务管理](../vardnox/core/service.py) · [失败策略（草稿）](failure-policy.zh-CN.md) |
| 浏览器能力 | 新增 `[browser]` 配置与 `core/browser.py`：`enabled`、`headless`、`max_concurrent_sessions`、`navigation_timeout_seconds`、`idle_timeout_seconds`，以及运行时绑定 `command`、`args`、`[browser.env]`。启用时每次 Codex 调用通过 `-c` 注入 `vardnox_browser`（Playwright MCP），映射 `--headless`/`--isolated`/`--timeout-navigation`/`--idle-timeout`，自动批准其工具；不修改 `~/.codex/config.toml`。预检校验运行时版本与参数，槽位锁限制并发会话，配置或运行时变更在领取前停止 worker。`init` 默认配置包含关闭状态的 `[browser]`。 | 本轮 67 项测试在 macOS（Python 3.13）与 Linux 测试机（Python 3.12）通过；服务器任务 4 经 Vardnox worker 使用注入的浏览器 MCP 读取 example.com 成功（27 秒，`succeeded`），会话日志记录 `browser_navigate`，无残留进程，槽位释放。任务 3 因非登录环境缺少 `KADO_API_KEY` 失败，非配置问题。记录见 [Linux 浏览器能力验收](linux-browser-vardnox-validation.zh-CN.md)。[浏览器模块](../vardnox/core/browser.py) · [适配器](../vardnox/editions/codex.py) · [浏览器测试](../tests/test_browser.py) |
| 数据迁移 | 已有停机复制流程。迁移个人文件和 SQLite，目标机单独配置 Harness。 | 本轮通过本机停机复制测试，覆盖 SQLite 完整性、记录保留和源副本独立性。systemd 单元不在数据目录内，迁移后需重新执行 `service install`。跨机器迁移、运行中备份待验证。[迁移测试](../tests/test_migration.py) · [迁移步骤](architecture.zh-CN.md#用户数据与迁移) |
| 验证及发布 | 本轮在 macOS arm64 上以 Python 3.13.12、在 Linux 测试机上以 Python 3.12.3 分别运行 **67 项测试通过**（macOS 有 1 项 systemd 测试跳过），离线端到端冒烟通过。 | 历史记录显示早期骨架用 GPT-6 Luna / low 完成一次真实调用，回复 `VARDNOX_OK` 并落库，worker 耗时 15.25 秒。本轮当前版本在 Linux 测试机完成一次真实浏览器任务（任务 4，`succeeded`，27 秒，回复页面标题 `Example Domain` 并记录 `browser_navigate`）；任务 3 因非登录 SSH 环境缺少 `KADO_API_KEY` 失败。其他历史改动（错误分类、等待进程、预检清理、安装与首次设置、周期调度、服务管理）仍只有离线覆盖，**非浏览器任务的真实调用当前版本仍为 `NOT_TESTED`**。Linux 安装与测试已通过，systemd 真机行为与浏览器常驻服务待验证。[阶段审核](review-phase1.zh-CN.md) · [浏览器验收](linux-browser-vardnox-validation.zh-CN.md) · [冒烟脚本](../scripts/smoke_codex.py) |

## 3. 接手操作

从仓库根目录执行。运行时依赖 Python 3.11+、SQLite 3.35+。

安装到隔离虚拟环境并链接命令（不修改 shell 配置、不安装 Codex、不触碰 `~/.vardnox`）：

```sh
./scripts/install.sh
vardnox init
```

`install.sh` 可用 `PYTHON=/path/to/python3` 选择解释器，用 `VARDNOX_BIN_DIR` 修改命令链接目录；重复执行会升级同一位置的安装并保留用户数据。也可直接运行源码，以下命令使用临时用户目录，冒烟脚本默认用本地替身自动验证回复落库。

```sh
python3 -m unittest discover -s tests -v
python3 scripts/smoke_codex.py

vardnox_home="$(mktemp -d)"
python3 -m vardnox --home "$vardnox_home" init
python3 -m vardnox --home "$vardnox_home" preview '列出当前目标'
python3 -m vardnox --home "$vardnox_home" enqueue '列出当前目标' --delay 60
python3 -m vardnox --home "$vardnox_home" status
# 本机装有已信任的 Codex CLI 时，可选运行预检。
python3 -m vardnox --home "$vardnox_home" check
```

周期任务与系统服务（启用执行后）：

```sh
vardnox schedule add '总结当前目标' --cron '0 9 * * *'
vardnox schedule add '检查队列' --every 3600
vardnox schedule list
vardnox schedule pause 1
vardnox schedule resume 1
vardnox schedule remove 1

vardnox service install     # Linux + systemd，写入并启用 ~/.config/systemd/user/vardnox.service
vardnox service status
vardnox service uninstall
loginctl enable-linger "$USER"   # 需要未登录时开机自启
journalctl --user -u vardnox.service
```

`init` 首次运行会检测本机 `codex` 并把绝对路径写入 `[harness].executable`；未安装 Codex 时仍可离线初始化、预览、入队、查询、取消和添加周期规则。首次设置可用 `vardnox init --harness-executable /path/to/codex` 另选，之后配置请编辑 `config.toml`。已有配置不会被覆盖。

日常数据默认在 `~/.vardnox`。排查失败任务用 `status ID` 查看 `error`、`error_code` 和 `hint`。若 worker 被强制终止且锁仍占用，先确认旧 Harness 是否仍在运行，保留锁文件。迁移前停止所有写入并确认旧 Harness 已退出，按架构说明复制数据，目标机先保持执行关闭并核对队列与上下文。任务、回复和个人资料明文存储，应限制数据目录及备份的访问权限。失败处理与恢复流程见[失败策略（草稿）](failure-policy.zh-CN.md)。

## 4. 后续工作计划

以下为建议顺序，供接手人安排。开发负责人、排期及下一款 Harness 待确定。

| 顺序 | 工作 | 验收条件 |
| --- | --- | --- |
| 1 | 确认失败策略草稿中的待确认项（重启上限、连续失败是否自动暂停、时区/夏令时、通知与额度上限）。 | 用户确认或修改 `docs/failure-policy.zh-CN.md` 中的默认值，并同步实现与测试。 |
| 2 | 真实调用复验（需用户授权）。用当前提交 `b68686a` 运行一次 `python3 scripts/smoke_codex.py --live`。 | 任务显示 `succeeded` 且 SQLite 中的回复为 `VARDNOX_OK`。记录版本、Codex CLI 版本和结果。若失败，记录错误并排查，保留待验证状态。真实冒烟使用临时用户目录及固定测试文本，沿用原生 Codex 设置，可能消耗额度。 |
| 3 | Linux 服务器部署验证：安装 Vardnox 与 Codex CLI，按 DeepSeek 官方文档接入 DeepSeek，验证 systemd 用户服务启停、重启、linger 与定时任务。 | 在 Linux 上通过全部测试与离线冒烟；`service install` 实际写入并启动；`journalctl` 可见日志；到点任务自动执行；失败触发启动上限后按文档人工恢复；DeepSeek 真实调用成功并落库。 |
| 4 | 基于现有接口验证第二种 Harness，再决定是否实现 `harness list/status/switch`。候选为 DeepSeek、Gemini 和 WorkBuddy。 | 先证明候选支持非交互执行、原生模型设置和可用的分发方式。切换前暂停领取，验证新绑定后才保存，失败保留旧配置，恢复前复核队列。个人数据独立于 Harness 原生会话。 |

周期任务、系统服务与失败策略目前只在 macOS 上通过离线测试（systemctl 使用本地替身），Linux 真机 systemd 行为待实测。浏览器能力已通过 `[browser]` 接入并在 Linux 测试机完成单次 worker 真实任务验证；systemd 常驻服务下的浏览器任务（需保证 `KADO_API_KEY` 在服务环境中）与空闲/导航超时边界仍待验证。Web 或消息入口、失败通知、额度上限及跨会话恢复均未实现，留待按实际需求排序。
