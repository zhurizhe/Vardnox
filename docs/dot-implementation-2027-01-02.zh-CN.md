# Vardnox 实施记录 · 统一任务管理与执行隔离（08–14）

2027-01-02 · 基线 `c3f1265` + 工作区实现 · [需求](dot-product.zh-CN.md) · [设计](dot-design.zh-CN.md) · [计划](dot-plan.zh-CN.md) · [用例](dot-tests.zh-CN.md)

本记录对应 4 份文档的 D11–D16。**已完成代码、离线验证、Linux 实机补测、真实 Codex/Slack 私信/Kado 免费路由实联，以及真实 Linux OS 身份隔离（管理端独立进程 + chat/research 独立系统用户 + 受限文件视图）；生产迁移和切换未执行。**

## 1. 结构升级

- SQLite `user_version` 8 → 9（`vardnox/dot/store.py::migrate_v9`）：旧 V8 库可写打开时自动升级，V7 仍须 `dot_migrate=True`。
- 新增：`dot_runs`（每次领取独立编号、租约代次与到期、进度、检查点、终态；每任务至多一个活动运行的部分唯一索引）、`dot_effects`（业务键幂等效果账）、`dot_grants`（按主体的 view/read_result/manage 授权）、`dot_external_jobs`/`dot_external_job_state`/`dot_external_job_ops`、`dot_source_map`/`dot_ledger_import`、`dot_read_audit`。
- 扩展：`dot_task_meta` 增加 `priority`、`pause_requested`、`paused_from`；`dot_schedule_meta` 增加 `priority`；`dot_job_runs`、`call_attempts` 增加 `run_id`。

## 2. 按阶段的实际改动

| 阶段 | 实现 | 主要文件 |
|---|---|---|
| 08 收拢访问权限 | 研究角色连接以 `State(home, restricted=True)` 打开为 `PRAGMA query_only=1`，无法直接写库；领取、租约续期、进度、检查点、效果登记、暂停/取消确认、终态、恢复与脚本写入全部经 `Management` 短事务并校验任务号/运行号/租约代次/有效期。研究 Context 仍拒绝任务、排期、收据等管理工具；`materialize` 也由管理端代执行。 | `dot/management.py`、`dot/background.py`、`dot/scripts.py`、`core/state.py`、`dot/worker.py` |
| 09 统一授权查询 | 新增 `dot/access.py`：线程域只看本域对象，授权管理私信（`main` + 私信渠道）按同一绑定跨线程/渠道查看管理；显式授权分开 view/read_result/manage。`vardnox_tasks/schedules/runs/deliveries/receipts` 改为稳定游标分页、先按完整授权集合过滤再分页；精确编号可在全部授权集合直查（修复排期先截 20 条再匹配的缺陷）；任务详情附运行、历史计划/版本、投递与用量；新增 `vardnox_usage`，无上游明细标 `UNKNOWN`，纯脚本无调用报零。读操作写轻量审计且不改变排期/领取/审批。 | `dot/access.py`、`dot/tools.py` |
| 10 领取和恢复 | `Management.claim` 按「到期且获准 → 优先级高/普通/低 → 到期时间 → 编号」领取，不提前、不抢占；租约按管理端时钟续期，过期/换代的迟到写入被拒绝，过期不自动重跑也不交给第二个执行者；`recover` 只重新排队可证未启动的领取，其余隔离为 `needs_review` 并单列效果待核对。研究失败门控按角色隔离，聊天可用性不受研究连续失败影响；共享 UTC 日上限仍在两个角色账本之间统一计算，聊天与研究分别记账。 | `dot/management.py`、`dot/budget.py`、`core/policy.py` |
| 11 聊天管理闭环 | `vardnox_task_submit` 支持优先级；`vardnox_task_update` 扩展原位 `modify`（任务文本/到期/优先级/通知/引用）、`priority`、`supplement`、`cancel`；修改定义或到期会作废未消费审批。暂停：未领取立即禁止领取；运行中先记 `pause_requested`，执行端保存检查点并确认停止后才置 `paused`，无可靠检查点进 `needs_review`；恢复保留原编号，复用暂停运行并递增租约代次，新增模型尝试按运行/尝试号记账。排期支持默认优先级，例外接口新增 `local_due`（按规则时区由程序解析原窗口，返回原/新本地时间）；夏令时缺失时刻不再抹掉已到期的有效窗口，先落有效窗口再单独暂停并记录 `nonexistent_local_time`，恢复时跳过不存在时刻、不擅改时间。 | `dot/operations.py`、`dot/calendar.py` |
| 12 独立作业接入 | 受信配置 `[dot] external_jobs` 登记稳定作业键、主机、范围、固定 unit、负责人与允许动作；校验非法条目、未登记 unit、未知动作一律拒绝。`vardnox_jobs` 只读观察定时器/服务状态、下次触发、运行与退出结果，查询失败回退上次观察并标 `stale`/`unavailable`。`vardnox_job_action` 仅允许 `pause_future`/`resume_future`/`stop_current` 白名单，执行前持久登记、执行后读回判定 `applied`/`failed`/`unconfirmed`，同键重送复用原回执，超时记 `unconfirmed` 不报成功，不接受任意 unit、命令或路径。 | `dot/jobs.py`、`dot/operations.py` |
| 13 隔离迁移演练 | 新增 `dot/merge.py`（`python -m vardnox.dot.merge`）：从已停止 home、共享 `[task_queue]` home 或 SQLite 快照只读取一致快照导入隔离 V9 home；同一内容跨来源只导一次，同来源分叉版本列为冲突且不覆盖，独立来源同号分配新号并重写关联；旧审批记 `expired`、待发/发送中投递记 `unconfirmed`、未终态任务 `needs_review`、排期停用暂停，历史表加只读触发器。额度按来源记 `dot_ledger_import` 并取每日最大值而非相加。重复导入幂等；支持增量合并到未执行且未冻结的合并 home。`rollback_merge` 无新增变更时冻结合并 home 并确认原来源仍为唯一写入方；有增量时保留全部新增对象与额度、冻结目标为只读并列增量，不覆盖外部事实。 | `dot/merge.py`、`dot/portable.py` |
| 14 候选验收 | 离线测试覆盖新增链路，见第 3 节；原生/实联/实机与生产切换未执行。 | `tests/test_dot_management.py` 等 |

