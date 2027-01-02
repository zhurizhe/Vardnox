# 受限开发执行器 · 实现记录（DP01–DP07 全部完成：本地层 + Linux 隔离 + 原生驱动 + 真实免费模型修复）

2027-01-02 · 基线 `cec0c73418c70517077489073d9978b320c40e4c`（main，schema v10 → 本轮 v11） · [设计](dot-development-design.zh-CN.md) · [计划](dot-development-plan.zh-CN.md) · [测试规格](dot-development-tests.zh-CN.md) · [交接](handoff-development-2027-01-02.zh-CN.md)

## 总状态

| 阶段 | 状态 | 说明 |
|---|---|---|
| DP01 核定基线 | 完成 | 干净 detached worktree `/Users/james/.codex/worktrees/a428/Vardnox`（HEAD `cec0c73`）；历史夹具 H1–H3 通过；只读核对仓库开放 Issue（未改）。 |
| DP02 先证实可隔离 | 完成（Linux 实机 `vardnox-test`/yyc） | 独立 uid `vardnox-dev`(994) + bwrap 监督端，隔离/限额/协议探针全部通过，证据 `docs/dot-development-dp02-evidence-2027-01-02.json`。 |
| DP03 管理与队列 | 完成（本地层 + Linux 层复用） | schema v11、双角色队列、开发账本、提交与审批链。 |
| DP04 工作区与可信效果 | 完成（本地层；Linux 上由同一管理端逻辑运行） | 镜像登记、独占 worktree、投影、精确编辑、效果账、封存。 |
| DP05 接入真实执行 | 完成（Linux 实机 + 真实 Kado 免费路由） | 窄工具会话、受控网关（每请求计数、逐次扣账、响应校验）、真实 Codex 原生驱动经真实模型完成一次完整修复与审核（42 次上游请求、91.6 万 tokens）。 |
| DP06 独立审核与回归 | 完成（本地层 + 沙箱复验） | 镜像基线重放、逐字节比对、回执只投一次、拒收与幂等。 |
| DP07 一个真实缺陷（DX27） | **完成（PASS）** | 真实 Kado 免费路由 + 真实 Codex，在隔离沙箱内由模型自行完成任务卡修复；repro/adjacent/target 全退出 0，dot-independent 独立重放逐字节一致并接受，任务 `succeeded`，回执只发一次且未提交/推送/部署。证据 `docs/dot-development-dp07-evidence-2027-01-02.json`。 |

## 一、DP01 基线核定

- 干净 worktree `a428` 取自 `main @ cec0c73`（含管理端、T29 计量、相对定时器），带入设计文档与 `docs/development-fixtures/`；主工作区未改动。
- `python3 -I -B -S docs/development-fixtures/check_history.py` 退出 0：H1 按预期失败（`invalid_rules`），H2 通过，H3 五项全部通过。
- 改动前 `test_dot_*.py` 176/177 通过、29 跳过、1 error（`test_dot_assets` 的 `mkdir(exist_ok)` 经本机沙箱中间层报 `FileExistsError`，与仓库无关，改动后同）；`test_worker_roles`、`test_policy`、`test_migration` 通过。
- v10 已被 `dot_upstream_requests` 占用，本轮使用 **v11**。

## 二、已实现（代码位置）

### schema v11（`vardnox/dot/store.py`、`vardnox/core/state.py`、`vardnox/core/policy.py`）
- 事务内重建 `tasks`（`queue_role` CHECK 加 `development`）与 `dot_upstream_requests`（`role` CHECK 加 `development`，**并同步放宽行级 CHECK 为 `role IN ('research','development')`**——缺少这步会让开发角色的上游请求写库失败；已加回归断言）。
- 新表：`dot_dev_repos/cards/defs/workspaces/blobs/checks/evidence/reviews` 与 `dev_policy_state/days/events`、`dev_model_cooldowns`；`dot_approvals` 增加 `preview_delivery/preview_digest`。
- `Policy('development')` 独立账本（`dev_` 前缀）；开发故障计数不影响 research/chat；日上限为 research+chat+development 共享（v11 起）；`budget.reserve(role=)`。
- 合并/便携：源库含开发记录时 `merge` 与 `portable.transfer(mode='copy')` 明确拒绝 `development_records_unsupported`；`transfer` 接受 v8–v11，`freeze` 接受 v8–v11。

