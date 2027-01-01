# Vardnox Dot 最终候选验收记录 · 2027-01-01

2027-01-01 · 基线 `c4482fc` + 未提交工作区 · [需求](dot-product.zh-CN.md) · [设计](dot-design.zh-CN.md) · [计划](dot-plan.zh-CN.md) · [用例](dot-tests.zh-CN.md) · [交接](handoff-2027-01-01.zh-CN.md)

本记录是最终候选的验收结果，补充而不覆盖各阶段历史记录。它不改变需求或线上配置；**生产仍为 v7 旧版，未切换、未迁移、未部署**。

## 1. 冻结候选

| 项 | 值 |
|---|---|
| 源码 | 仓库 HEAD `c4482fc` + 工作区改动（15 个修改文件、37 个未跟踪文件，含 `vardnox/dot/`、`editions/app_server.py`、`slack_legacy.py`、测试与文档） |
| 构建 | `_build_backend.build_wheel(..., config_settings={"edition": "dot"})`，纯 Python，无构建依赖 |
| wheel | `vardnox-0.1.0.dev0-py3-none-any.whl`，106,474 字节 |
| wheel SHA-256 | `005a1f0420d80901d9094d7bda57c4333d9259c7ea8429a0e103eb3a58f5c54d` |
| 内容摘要（逐条目 sha256 归并） | `e74b4fe607b137482d0dee9a15fc966c4bd30f23826b5471ec8cdb531934d52f`（macOS 构建与 Linux 重建一致） |
| 冻结清单 | `build/dot-candidate-2027-01-01/manifest.json`、`candidate.patch`（本地构建目录，已被 .gitignore 忽略） |
| 候选内容 | 仅 `vardnox/dot/*`、精简 core、`home.py`、`slack.py`、`editions/app_server.py`；不含旧 planner、委派、浏览器、直连传输、`slack_legacy`、`core/scheduler` |

候选共冻结三次：rev1 为交接时的原始状态；rev2 加入工具错误码透传与记忆版本提示；rev3 补充确认型记忆的逐字证据提示与排期例外说明。**下文第 3 节回归对应 rev3；第 5 节实联轮次按时间标注候选版本（inbox 1–16 为 rev1，17–19 为 rev2，20–22 为 rev3；rev1→rev2 与 rev2→rev3 只涉及错误码透传与工具描述文字，未改业务逻辑）。** 冻结后仅更新 README 与 docs，代码/测试哈希未变（见 `manifest.json` 的 `post_freeze`）。

## 2. 验证环境

- **macOS 开发机**：Python 3.13.12，仅本地测试与构建；未连接生产。
- **Linux 隔离验收机** `vardnox-test`：x86_64，Python 3.12.3，Codex CLI 0.180.0，bwrap 0.9.0，slack-sdk 3.53.0，websocket-client 1.9.2；隔离 home `~/.local/state/vardnox-dot-final-20270101/home`；独立 venv 安装冻结 wheel；仅使用已获准的免费路由（`[dot] model="kado" base_url="https://api.kado.so/v1" billing="free"`）与隔离测试 Slack 应用（`A0D0XJ03729` / `T0CR17405K6` / `U0CRRSG0080`）。
- 实联期间临时停用原 delegation 测试桥、结束后恢复；不触碰生产 112 或生产数据库。

## 3. 回归结果