## 3. 验证证据（2027-01-02，macOS，Python 3.13.12）

- 新增 `tests/test_dot_executors.py`：**4 项通过**，覆盖远端 chat 工具回调在可信进程执行、research 进度与租约、无执行器/错误 uid/错误角色失败闭合、执行器丢失不报成功；本地 dot 定向 `test_dot_executors + test_dot_management` 共 21 项通过。
- 新增 `tests/test_dot_management.py`：**17 项全部通过**，覆盖：
  - 受限研究连接直写被 SQLite 拒绝、经管理端完成领取/进度/终态；迟到租约代次与过期租约被拒；效果键幂等与冲突。
  - 优先级领取顺序、不提前领取、原位修改/优先级/暂停/恢复/取消与版本冲突；运行中暂停需检查点，缺失检查点进入 `needs_review`；恢复沿用编号与检查点、新增占用尝试。
  - 跨线程/跨渠道管理查询的分页与最旧编号直查、其他身份不可见、排期精确编号突破首页、纯脚本用量报零且模型任务上游 `UNKNOWN`。
  - `local_due` 定位上海时区原窗口（1 月 2/3/4 日 UTC 02/03/02 触发各一次）；纽约 02:30 DST 样本保留 3 月 9 日有效窗口并记录缺失时刻，恢复后下一次为 3 月 11 日 06:30 UTC。
  - 作业登记/可见性/只读观察/降级、白名单动作、幂等重送、版本冲突、越权与超时未确认。
  - V7 主源 + 重叠快照 + 独立 V9 源合并：共同记录一次、同号独立保留、冲突列出不覆盖、重复导入幂等、额度不相加、导入记录只读；无增量回退与有增量冻结保留。
- Dot 相关离线套件 `python3 -m unittest discover -s tests -p "test_dot_*.py"`：152 项，**4 失败 1 错误 28 跳过**，失败/错误全部为 `test_dot_worker` 子进程缺少已安装包（`No module named vardnox`），与改动前基线一致；其余通过（跳过项为可选 Slack/原生条件）。
- 全量 `python3 -m unittest discover -s tests`：584 项，**4 失败 1 错误 53 跳过**，同样仅上述 5 项环境失败；`test_schedule`、`test_worker_roles`、`test_migration`、`test_policy`、`test_service`、`test_worker` 均通过。
- 为适配新架构更新的既有测试：`test_dot_session` 的 schema 版本与聊天账本计数、`test_dot_background` 的研究失败不再阻断聊天的门控期望及管理私信可见性、`test_dot_portable` 的目标版本 9 与迁移列投影比较。