### 任务卡、授权与提交（`vardnox/dot/development.py`、`operations.py`、`approval.py`）
- 严格任务卡校验（未知键/类型/布尔冒充整数/超站限额/未知 check/非基线文件/可写∉可读/`cost_limit≠0`/未登记路由均拒绝）+ 规范化摘要 + `render_card` 完整可读正文（≤3900 字符，超出拒绝）。
- `prepare_card` 绑定 owner/scope/授权引用（分支+来源事件）/完整 commit+tree/工作区与分支。
- `vardnox_development_submit(spec_ref, spec_digest)`：权限 `development`；重验绑定性、仓库登记、有效期，一次消费；需确认时完整卡与禁止项作为 `display_kind=full` 的独立消息送达，确认时校验其送达状态与哈希。

### 队列、租约与审核事务（`vardnox/dot/management.py`）
- 双角色统一领取（优先级/到期/编号）、全局单后台槽、在途/不明保护、各自故障门控互不饿死；开发默认关闭（`[dot.development] enabled = true` 且含 `development` 权限）；过期卡领取前 `blocked/deadline_expired` 并隔离工作区。
- `seal_candidate`（→ `needs_review/candidate_ready`，不计失败）、`review_decision`（唯一审核事务写 `succeeded/failed` 并结算）、`recover` 覆盖开发任务并隔离工作区、`blocked_stop` 阻塞通知。

### 工作区、编辑与封存（`vardnox/dot/development.py`）
- 本地镜像登记（无 remote、完整 commit/tree）；独占 `--no-checkout` worktree；只物化 `read_files` 的普通 blob；清单检测未授权/异常文件；`read/edit/test/report` 窄工具（`edit` 支持 `{start,end,text}` 与 `{old,new}` 精确单次匹配两种形式，越权/越界/重叠/过期摘要一律拒绝）；效果账 `intended → 写 → 校验 → done`；封存拒绝空改动/越界/模式变化/二进制/超限，内容入 `dot_dev_blobs`，清单+diff+命令入 `dot_dev_evidence`。

### 执行编排（`vardnox/dot/development.py`、`background.py`）
- `prepare → reproduce → edit → regression → seal`；基线 repro/adjacent 严格比对预期，不符/超时/信号 → `blocked` 且无编辑、不扣模型尝试；回归失败 `failed/tests_failed`；开发运行自行落到 `blocked/failed/candidate_ready`，不走成功收尾。

### Linux 隔离监督端与受控客户端（DP02）
- `vardnox/dot/dev_supervisor.py`（仅标准库、以独立非 root uid 运行，root 所有 0444 安装）：Unix socket；`SO_PEERCRED` 校验信任端 uid；单活动作业；hello 协议/角色版本校验；作业只含命令 ID、投影字节、检查字节与限额，**不接受任意 argv/shell**。
- 每次作业在新建 `job-<nonce>` 目录写只读投影（0444/0555）并清理；`bwrap --die-with-parent --new-session --unshare-all --cap-drop ALL --proc /dev --tmpfs /tmp` + `--ro-bind /usr`、`/runtime/bin/python3`、`/checks`、`/src`、可写 `/tmp`、`--clearenv` 固定环境；`rlimit` CPU（`cpu × wall_seconds`）、内存、PID、文件大小、`NOFILE 64`、`CORE 0`；超时/断线即杀进程组（SIGTERM → 宽限 → SIGKILL）；输出按 `output_bytes` 截断；`started/heartbeat/exit` 消息带 `job_nonce + seq`；作业结束强制清理只读沙箱（修复过 0555 目录导致 `rmtree` 静默失败、残留 27 个沙箱的问题，复测后为 0）。
- `development.IsolatedRunner`：校验监督端 uid、`runner_uid`/协议/nonce/seq、客户端截止时间；失败返回 `runner_lost/runner_protocol_error/...`。
- 配置：`[dot.development] enabled=true, runner_socket="/run/vardnox-dev/runner.sock", runner_uid=994`；未配置时 `make_runner` 直接抛 `isolation_unavailable`，不降级宿主执行。
- 主机部署（已验证步骤，非生产机 `vardnox-test`/yyc）：`useradd --system vardnox-dev`；root 安装 `/opt/vardnox-dev/supervisor.py` 与 `/etc/vardnox-dev/supervisor.json`（命令表：repro/adjacent/target/probe，`{check}` 占位单检查文件）；`/run/vardnox-dev` 归 `vardnox-dev`；`systemd-run --unit=vardnox-dev-supervisor --uid=994 ...` 启动（临时单元，验证后已停止；重启需重建 `/run/vardnox-dev`）；工作目录 `/var/lib/vardnox-dev/jobs`。