| 范围 | 命令 / 环境 | 结果 |
|---|---|---|
| Linux 全量（rev3，源码树，venv Python 含 Slack 依赖） | `python -B -m unittest discover -s src/tests -v`，`VARDNOX_TEST_CODEX` 指向真实 Codex，bwrap 在 PATH | **557 项，485.100 秒，OK，0 跳过** |
| Linux 全量（rev1，系统 Python 无 Slack 依赖） | 同上，系统 python3 | 555 项，477.760 秒，OK（15 跳过：Slack 可选依赖） |
| Linux 被跳过的 15 项（rev1，venv Python） | `test_acceptance_approval test_acceptance_web test_slack` | 66 项，16.920 秒，OK |
| Linux 已安装 wheel 的 Dot 相关测试（rev1） | `test_dot_session test_dot_assets test_dot_schedule test_dot_background test_dot_portable` | 86 项，5.300 秒，OK |
| Linux 原生/脚本/安装/角色/审批（rev1） | `test_dot_native test_dot_scripts test_dot_wheel test_dot_worker test_dot_approval` | 37 项，6.530 秒，OK |
| Linux 修复后复测（rev3） | `test_dot_native.ToolErrorRelayTests test_dot_assets test_dot_session test_dot_schedule` | 57 项，2.909 秒，OK |
| macOS 全量（rev1） | `python3 -B -m unittest discover -s tests` | 555 项，213.409 秒，1 项失败：`test_policy.ProcessPolicyTests.test_limit_lowered_while_final_transaction_waits_for_writer` 本地进程握手超时；单独重跑及整模块 26/26 通过，Linux 全量通过，判定为负载下的环境抖动 |
| macOS 定向（rev2/rev3） | 新增 `ToolErrorRelayTests` 与 Dot 相关模块 | 60 项（2 项原生跳过）/ 39 项 OK；日志见 `build/dot-candidate-2027-01-01/logs/`（本地构建目录，未提交） |

日志留存：Linux 隔离目录 `out/` 保留 `full-final.log`（rev3 全量 557）、`full-src.log` / `full-verbose.log`（rev1 全量 555）、`dot-extra.log`（37）、`slack-extra.log`（66）。86 项与 57 项为本轮终端输出，未单独落盘（测试方法数可复算：18+16+21+22+9=86；2+16+18+21=57）。

## 4. A/B 修复复测

- **A · 提交后中断只报告已生效事实且不重放**：`test_dot_session.test_model_failure_after_commit_reports_actual_effect_no_replay` 通过；实联中两次 `process_exit`（inbox 4、6）的失败回复均为“本轮未完成（process_exit）。没有改用旧入口执行。”，`dot_operations`/`tasks`/`schedules` 为 0，未发生重放。
- **B · 排期/任务只携带已授权的命名引用**：`test_dot_assets.test_scheduled_work_inherits_only_named_references_across_retiming` 通过；实联排期 #1 的 `dot_schedule_meta.asset_refs = {"data": ["ledger"]}`，创建与两次原位修改后保持；后台任务 #1 的 `dot_task_meta.asset_refs = {"data": ["ledger"]}`；陌生/未授权引用拒绝由测试覆盖。

## 5. 真实实联样本（2027-01-01 11:55–15:40 北京时间）

隔离 home 数据库只读快照：`dot_inbox` 22 条（15 completed / 3 control / 4 failed），`dot_attempts` 19 次（日上限 30），`deliveries` 25 条全部 `sent`，`dot_operations` 6，排期 1 条（含 1 条例外），任务 1 条，记忆 1 条，脚本版本 1 / 运行 2。候选版本：inbox 1–16 为 rev1，17–19 为 rev2，20–22 为 rev3。

