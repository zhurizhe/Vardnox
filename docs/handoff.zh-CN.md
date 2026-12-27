# Vardnox 工作交接

交接更新 2026-12-28（北京时间） · 开发版本 `0.1.0.dev0` · 第 1–6 步基线 `2c6cda5`

**第 1–8 步已完成。第 9 步短测和第 10 步跨机离线验收通过，第 11 步离线评估完成。第 9 步完整 24 小时验收留待换环境后进行。**
第 3–6 步 Linux 验收基线 `2c6cda5` 与第 1 步安全修复提交 `f47220c` 仅有文档差异。详见 [Linux 运行时验证](linux-runtime-validation.zh-CN.md)。

- 第 7 步确定每个实例和每条周期规则分别统计连续失败，默认满 3 次暂停对应范围。手工与周期任务共享每日 10 次 Harness 尝试，UTC 零点（北京时间 08:00）换日。阈值可配置，仅本机告警，失败暂停须人工解除。
- 第 9 步原轮因校时异常提前停止，原回访已暂停。12 月 28 日用户授权修复脚本后单独重跑两个 60 秒离线周期。换环境后再做完整 24 小时验收，届时向用户确认是否使用真实 Kado。
- 用户于 2026-12-27 授权在第 9 步等待期间，以隔离环境串行完成第 10、11 步。第 12 步等待验收结果齐备后再做。

## 1. 项目目标

Vardnox 是一个轻量、自托管、可常驻的个人 AI 系统。用户在本机维护宪法、身份、个人资料、目标和记忆，提交即时或延迟任务，并在同一处查看执行状态和结果。

- **Vardnox** 管理个人上下文、任务队列、周期规则、执行开关、超时、结果记录和 systemd 用户服务。个人数据集中在独立目录，便于停机复制和迁移。
- **Harness** 是实际调用模型的执行环境，用户通过其原生配置管理模型、凭据、工具和 MCP。每个实例固定一个 Harness。当前仅支持 Codex CLI，项目明确排除 Claude Code。许可证以仓库文件为准。[LICENSE](../LICENSE)
- **首阶段交付** 是本地单用户 CLI 和串行 worker。默认关闭真实执行。用户显式开启后，worker 才可领取并执行任务。宪法作为上下文传给 Harness，实际约束来自程序检查与 Harness 的执行环境。[架构说明](architecture.zh-CN.md)

## 2. 当前进度与证据

| 领域 | 当前状态与边界 |
| --- | --- |
| CLI、上下文与调度 | 初始化、预览、入队、状态、取消、检查、worker、周期规则已实现。任务及回复写入 SQLite，个人上下文在执行时读取。 |
| Harness | 当前仅支持 Codex CLI；执行使用临时会话及只读沙箱。预检不证明登录、模型权限或额度可用。 |
| 浏览器 | 可选 Playwright MCP，按调用注入；不修改 Codex 原生配置。新实现将浏览器环境写入私有文件，避免密钥进入命令行。 |
| 强制终止 | 持锁等待进程在旧前台 Harness 退出后回收受管文件；整个进程组被杀时，下次取得实例锁后回收。未知文件与符号链接不递归删除。 |
| 服务与恢复 | systemd 用户服务安装、状态、卸载已实现。失败或中断不自动重放。升级前停止旧 worker，保留原始数据库备份，旧 worker 无法执行新增的额度与暂停检查。 |
| 第 1 步本机验证 | macOS Python 3.13.11 全量 77 项，76 通过、1 项因缺少 systemd-analyze 跳过；离线冒烟通过。Python 3.15.2 的 50 项相关测试通过。 |
| 第 3–4 步 Linux | 77/77 测试及离线冒烟通过。隔离 systemd 常驻 worker 完成一次真实浏览器任务，SQLite 唯一成功记录耗时 27.66 秒。任务结束后曾留 4 个 Git 抓取进程，停止临时单元后退出。未采到该次真实调用的 Node MCP 环境，默认密钥过滤仍为 NOT_TESTED。 |
| 故障及浏览器 | 隔离故障恢复、限流与同一定义人工恢复已验证；浏览器超时、回收、隔离通过真实 MCP 受控实验，worker 双任务使用 Harness 替身。真实供应商故障与长期运行未测。 |
| 第 8 步保护机制 | 旧库升级到 SQLite 结构版本 2，历史任务不追溯计费。macOS 102 项通过、1 项跳过，Linux 103 项通过。第 8 步候选包仅安装在测试机的隔离目录。 |

