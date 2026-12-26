# Vardnox 工作交接

交接日期 2026-12-26 · 开发版本 `0.1.0.dev0` · 实现基线 `f47220c`

**当前状态：安全收尾与本机离线验证完成，Linux 新版本尚未验证（NOT_TESTED）。**
历史 Linux 验收对应较早版本和特定运行方式，不能证明本次安全修复或常驻真实浏览器任务已通过。
下一步更新 Linux 并验证，暂不启动后续阶段。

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
| 服务与恢复 | systemd 用户服务安装、状态、卸载已实现。失败任务保留，后续任务保持排队；失败策略的额度与通知仍未完成。 |
| 本机验证 | 当前实现 macOS Python 3.13.11 全量 77 项，76 通过、1 项因缺少 systemd-analyze 跳过；离线冒烟通过。Python 3.15.2 的 50 项相关测试通过。 |
| Linux 当前版本 | `f47220c` 的安装、测试、真实浏览器及 systemd 集成均为 NOT_TESTED。历史证据见下表。 |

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

## 4. 后续工作顺序

| 顺序 | 工作 | 状态与验收边界 |
| --- | --- | --- |
| 1 | 安全收尾 | 本机验证完成，实现基线 `f47220c`。 |
| 2 | 版本整理 | 实现与交接分开提交，统一历史证据与当前状态。 |
| 3 | Linux 更新验证 | 更新安装，运行测试与离线冒烟，核对新版本安全行为；结果待验证。 |
| 4 | 常驻 systemd Codex Kado Playwright MCP 落库 | 验证服务环境、真实工具调用与结果落库。 |
| 5 | 故障恢复 | 验证失败、重启与队列保留。 |
| 6 | 浏览器可靠性 | 验证超时、重连和资源释放。 |
| 7 | 失败额度策略 | 确认策略后实现并验证。 |
| 8 | 保护实现 | 按确认的保护范围实现并验证。 |
| 9 | 长时运行 | 先验证 24 小时，再推进至 72 小时。 |
| 10 | 跨机器迁移 | 停机复制并核对数据与目标机配置。 |
| 11 | 第二种 Harness 评估 | 先验证非交互能力与配置，再决定接入。 |
| 12 | 架构决策 | 根据前述证据决定后续架构。 |

失败策略草稿见 [failure-policy.zh-CN.md](failure-policy.zh-CN.md)，尚待确认。跨机器迁移、长期运行、失败通知与额度保护尚未完成。