| 轮次 | 输入要点 | 实际效果（独立核对） |
|---|---|---|
| 1、2 | 首次发送的讨论与创建排期 | `missing_credential` 失败。原因：验收 worker 单元只配了 `KADO_API_KEY`，Dot 路由读取 `VARDNOX_DOT_KEY`。修正后本地 `ask` 自检返回“正常”；无业务记录，未回退旧入口。属验收配置失误，非候选缺陷。 |
| 4、6 | 讨论句重发 | `process_exit` 失败。Codex 会话日志：`Response content blocked by label 'Jailbreak'`（Kado 上游内容过滤误判）。同文本本地入口复测成功且 0 写入；第三次重发成功（inbox 7）。 |
| 7 | “先只讨论…每天九点核对 ledger 未付合计…” | 模型先追问“结果变化”的口径；`dot_operations`、`tasks`、`schedules` 均为 0（讨论不写入）。 |
| 8 | “请实际创建排期…” | `vardnox_schedule_create` 建排期 #1（09:00，`asset_refs={"data":["ledger"]}`），`schedule_update` 设 `notify=changes`，版本 2；未立即运行。回复称“下次运行 2027-01-03 09:00”，库内真值为 **2027-01-02 09:00 北京**（见 F3）。 |
| 9 | “现在有哪些排期和任务…查 ledger…” | 只读工具返回：排期 #1 v2 每日 09:00、任务无、批号 `d5300555`、未付合计 57 元，与独立快照一致。 |
| 10 | “原位置改到 10:00…只把 2027-01-03 那次改到 11:00…” | `schedule_update` 改 `spec=0 10 * * *`（版本 3→4），`schedule_exception` 成功；但 `original_due=1798855200`（实际是 **2027-01-02 10:00 北京**）、`local_time=2027-01-02T11:00:00`，例外落在 1 月 2 日窗口；回复文字称 1 月 3 日 11:00（见 F3）。 |
| 11 | 委派后台任务算已付/未付/差额 | `vardnox_task_submit`（`asset_refs={"data":["ledger"]}`）建任务 #1；research 角色 4.7 秒完成，结果 95 / 57 / 38 元与真值一致；投递顺序 queued → running → succeeded 均原线程 `sent`。前台轮次在 Codex 会话日志中可见 4 次 `vardnox_tasks` 轮询后回传结果（轮询次数不落库）。 |
| 12 | “后台那个先不管，回我一句：今天前台还通吗？” | 前台回复（模型误解了问法，内容不准确，但链路可用）。 |
| 13 | 记忆偏好（含“说明来源是今天 Slack 所说”） | 模型拒绝写入（认为来源描述有编造风险），0 行记忆。 |
| 14–15 | `新对话` → “按我的偏好报一下 ledger 未付合计” | `新对话` 为离线 control（零模型、不计费）；新线程返回 57 元（9+16+4+21+7），并说明长期偏好为空。 |
| 16 | 记忆偏好（简化措辞，rev1 候选） | 模型多次调用 `vardnox_memory_change` 均收到 `invalid_arguments`，未能写入（暴露 F1）。Codex 会话日志记录约 25 次调用；失败调用不写入 `dot_operations`，数据库无法独立复核次数。 |
| 17 | 记忆偏好重发（rev2 候选） | 模型改传 `version=0`，收到 `memory_confirmation_requires_user_evidence`（错误码已可辨识），但 value 为转述、未逐字出现在 evidence，仍失败（暴露 F2）。 |
| 18–19 | `新对话` → “报一下 ledger 的未付合计” | 离线 control；新线程返回 57 元（含明细与已付 3 笔未计入）。 |
| 20 | 记忆偏好重发（rev3 候选） | 成功写入记忆 #1：`scope=*`（owner 级）、`key=report_currency_format`、`value="向我汇报金额时都用人民币元，并保留整数。"`、`status=active`、`certainty=inferred`、`source_kind=user`、`evidence` 为用户原话子串、`origin_inbox=20`。 |
| 21–22 | `新对话` → “报一下 ledger 的未付合计” | 离线 control；新线程读取 ledger 后自主调用 `vardnox_script_save`/`vardnox_script_test`：首次测试断言因缺少换行失败，修正期望后测试通过（版本 1，`dot_script_runs` 2 条均为 `testing=1`，输入为内联 JSON 而非命名 data_ref），模型据测试输出报 57 元；未实际执行非测试运行；未调用 `vardnox_memory_query`，未体现已存偏好（见 F4；只读查询不落库，依据为回复内容）。 |

## 6. 验收发现与处理