### 3.1 Linux 实机补测（vardnox-test，Ubuntu 24.04，Python 3.12.3，2027-01-02）

- 同步源码到 `/home/vardnox/vardnox-testrun-20270102`，建独立 venv 安装包后运行全量 `unittest discover -s tests`：**584 项 OK，34 跳过**（跳过为可选 Slack 依赖与需真实 Codex 的条件项）；`test_dot_worker` 的 5 项子进程环境失败在安装包后消失。加入 `tests/test_dot_executors.py` 4 项离线协议测试并装齐 Slack 依赖后，最新 Linux 全量复跑 **588 项 OK，19 跳过**。
- 安装 `bubblewrap 0.9.0` 后 `test_dot_scripts` **22 项全部通过**（含真实 bwrap 隔离、越界读取/子进程/网络拒绝、超时清理），`test_dot_management test_dot_scripts` 39 项 OK。
- 真实 `systemd --user` 作业验证（临时单元 `vardnox-jobtest.timer/.service`、`vardnox-jobtest-sleep.service`，验证后已停用删除，未触碰既有 `vardnox-delegation-*`/`vardnox-slack-*` 测试服务）：
  - `vardnox_jobs` 经注册表与工具路径实测读到 timer `ActiveState=active`、`NextElapseUSecRealtime="Sat 2027-01-02 23:59:00 CST"`，service `ActiveState=active`、`MainPID` 与 `ExecMainStatus=0`。
  - `vardnox_job_action pause_future` → 真实 `systemctl --user stop` 后读回 `inactive`、回执 `applied`/`changed=True`；同调用重送返回同一回执未二次执行；`resume_future` 读回 `active` 且下次触发存在；`stop_current` 读回 `inactive`、`MainPID` 清空；只读作业（actions 为空）返回 `action_not_allowed` 且零调用。
- 仍未补测：真实 Codex、Slack 私信与模型实联；真实 systemd 重启/迁移窗口；真实进程身份隔离。

### 3.2 真实 Codex + Slack 私信 + 模型实联（vardnox-test，2027-01-02 11:16–11:23 CST）

隔离 home：`/home/vardnox/.local/state/vardnox-dot-impl-20270102/home`（新代码 venv 安装，独立 Slack 测试应用 `A0D0XJ03729` 私信 `D0D1X8GUV5W`，真实 Codex 0.180.0 + Kado 免费路由；执行期间临时停用同应用 `vardnox-delegation-bridge.service`，结束后已恢复，临时 systemd 单元已删除，日志保存在该目录 `out/live-services.log`）。

- **CLI 真实模型/Codex**：基础对话回复“通了”；真实模型调用 `vardnox_task_submit` 创建高优先级任务 #1，research worker 以受限连接（`query_only` + 管理端）真实执行，`tasks.result=42`（6×7 独立核对一致），`dot_runs` 记录 `lease_gen=1`、`native_thread`、`closed=1`、`status=succeeded`，`call_attempts` 1 条。
- **真实模型任务管理**：模型先对已完成任务 #1 的 `modify` 正确拒绝（`task_not_editable`，未改任何状态）；新建任务 #2 后连续完成 `modify`（文本/优先级/到期）→`pause`→`resume`→`cancel`，版本 1→2→3→4→5，库内终态 `cancelled`、`cancel_requested=1`、`priority=high`、`due=1893460000`，与四个回执逐项一致。
- **真实模型排期例外**：模型创建上海时区每日 10:00 排期 #1（`start_after=1893456000`），以 `local_due=2030-01-03T10:00:00` 改到 `2030-01-03T11:00:00`；库内例外 `original_due=2030-01-03T10:00+08`、`due=1893639600`（`2030-01-03T03:00Z`），与回执一致。
- **真实 Slack 私信**（用户账号 `U0CRRSG0080` 实际发送，桥与 worker 为真实进程）：
  - 事件 `Ev0D1HRZQNMC` 文本“状态”：离线控制路径，零模型、`status=control`，回复经真实 Slack 发送成功（`deliveries.id=10`，`state=sent`，`remote_ts=1798860118.590349`，原线程）。
  - 事件 `Ev0D1PG89PKN` 自然语言要求创建高优先级任务：模型创建任务 #3（`SLACK-LIVE-734`，`priority=high`），回执、后台进度、模型回复与真实终态依次投递到原私信线程并全部 `sent`：`deliveries.id=11` queued（`remote_ts=1798860151.628629`）→ `12` running（`…153.408059`）→ `13` 模型回复（`…155.118689`）→ `14` succeeded（`…156.847399`，正文 `任务 #3 · succeeded\n56`）。research worker 真实执行任务 #3 得 `56`（7×8 核对一致），`dot_runs.id=2` `status=succeeded`、`lease_gen=1`、`closed=1`，`call_attempts` 与 `dot_attempts` 分账各就各位。