### Linux 历史验收索引

| 记录 | 历史结论与限制 |
| --- | --- |
| [环境预检](linux-environment-preflight.zh-CN.md) | PASS，基线 `3f98238`，环境与依赖检查。 |
| [systemd](linux-systemd-validation.zh-CN.md) | PASS，基线 `3f98238`，使用离线 Harness 替身。全部会话退出及系统重启未测。 |
| [Kado](linux-kado-validation.zh-CN.md) | PASS，基线 `3f98238`，一次真实成功落库及故障测试；限登录环境的一次性 worker。 |
| [原生 MCP](linux-browser-mcp-validation.zh-CN.md) | PASS，基线 `3f98238`，原生 MCP 经一次性 worker 调用。 |
| [Vardnox 浏览器](linux-browser-vardnox-validation.zh-CN.md) | PASS，提交 `c60db36`，一次性 worker 完成真实浏览器任务。常驻服务、导航及空闲超时边界未测。 |

历史记录中的版本、配置及测试数量仅对应当时运行；历史记录不随新提交改写。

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
vardnox policy status
vardnox policy events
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

日常数据默认在 `~/.vardnox`。排查失败任务用 `status ID` 查看 `error`、`error_code` 和 `hint`。若 worker 被强制终止且锁仍占用，先确认旧 Harness 是否仍在运行，保留锁文件。迁移前停止所有写入并确认旧 Harness 已退出，按架构说明复制数据，目标机先保持执行关闭并核对队列与上下文。任务、回复和个人资料明文存储，应限制数据目录及备份的访问权限。失败处理与恢复流程见[失败与额度策略](failure-policy.zh-CN.md)。

## 4. 验收顺序和恢复点

| 顺序 | 工作 | 指定模型和级别 | 状态与验收边界 |
| --- | --- | --- | --- |
| 1 | 安全收尾 | GPT-6.1 Sol / high | 已完成，强杀回收和异常退出测试见 `f47220c`。 |
| 2 | 版本整理 | GPT-6 Luna / low | 已完成，交接提交 `2c6cda5` 已推送。 |
| 3 | Linux 更新验证 | GPT-6.1 Terra / medium | 已完成，77/77、离线冒烟、安装版和浏览器环境传递验证通过。 |
| 4 | 常驻服务联调 | GPT-6.1 Sol / high | 已完成一次 systemd、Codex、Kado 和 Playwright MCP 真实调用并落库。 |
| 5 | 故障恢复验证 | GPT-6.1 Sol / high | 已完成回环断流、缺凭据、强杀、启动限流和人工恢复验证。 |
| 6 | 浏览器可靠性 | GPT-6.1 Terra / medium | 已完成真实 MCP 超时与回收实验。安装版 worker 使用离线 Codex 替身验证任务隔离及清理。 |
| 7 | 失败与额度策略 | GPT-6 Astra / xhigh | 已确认[策略与验收用例](failure-policy.zh-CN.md)。 |
| 8 | 保护机制实现 | GPT-6.1 Sol / high | 已实现并验收。Linux 全量 103/103，隔离安装版 systemd 暂停、人工恢复和日预算阻断均通过。 |
| 9 | 长期运行验收 | GPT-6 Luna / medium | [两个 60 秒周期的短测通过](linux-runtime-validation.zh-CN.md)。2 条任务、2 次离线调用与 2 笔占额一一对应，进程与锁清理通过。原 24 小时验收提前停止，完整复测待换环境。 |
| 10 | 数据迁移验证 | GPT-6.1 Terra / medium | [跨机离线验收通过](migration-validation.zh-CN.md)。合成资料、六张应用表、待办单次执行及停写备份恢复已核对。 |
| 11 | 第二种 Harness 评估 | GPT-6 Astra / xhigh | [离线评估完成](harness-evaluation.zh-CN.md)。Gemini CLI 0.25.2 非交互成功/401、实际读文件及 A/B 配置隔离已验证。接入需新增适配器，超时辅助探针未完成。 |
| 12 | 下一阶段架构决策 | GPT-6 Astra / xhigh | 等待验收结果齐备，再按实际使用结果排序多 Harness、长期记忆与消息入口。 |
