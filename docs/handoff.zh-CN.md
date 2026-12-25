# Vardnox 工作交接

交接日期 2026-12-25 · 开发版本 `0.1.0.dev0` · 仓库基线 `main@0b4ed88`
（第一阶段骨架 `ee36156`，统一安装与首次设置 `0b4ed88`）

**当前阶段：第一阶段本地骨架、统一安装入口和首次设置已提交并通过离线复验。**
当前代码已在本地提交，可从仓库检出。真实 Codex 调用、长期运行和跨机器迁移仍待验证。

## 1. 项目目标

Vardnox 是一个轻量、自托管、可常驻的个人 AI 系统。用户在本机维护宪法、身份、个人资料、目标和记忆，提交即时或延迟任务，并在同一处查看执行状态和结果。

- **Vardnox** 管理个人上下文、任务队列、执行开关、超时和结果记录。个人数据集中在独立目录，便于停机复制和迁移。
- **Harness** 是实际调用模型的执行环境，用户通过其原生配置管理模型、凭据、工具和 MCP。每个实例固定一个 Harness。当前仅支持 Codex CLI，项目明确排除 Claude Code。许可证以仓库文件为准。[LICENSE](../LICENSE)
- **首阶段交付** 是本地单用户 CLI 和串行前台 worker。默认关闭真实执行。用户显式开启后，worker 才可领取并执行任务。宪法作为上下文传给 Harness，实际约束来自程序检查与 Harness 的执行环境。[架构说明](architecture.zh-CN.md)

## 2. 当前进度与证据

| 领域 | 进展 | 证据与适用范围 |
| --- | --- | --- |
| 本地 CLI 和任务状态 | `init`、`preview`、`enqueue`、`status`、`cancel`、`check`、`work` 已实现。支持即时和延迟一次性任务，任务及回复写入 SQLite。 | 本轮测试覆盖初始化保留原数据、到期顺序、取消、执行开关和旧数据库兼容。[入口](../vardnox/core/gateway.py) · [任务状态](../vardnox/core/state.py) |
| 个人上下文 | 执行时读取宪法、身份、资料、目标和用户维护的 `MEMORY.md`。任务回复保存在任务记录里。 | 本轮离线测试核对预览和传入 Harness 的上下文。入队后编辑资料，执行时会读取新内容。领域宪法和 Skills 目录为预留。[上下文构建](../vardnox/core/governance.py) |
| Codex 适配器 | 支持 PATH 或绝对路径绑定，启动时预检。执行使用临时会话和只读沙箱，支持错误分类、超时与中断处理。 | 本轮以临时数据目录运行 `check`，本机 `codex-cli 0.179.0` 通过版本和必要参数检查。预检不验证登录、模型访问或额度。[适配器](../vardnox/editions/codex.py) |
| 串行、失败和恢复 | 同一数据目录只允许一个 worker。任务执行失败后 worker 退出，失败或中断的任务需人工复核后重新提交。 | 本轮通过预检进程清理、空闲唤醒、SIGTERM，以及 SIGKILL 后旧前台调用退出前阻止重启的测试。主动脱离进程组的后台进程和长时间稳定性待验证。[调度器](../vardnox/core/scheduler.py) · [worker 测试](../tests/test_worker.py) · [预检测试](../tests/test_preflight.py) |
| 安装与首次设置 | 新增 `scripts/install.sh` 统一安装入口和仓库内零依赖构建后端 `_build_backend.py`。`init` 首次创建配置时检测 PATH 上的 `codex` 并记录其绝对路径；未找到时保留 `"codex"` 查找并输出离线指引；`--harness-executable` 可另选本机可执行文件；重复 `init` 保留配置与数据；真实执行默认关闭。 | 本轮在临时 HOME 下以干净 venv 离线安装（Python 3.11.13 / 3.13.12 / 3.15.2），安装后的 `vardnox` 入口在仓库外完成初始化、离线命令、重复安装保留数据，并用本地替身完成一次 worker 执行与落库。`tests/test_install.py`、`tests/test_runtime.py` 覆盖。Linux 未验证。[安装脚本](../scripts/install.sh) · [构建后端](../_build_backend.py) · [初始化](../vardnox/home.py) |
| 数据迁移 | 已有停机复制流程。迁移个人文件和 SQLite，目标机单独配置 Harness。 | 本轮通过本机停机复制测试，覆盖 SQLite 完整性、记录保留和源副本独立性。跨机器迁移、运行中备份待验证。[迁移测试](../tests/test_migration.py) · [迁移步骤](architecture.zh-CN.md#用户数据与迁移) |
| 验证及发布 | 本轮在 macOS arm64 上以 Python 3.11.13、3.13.12、3.15.2 分别运行 **25 项测试通过**，离线端到端冒烟通过。 | 历史记录显示早期骨架用 GPT-6 Luna / low 完成一次真实调用，回复 `VARDNOX_OK` 并落库，worker 耗时 15.25 秒。后续改动（错误分类、等待进程、预检清理、安装与首次设置）已离线验证，**当前版本真实调用仍为 `NOT_TESTED`**。Linux 运行与安装未验证。[阶段审核](review-phase1.zh-CN.md) · [冒烟脚本](../scripts/smoke_codex.py) |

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

`init` 首次运行会检测本机 `codex` 并把绝对路径写入 `[harness].executable`；未安装 Codex 时仍可离线初始化、预览、入队、查询和取消。首次设置可用 `vardnox init --harness-executable /path/to/codex` 另选，之后配置请编辑 `config.toml`。已有配置不会被覆盖。

日常数据默认在 `~/.vardnox`。排查失败任务用 `status ID` 查看 `error`、`error_code` 和 `hint`。若 worker 被强制终止且锁仍占用，先确认旧 Harness 是否仍在运行，保留锁文件。迁移前停止所有写入并确认旧 Harness 已退出，按架构说明复制数据，目标机先保持执行关闭并核对队列与上下文。任务、回复和个人资料明文存储，应限制数据目录及备份的访问权限。[故障排查与数据迁移](architecture.zh-CN.md)

## 4. 后续工作计划

以下为建议顺序，供接手人安排。开发负责人、排期及下一款 Harness 待确定。

| 顺序 | 工作 | 验收条件 |
| --- | --- | --- |
| 1 | 真实调用复验（需用户授权）。用当前提交 `0b4ed88` 运行一次 `python3 scripts/smoke_codex.py --live`。 | 任务显示 `succeeded` 且 SQLite 中的回复为 `VARDNOX_OK`。记录版本、Codex CLI 版本和结果。若失败，记录错误并排查，保留待验证状态。真实冒烟使用临时用户目录及固定测试文本，沿用原生 Codex 设置，可能消耗额度。 |
| 2 | 验证单机常驻，再决定是否加入系统服务。优先验证计划中的空闲、定时唤醒、进程退出与重启。 | 记录实际运行时长与结果。空闲时无模型调用，到期任务按序执行，异常退出后的任务状态可查且没有自动重放。若加入系统服务，一并验证启停和重启行为。 |
| 3 | 基于现有接口验证第二种 Harness，再决定是否实现 `harness list/status/switch`。候选为 DeepSeek、Gemini 和 WorkBuddy。 | 先证明候选支持非交互执行、原生模型设置和可用的分发方式。切换前暂停领取，验证新绑定后才保存，失败保留旧配置，恢复前复核队列。个人数据独立于 Harness 原生会话。 |

安装与首次设置目前只在 macOS 验证，Linux 下的安装脚本与测试待补验。周期任务、Web 或消息入口、浏览器接入及跨会话恢复均未实现，留待按实际需求排序。