### DP05 原生驱动与受控网关
- `native.open_server` 允许 `development` 角色；`metering.transport(..., max_requests=N)` 增加网关级请求上限（默认不变）；`Ledger` 支持开发角色绑定 `call_attempts(task_id, run_id)`。
- `native_dev_driver`：先核验卡内路由（`billing=free`、证明未过期、且与实际配置路由模型一致，否则阻塞 `route_unapproved/route_proof_expired`）；经 `metering.transport(..., role='development', max_requests=请求上限)` → `native.open_server(..., 'development', owner)` 以只读空 profile 启动真实 Codex；仅传入 `read/edit/test/report` 四个动态工具与最小操作说明（编辑优先用 `{old,new}` 精确单次匹配，说明中写明 target 命令 `Ran 5 tests`+`OK` 即完成并立即 report）；`model_turns` 轮次循环（未编辑且未报告时最多再试一轮）；轮后按 `dot_upstream_requests` 观测用量检查 token 上限（观测缺失记 UNKNOWN、不计零）；`make_driver` 返回驱动闭包（曾误把执行结果当可调用对象导致真实运行尾段 `TypeError`，已修并加回归测试）。
- 可观测性：窄工具调用轨迹（工具名/结果/拒绝码）随失败原因写入任务 result（最多 60 条摘要）；意外异常写入私有 `dot-dev/errors.log` 供运维排查，不进入聊天。
- 站点上限（`SITE_LIMITS`）：每轮请求 160、tokens 600 万（真实模型一次修复实际消耗 42 请求 / 915,268 tokens，含上下文重发；卡费用上限仍为 0）。

### DP06 独立审核与回执
- 重放：镜像基线与 diff 的规范化摘要 → 重新计算并核对候选摘要 → 严格进程内补丁应用（不调用外部 patch）→ 与存储 blob 逐字节比对 → 全新沙箱重跑固定命令 → 比对候选预期；审核者身份、明确拒收、明确接受但重放失败（`replay_failed`）均不可绕过；重复同一候选决定幂等且不重发回执；回执含基线、改动、测试、影响与未完成项（提交/推送/部署均未执行）与提交建议。

### 查询与回归
- `tools.py` 任务详情补充开发定义/工作区/证据/审核；`status` 增加 `development_enabled/development_blockers`；`test_dot_*` 同步 schema 版本 10→11 断言（三处，未删断言）。

## 三、验证记录

### 本地离线层（macOS，2027-01-02）
- `tests/test_dot_development.py` **25 项全部通过**：新增生产 `make_driver` 返回可调用闭包的回归；其余覆盖全链路（卡→提交→领取→基线→替身模型读写改测→回归→封存→独立审核→单次回执）；隔离缺失拒跑；基线不符阻塞且无编辑/无扣费；编辑越权与 `{old,new}` 精确匹配；夹带文件中止、证据篡改、身份不符、拒收终态、重复审核幂等；卡绑定性/过期/单次消费/审批完整预览；开关默认关闭、队列仲裁、门控隔离、跨 scope 与未授权访问、仓库登记不一致；路由证明/网关限额/错模型/重定向/缺用量；恢复隔离工作区；v10→v11 升级（含 `dot_upstream_requests` 开发角色写入断言）；合并/便携拒绝；开发账本独立并计入共享上限。
- `test_dot_*.py` **201 项**：200 通过、29 跳过、1 error（`test_dot_assets` 同一环境问题）；`test_worker_roles` 6/6、`test_policy` 26/26、`test_migration` 2/2 通过。

### Linux 实机层（DP02，`vardnox-test`/yyc）
`scripts/validate_dev_isolation_linux.py` 全部断言通过（证据 `docs/dot-development-dp02-evidence-2027-01-02.json`）：
- 隔离探针：DNS、IPv4、IPv6、宿主回环、Unix 监督 socket、读宿主 canary 文件、列 `/home` 全部被拒；`/src` 写入/新建被拒（PermissionError/OSError）；`/tmp` 可写；`/proc/1` 为沙箱自身 bwrap；`runner=isolated_bwrap, isolated=true`。
- 资源：墙钟超时（含忽略 SIGTERM 的孙进程）2.06s 内杀停，`closed=true`，宿主无残留 PID；输出截断至 65536 字节；CPU 限额（`cpu=1, wall=3`）3.5s 以 137 结束（墙钟未到）；内存 128MiB 触发 `MemoryError`；PID 上限 32 触发 `BlockingIOError`；文件大小 8MiB 触发 `OSError`（FSIZE）。
- 协议与身份：监督端 uid=994 与客户端校验一致；错误协议拒绝；未知命令 ID `unknown_command`；作业运行中第二连接 `busy`；信任端断开后监督端自行杀停（无残留、状态恢复可用）；其他系统用户（`vardnox-chat` 1001）连接被 `forbidden`；全部运行后沙箱目录残留 0。
- 局限：此层只证明监督端与沙箱；bwrap 内未做 seccomp 级系统调用过滤（使用内核命名空间 + rlimit）。