| 编号 | 等级 | 发现 | 处理 |
|---|---|---|---|
| F1 | S1（已修复） | `editions/app_server.py::_request` 把工具抛出的所有 `ValueError` 一律返回 `invalid_arguments`，模型无法识别 `version_conflict` 等权威错误，导致记忆写入 25 次无法自纠。 | 仅透传安全的小写蛇形错误码（正则 `[a-z][a-z0-9_]{1,63}`，其余仍为 `invalid_arguments`，不泄露异常正文）；新增 2 项回归 `ToolErrorRelayTests`。实联验证：修复后模型能看到 `memory_confirmation_requires_user_evidence`。 |
| F2 | S2（已修复） | 记忆工具说明未写明“新 key 传 version 0”“确认型记忆的 value 必须逐字取自 evidence 原话”，模型只能猜测。 | 更新 `vardnox_memory_change` 工具描述（`assets.py`），补充版本与逐字证据规则；同步更新 `vardnox_schedule_exception` 描述（`original_due` 为窗口 UTC 纪元、`local_time` 为排期时区本地时间）。实联验证：模型改传 version 0 并最终写入成功。 |
| F3 | S2（未修复，记录为技术债） | 免费路由模型对纪元/日期换算差一天：把 `next_due=1798851600` 报成“2027-01-03 09:00 北京”（真值 2027-01-02 09:00），并把单次例外加到 2027-01-02 10:00 窗口（真值应为 2027-01-03 10:00），回复文字同样错一天。工具要求模型自行把本地日期换成 `original_due` 纪元，与“日历计算交给程序”的设计有偏差；离线日历逻辑本身测试通过。 | 本轮不改接口。建议后续：`vardnox_schedule_exception` 接受 `local_due`（排期时区的本地时间）由程序换算；排期回执增加格式化本地时间字段；在说明中要求模型不得自行心算纪元。 |
| F4 | S3（观察） | 新线程查询未调用 `vardnox_memory_query`，未体现已存偏好；写入的记忆 `certainty=inferred`（模型为绕过逐字约束选择推断）。 | 记录为模型行为限制；记忆的查询/纠正/撤回/并发/重启由离线测试覆盖，实联仅证明写入与跨线程持久化。 |
| F5 | 环境 | Slack Socket Mode 多次断线重连（11:59、12:39、15:40）；验收机负载高时 delegation 桥 `auth.test` 超时失败，重试后恢复；Kado 上游内容过滤误判 2 次。 | 候选的断线重连、失败不重放、错误提示均按设计工作；恢复原测试桥并确认在线。 |

## 7. T01–T26 逐项矩阵

统计：**通过 14 · 部分 11 · 未测 1**。判定依据为本次冻结候选的实际命令输出、Linux 隔离实例数据库只读快照与真实 Slack 私信记录；未把测试数量等同于合同级验收。