- 观察到的行为：`vardnox_status` 离线回复较长时 `display_kind=partial`（>4000 字符截短标记），完整内容未外发；Slack 投递顺序满足已接收→进展→终态，模型回复与后台进展可交错。

### 3.3 真实 OS 身份隔离（vardnox-test，Linux，2027-01-02）

实现方式（`vardnox/dot/executors.py`，配置 `[dot.executors]`）：

```toml
[dot.executors]
enabled = true
chat_socket = "/tmp/vardnox-iso/chat.sock"
research_socket = "/tmp/vardnox-iso/research.sock"
chat_user = "vardnox-chat"
research_user = "vardnox-research"
```

- **独立进程与不同系统用户**：可信管理进程（`vardnox work --execute`，uid 1000 `vardnox`）独占 SQLite、配置、凭据、outbox 与 systemd 作业适配器，并在两个 Unix 套接字上提供服务。聊天执行进程（`vardnox exec --role chat ...`）以 `vardnox-chat`（uid 1001）运行，研究执行进程（`vardnox exec --role research ...`）以 `vardnox-research`（uid 1002）运行；二者只持有自己的私有 state 目录，不含配置、数据库或凭据，也不读取对方状态。会话/后台编排、工具分发与所有数据库读写留在可信进程；执行进程只运行 Codex/脚本沙箱并经套接字回调工具、控制与检查点。
- **对端身份核验与角色绑定**：服务端用 `SO_PEERCRED` 取对端 uid，必须与该套接字配置的用户一致且 hello 声明的角色匹配，否则拒绝（`forbidden`）；同一角色只允许一个活动连接，新连接不能顶替（`role_in_use`）；执行进程断线后空闲等待可被检测并释放角色槽。工具调用在可信进程内以绑定身份执行，执行进程无法自报 owner/角色/审批或传 SQL。
- **凭据与文件视图**：模型凭据由管理端在派发任务时经套接字传入，仅在该次运行期间进入执行进程环境，空闲时执行进程环境中无 `VARDNOX_DOT_KEY`/`KADO_API_KEY`/Slack 令牌（实测 0 行）；Codex 与脚本仍在 bwrap 内只读受限视图运行，路径仅绑定自身 profile/work/tmp，代码产物保存到执行用户私有目录。脚本产物回传后由可信端校验 sha256 落盘，供查询读取。
- **失败闭合**：执行进程未连接时任务/消息失败（`executor_unavailable`），不退回本机执行；执行进程中途退出或断开时运行转入 `needs_review`，不重试未确认效果；执行器配置无效、角色用户相同、套接字路径非法均在启动时拒绝。

实机证据（隔离 home `/home/vardnox/.local/state/vardnox-dot-iso-20270102/home`，控制与执行分别由 systemd-run 以 `vardnox` / `vardnox-chat` / `vardnox-research` 启动，证据库快照 `out/iso-state-snapshot.sqlite3`）：