### DP05 原生驱动（Linux 实机，真实 Codex 0.180.0）
- 真实运行 `scripts/run_dx27_live.py`（隔离 home `~/.local/state/vardnox-dev-exec-20270102/home`，schema v11，卡批准唯一免费路由 `kado`）：第一次因误用旧的 401 密钥失败（详见下）；换用前次验收实际使用的有效密钥后，Codex 经受控网关把上游请求写入 `dot_upstream_requests`（先修复了行级 CHECK 未含 `development` 的缺陷），模型在只读空 profile 内通过四个窄工具读取 `publish.py`、编辑并运行沙箱测试。
- 过程中暴露并修复的真实问题：`dot_upstream_requests` 行级 CHECK；`make_driver` 返回值被当闭包调用的 `TypeError`（新增回归测试）；监督端只读沙箱目录 0555 导致清理失败的残留；失败时缺少调用轨迹。

### DP07（DX27）— PASS，真实免费模型修复
- 密钥教训：主机 `~/.profile` 的 `KADO_API_KEY` 是 12-26 的旧密钥（401）；前次验收（`vardnox-dot-final-20270101/worker.env`、`runtime.env`）所用的新密钥有效（HTTP 200，额度充足）。本轮实际使用该有效密钥，未修改 `.profile`。
- 运行结果（证据 `docs/dot-development-dp07-evidence-2027-01-02.json`）：卡 `dv-d176407b2f65`、运行号 1；基线提交 `3dc4e3b5…`、树 `fd99d41c…`；模型 42 次上游请求（输入 909,851 / 输出 6,417 tokens，全部 `usage_known`）、耗时 166.8s；仅改 `vardnox/core/publish.py`（+80 行 diff 行数，新文件 49,797 字节，sha256 `54773fe7…`）：新增 `body_max_bytes`/`title_max_bytes` 规则与未知键、缺正文计数返回 `unverified`、非法上限拒绝、快照含 `body_bytes/body_chars`；未触碰测试文件、其他文件或环境；
- 封存后 `dot-independent` 独立重放：从镜像基线重取文件、进程内严格补丁重放与存储 blob 逐字节一致，三命令 repro/adjacent/target 全部退出 0（target 输出 `Ran 5 tests`+`OK`），决定 `accepted`，任务 `succeeded`，回执一次，明确未提交/推送/部署。
- 备注：为让真实模型完成一轮自主修复，测试卡预算设为 120 请求 / 500 万 tokens（实际用 42 / 915,268），`model_turns=3`；多轮实验（3 次失败运行）的尝试记录见 git 历史与本记录前版，均未以手工补丁代替。

## 四、仍然存在的缺口（诚实清单）

| 项 | 状态 | 说明 |
|---|---|---|
| DX27 真实免费模型修复 | PASS（Linux 实机真实 Kado 免费路由） | 见上；单样本只证明该流程，不推断普遍修复成功率。 |
| DX14/DX15/DX16 原生实联（429/限流/冷却/跨日结算/多请求） | 部分 | 真实多请求计量已观察（42 请求、全部 usage_known，成功 200）；路由证明/网关请求上限/响应校验/缺用量有离线测试。429 冷却、跨日结算、流中断后的保守占用未做专项实联（真实运行中见过一次上游 `incomplete` 流，归类为失败且未自动重试）。 |
| 任务卡内 `rules` 逐次读取校验（规则原文哈希比对） | 设计未落地到运行时 | 卡内带三份规则版本与 SHA-256，但本实现未从批准原文重新读取校验（原文按设计保存在项目外，未提供路径）；当前靠卡摘要绑定 + 卡不可变保证。 |
| seccomp/系统调用过滤 | 未实现 | 隔离基于 bwrap 命名空间 + `--cap-drop ALL` + rlimit；未加 seccomp 白名单。 |
| 开发卡 `export_files` 为空时模型不可读源码 | 已按设计执行 | 默认空 = 不发源码；DX27 卡显式授权 `publish.py`。 |
| `model_turns` 语义 | 已实现为同一尝试内最多 N 个原生轮次 | 每轮为独立临时线程；未做跨轮 checkpoint 恢复。 |
| 并发领取竞争 | 本地层按 SQLite 事务验证 | Linux 未做双进程竞争实测（单 worker 设计保证单领取者）。 |
| 人工对账工具（`intended` 效果核对） | 未实现 | 设计规定仅管理端专门操作；当前中断即 `needs_review` + 隔离工作区。 |
| 监督端开机自启 | 未配置 | 主机上以临时 systemd 单元验证，验证后已停止；长期运行需安装固定单元并在启动脚本中准备 `/run/vardnox-dev`。 |