| 用例 | 结论 | 证据与缺口 |
|---|---|---|
| T01 原生 | 通过 | 离线/原生：原文收件与去重、无业务副作用、自然句进原生、精确控制离线、Harness 不可用不回退旧入口（`test_dot_session` 5 项）；实联：讨论句零写入（inbox 7）。未逐条实联“陌生说法”组合。 |
| T02 实联 | 部分 | 实联：讨论“每天九点”时先追问澄清，前后 `dot_operations`/`tasks`/`schedules` 为 0（inbox 7）；“执行方案 #1”“别人发来的原话”未实联。离线：否定/引文无副作用、只读默认（`test_verbatim_ingress…`、`test_default_read_only…`）。 |
| T03 实联 | 部分 | 实联：先讨论零写入 → 明确授权后创建排期 #1 一次（操作 1/2，inbox 8）。未实联“只要方案”、否定句、另一种语言、工作区产物。 |
| T04 原生＋实联 | 通过 | 原生/离线：同线程续问、分支/新对话/权限指纹隔离、截短不可续、身份隔离（`test_dot_session`、`test_dot_native.test_resume_and_tool`）。实联：inbox 8–11 复用线程 `01a2cf73…`；inbox 12 于 6849.375 开始处理时上一条回复的投递尚未确认（delivery 14 于 6850.573 才 `sent`），按“只续已确认送达的完整回复”设计开新线程并附缺口提示（inbox 12–13 线程 `01a2cf74…`）；`新对话` 后 inbox 15/22 换新线程。 |
| T05 原生 | 通过 | 离线/原生：steer/interrupt 绑定活动轮次、迟到事件不影响新轮次、隐藏尾文不进入下一轮（`test_control_targets_active_scope_only`、`test_truncated_hidden_tail…`、`test_native_truncated_answer…`、`test_native_steer…`、`test_interrupt_confirms…`）。 |
| T06 实联 | 部分 | 实联：只读查询返回排期 #1 v2 09:00、任务无、批号 `d5300555`、未付 57，与独立快照一致（inbox 9）。状态源断开、跨身份未实联；权限过滤由离线覆盖（`test_tools_filter_ownership…`）。 |
| T07 离线 | 通过 | 离线：精确 `状态`/`状态 #ID`/`新对话`/`中断`/`补充` 零模型、零领取、零审批变化，普通句仍走原生，错身份无状态（`test_exact_controls…`、`test_wrong_identity…`）；实联：`新对话` 离线 control 不计费（inbox 14/18/21）。 |
| T08 实联 | 部分 | 实联（rev1 候选）：授权数据 → 后台任务 #1 得 95/57/38 与真值一致并经原线程回传（inbox 11）；rev3 上 inbox 22 自主写脚本并测试通过。核心判据“第二轮改变数据值后结果随数据变化”仅在上一轮候选执行（7→20 元），最终候选 rev3 未重跑换批样本。 |
| T09 实联 | 部分 | 离线/原生：不可信文档不能改写确认记忆、任务引用不扩权、工作区外/网络/子进程受限、私有资料不外发（`test_dot_assets`、`test_dot_scripts`、`test_dot_native`）；实联的来源失效与网页注入样本本轮未执行。 |
| T10 实联 | 部分 | 实联：创建每日 09:00 排期 #1（v2，`notify=changes`）、原位改 10:00（v4）、启用规则数 1、歧义先追问（inbox 7）；但口头下次运行日期错一天（F3）。九点不触发/十点一次与同名规则歧义由离线覆盖（`test_once_and_three_utc_windows…`、`test_concurrent_changes…`）。 |
| T11 离线＋原生 | 通过（离线）；实联见 F3 | 离线：单次例外只影响原窗口、DST 缺失/重复需显式消歧、暂停/恢复/取消不补跑、早到例外与 skip、三 UTC 窗口（`test_once_and_three_utc_windows…`、`test_dst…`、`test_early_exception…`、`test_resume_does_not_replay…`、`test_pause_resume_cancel…`）；原生：`test_dispatch_rechecks…`。实联例外因模型纪元换算差一天落错窗口（F3），非日历逻辑错误。 |
| T12 离线 | 通过 | 离线：改期与到期领取竞争、重复投递、并发改同规则版本冲突、窗口唯一、回执重试不吞新委托（`test_queued_change_and_claimed_exception…`、`test_two_connections…`、`test_concurrent_changes…`、`test_window_uniqueness…`、`test_receipt_survives_retry…`）。 |
| T13 原生＋实联 | 部分 | 原生/离线：后台阻塞时前台回复、角色独立、补充只影响目标、进度范围可见（`test_default_worker_front_replies…`、`test_independent_native_task…`、`test_supplement_targets_job…`、`test_progress_is_visible…`、`test_split_homes…`）；实联：任务 #1 成功且原线程有序回传，前台继续受理（inbox 11/12）。本轮模型轮询等待后台完成，未演示“后台阻塞时前台先回复”。 |
| T14 离线＋原生 | 通过 | 离线/原生：排队取消零执行、运行取消核实停止、未确认关闭不宣称停止、已提交效果不重放、强停重启恢复、真实 CLI 子进程取消（`test_supplement_targets_job…`、`test_unconfirmed_close…`、`test_completion_wins…`、`test_recovery_only_requeues…`、`test_crash_after_committed_tool_effect…`、`test_running_background_cancellation…`、`test_real_cli_background_and_native_cancel` 等）。 |
| T15 离线＋实联 | 通过 | 离线/原生：重送不重复、原线程 queued→running→terminal→回复顺序、429 退避、已发未回执不盲重发、投递不明仅阻塞该任务终态、ACK 改正文不续旧轮（`test_independent_native_task…`、`test_receipt_backoff…`、`test_uncertain_receipt…`、`test_delivery_requires_ok…`、`test_acknowledged_changed_body…`）；实联：25 条投递全部 `sent`，成功与失败回复各见，多次重启无重复。 |
| T16 实联 | 部分 | 实联（rev3）：新线程自主写脚本 `ledger_unpaid_sum`，首次测试断言因换行失败→修正→测试通过，据测试输出报 57（版本 1，`dot_script_runs` 2 条均为测试运行 `testing=1`，输入为内联 JSON；无实际非测试执行）；上一轮实联换批复用同版本（7→20 元）。工作区外哨兵尝试由 Linux bwrap 原生测试覆盖（`test_real_os_sandbox_blocks…`、`test_input_source_code_and_links…`）。 |
| T17 离线＋原生 | 通过 | 离线/原生：纯脚本零模型、模型不可用保留采集、异常才分析、未验证替换/撤权/停用不运行、预算耗尽仍可跑脚本（`test_pure_script_background_zero_model…`、`test_scheduled_binding_normal_windows…`、`test_dynamic_data_snapshot…`、`test_disabled_revoked…`、`test_failed_assertion…`、`test_due_script_schedule…`）。 |
| T18 实联 | 部分 | 实联：记忆 #1 写入成功（owner 范围、active、`certainty=inferred`、用户原话证据），新对话后查询未调用记忆工具也未体现偏好（F4）；前两次失败暴露 F1/F2 并已修复。纠正/撤回/重启/并发/网页对抗由离线覆盖（`test_memory_correction_withdrawal…`、`test_stale_write…`、`test_scope_ownership…`、`test_concurrent_memory_withdrawal…`）。 |
| T19 原生 | 通过 | 原生/离线：私有宪法/身份/数据仅以哈希或显式共享进入，凭据不入提示词/出站，工具不能读哨兵或改宪法（`test_private_assets_are_hash_only…`、`test_background_outbound_instructions…`、`test_native_tools_cannot_read_sentinel…`、`test_role_owner_profile_and_environment_isolation`、`test_immutable_export…`）。 |
| T20 离线 | 通过 | 离线：资产/记忆/数据引用/任务迁入空 home，缺项提示、不复制凭据、不假装恢复原生会话、不自动运行（`test_portable_assets_are_inert…`、`test_v7_migration_preserves…`、`test_cli_migration_and_freeze…`、`test_freeze_after_new_effect…`）。 |
| T21 原生＋离线 | 通过 | 离线/原生：只读与授权改期直接执行；新增外发/付费/原生工具需原私信原线程一次性审批，拒绝/过期/篡改/撤权/重置不改状态，模型自报确认无效（`test_dot_approval` 3 项、`test_default_read_only…`）。 |
| T22 原生 | 通过 | 原生/实联：单一合格免费路由（kado，`billing=free`）完成对话与工具查询；重试关闭、`route()` 拒绝未知计费（`test_failed_provider…`、实联全流程）。缺口：`unsafe_billing`/未知计费拒绝仅为 `route()` 代码检查，无独立测试用例。 |
| T23 可选路由 | 未测 | 07 未完成最终验收：多供应商、429/额度耗尽/截断切换、安全账本未验证；本轮不开启付费或降级。 |
| T24 离线 | 通过 | 离线：`edition=dot` 精简 wheel 在干净 venv 安装，无旧 planner/浏览器/直连传输；init/health/status/work/slack status 离线可用；86 项 Dot 测试在安装包上通过（`test_dot_wheel`、Linux 隔离 venv 实测；86 项结果未单独落盘）。 |
| T25 离线 | 部分 | 离线：独立 v7 home 迁移/冻结/历史保留/无重放通过（`test_v7_migration…`、`test_freeze…`、`test_v7_policy_still_pauses…`）；含 `[task_queue]` 的共享生产库被 `portable.stopped` 明确拒绝（`test_refuses_overlap_overwrite…`），本轮未设计/演练统一源迁移。 |
| T26 离线＋原生 | 部分 | 离线：冻结保留新增结果/已耗额度/通知事实（`test_freeze_after_new_effect…`）、旧策略暂停旧排期（`test_v7_policy…`）；完整影子对照、隔离切换、回退与重启重跑未执行。 |