- 进程身份：管理进程 uid 1000，chat 执行进程 uid 1001，research 执行进程 uid 1002；Codex 与脚本 bwrap 进程分别以 1001/1002 运行，执行器 profile 均在各自 `/home/vardnox-{chat,research}/state/dot-native/...`（`drwx------` 归各自用户），可信 home 不生成 `dot-native`。
- 权限拒绝（实际以 `vardnox-chat`、`vardnox-research` 身份检查）：读可信数据库、WAL、`config.toml`、`worker.env`、可信 home 列表、对方 role 的 state 全部拒绝；`vardnox-research` 连接 chat 套接字并声称 chat 角色被拒（`executor rejected: forbidden`）；空闲执行器进程环境中凭据相关环境变量为 0。
- 真实对话经远端 chat 执行器（uid 1001）+ 真实 Codex/Kado 完成，回复“隔离通了”；停掉 chat 执行器后再以新执行器重连成功，消息 10 回复“重连了”，证明角色槽释放与重连可用。
- 真实模型经远端 chat 执行器调用 `vardnox_task_submit` 创建任务 #1，后台 daemon 经远端 research 执行器（uid 1002）真实执行 `9*8`，任务 `succeeded`、`result=72`，`dot_runs.lease_gen=1/closed=1`。
- 脚本任务经远端 research 执行器运行：`vardnox-script-save/test` 后提交 `execution_mode=script` 任务 #2/#3，`dot_script_runs` 均为 `succeeded`，运行中实际进程为 uid 1002 的 bwrap；产物/收据与校验一致。
- 首次联调暴露并修复两处问题：`SO_PEERCRED` 结构取值偏移错误导致 uid 误判（改为 `struct.unpack('3i')` 取 uid）；执行器空闲等待期间对端退出未释放角色槽（增加套接字可读/EOF 探测与连接所有权保护）。

## 4. 未验证与限制（单列，不得视为已验收）

- **操作系统级身份隔离（T34 原生部分）**：已在 Linux 实测可信管理进程 + chat/research 两个独立系统用户进程 + 受限文件视图（见 3.3），执行用户无数据库/配置/凭据/对方状态访问权。限制：仅覆盖 `work` 可信守护进程 + `exec` 执行器模式；`ask`/`work --role` 分角色独立进程模式不在此隔离路径内（启用 `[dot.executors]` 时 `work --role` 拒绝启动，`ask` 会因无执行器失败闭合）；Slack 桥与可信 CLI 仍以管理端用户运行；socket 目录放在 `/tmp` 仅用于隔离测试，生产应使用受控目录并依赖 `SO_PEERCRED` 校验；Windows 不支持（仅 Linux/macOS 本地测试协议）。
- **Linux systemd 实机（T39、T40）**：基本观察、白名单动作、读回与重送已在 `systemd --user` 实机验证（见 3.1）；**重启/掉电后状态、超时与并发迁移窗口、系统级 `system` 范围与最小权限助手仍 NOT_TESTED**。
- **原生与实联（T27/T28/T30/T31/T32 等原生/实联部分）**：已用真实 Codex、真实 Slack 私信与 Kado 免费路由实联上述子集（3.2）；未逐一实联 T27 大量分页、T28 历史长结果、T31 运行中暂停检查点、T36 强停与 T37 各时点重启等场景，其余仍为 `NOT_TESTED`。
- **生产迁移与切换（T41/T42 生产部分）**：只在隔离副本演练离线合并/冻结/回退；增量回退不做反向写回，仅保留目标只读与增量清单；`portable copy` 未改为接管脚本，生产库未触碰。
- **多模型与供应商计量**：V10 增加原生 Responses 逐 HTTP 请求证据账本，区分本地尝试和观察到的供应商用量；缺失或中断用量不推测，供应商实际余额/账单仍为 `UNKNOWN`，可选路由未启用。
- 旧 V7 `delegation_rules` 导入后在合并 home 中以本地 owner 标记只读可见；未完成的跨库计划/步骤映射只覆盖已存在表与列的明示引用，未识别的自定义表原样留在来源库。

## 5. 逐请求计量与系统定时器补丁

- V9 → V10：只增加 `dot_upstream_requests` 及索引；保留原本地尝试账本，不回填未知历史请求。独立部署前备份并停止旧写者；旧版本不能打开 V10 执行。
- 可信管理端为每次本地尝试创建一个带随机凭据、固定上游和固定模型的回环 Responses 入口；请求前写入意图，终态流事件写入请求回执，缺失/中断/HTTP 错误保留明确状态。执行端只接触本轮回环凭据，不再接触实际供应商密钥。账本仅存模型、时间、作用域、HTTP 状态、响应 ID 和用量数字，不存请求正文/输出/请求头。
- `vardnox_usage` 同时展示本地保留次数、原生 HTTP 请求数、已知/未知用量请求数和已知用量合计；合计不是实际计费或余额，不能据此推算未知 token。
- 系统定时器读回同时保存 realtime 和 monotonic 字段，显示对应时钟类型；单调时钟数据是自启动起的时间，不是剩余秒数或墙钟时间。
- 本次不改变线上部署、供应商额度策略或真实迁移；实际供应商计费以及最小权限助手仍须单独实测。