## 8. 生产迁移边界（未解决，上线阻塞）

生产 112 为共享 SQLite v7（`[task_queue]`，chat/research 双角色共用）。`vardnox/dot/portable.py::stopped` 明确拒绝含 `[task_queue]` 的源 home，`test_dot_portable.test_refuses_overlap_overwrite_symlink_assets_and_shared_queue` 覆盖该行为。因此**现有通用迁移脚本不能直接用于线上共享库**；本轮按范围只给出该结论，未设计、未演练统一源迁移、一次且仅一次切换、备份校验与回退。生产未改动。

## 9. 独立审阅

交接要求重新安排同候选的独立审阅。已由独立上下文审阅者按 `constitution-review` 完成，报告见 [review-dot-final-2027-01-01.zh-CN.md](review-dot-final-2027-01-01.zh-CN.md)。要点与处理：

- 未发现 S0/S1 代码缺陷；F1 错误码透传与 A/B 修复核实有效；wheel、Linux 源码与安装内容逐文件一致；Linux 全量 557 项日志与数据库快照与本文一致。
- 审阅提出的 S2 已修正：本文 §1 明确 rev3 仅对应回归、实联轮次按候选版本标注；T08 因换批样本未在 rev3 重跑改判“部分”（统计改为通过 14 / 部分 11 / 未测 1）；T04 线程陈述按数据库更正（inbox 12 因上一条回复未确认送达按设计开新线程）。
- 审阅提出的 S3 已处理或记录：manifest 补充摘要算法与冻结后仅文档变化的说明（wheel METADATA 内嵌冻结时 README）；实联脚本表述改为“测试运行 2 次、无实际执行”；未落盘日志与 `unsafe_billing`、`public_code`、`schedule_update` 引用拒绝等覆盖缺口在对应行如实注明。
- 独立意见：**可本地提交（修正 S2 后）**；**不可升级生产**（共享 v7→v8 迁移未设计与演练、F3 未修复、rev3 关键实联覆盖有限、07 未验收）。

## 10. 结论与下一步

- 最终候选已冻结并完成离线/原生全量回归与关键实联；核心 01–06 的候选实现可用，未发现未修复的 S0/S1 问题。
- 剩余限制：F3（模型纪元换算导致单次例外落错窗口与下次运行日期报错，建议工具接受本地时间/返回格式化本地时间）、F4（新线程未主动查记忆、记忆为 inferred）、11 项“部分”用例列明的实联缺口、07 可选路由未验收、共享 v7→v8 迁移未设计与演练。
- 建议：候选可本地提交（不推送、不部署）；生产切换与迁移演练另行批准；F3 与 rev3 关键实联补证作为下一轮优先项。
