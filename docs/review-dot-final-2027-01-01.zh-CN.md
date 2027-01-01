# 独立审阅报告 · Vardnox Dot 最终候选（2027-01-01）

审阅对象：基线 `c4482fc` + 未提交工作区（候选 `rev3`），冻结包 `build/dot-candidate-2027-01-01/`，验收记录 `docs/dot-acceptance-2027-01-01.zh-CN.md` 及 `dot-plan` / `dot-tests` / `dot-implementation` / `handoff-2027-01-01` 的状态更新。  
审阅日期：2027-01-01。审阅性质：独立只读审核；未修改任何代码、测试或配置，未访问生产 112，未重跑测试或重建 wheel，未向验收机写入文件。

## 1. 审阅范围与方法

- 本地：核对 `manifest.json`、wheel SHA-256/字节数/条目、`candidate.patch`、Git 状态与工作区文件哈希；静态审查 `editions/app_server.py`、`dot/session.py`、`dot/assets.py`、`dot/operations.py`、`dot/native.py`、`dot/portable.py`、`dot/scripts.py` 与相关测试；按 AST/源码统计测试方法数（含类属性别名）。
- Linux 验收机 `vardnox-test`（只读）：核对隔离目录 `src/`、`venv/`、`out/*.log`、`home/tasks/state.sqlite3`（`mode=ro`），逐文件比对源码哈希、核对 wheel 与安装内容、统计日志条目与数据库记录。审阅后段 SSH 偶发超时，部分二次查询未执行；核心证据已在超时前取得。
- 未执行：未在本地重跑测试，未在 Linux 重建 wheel，未读取生产数据库或线上配置；结论仅对本报告列出的对象版本、日志和快照有效。

## 2. 核实结果

### 2.1 候选一致性与 manifest

| 检查项 | 结果 | 证据 |
|---|---|---|
| wheel SHA-256 与大小 | 一致 | `005a1f0420d80901d9094d7bda57c4333d9259c7ea8429a0e103eb3a58f5c54d`，106,474 字节；与 manifest 一致 |
| Linux 侧 wheel 副本 | 一致 | 隔离目录根与 `out/` 的 wheel 与 Mac wheel SHA-256 完全相同 |
| venv 安装内容 | 一致 | site-packages 与 wheel 逐条目相同，仅 `RECORD` 被安装器重写（正常） |
| Linux `src/` 源码 | 一致 | `vardnox/`、`tests/`、`scripts/` 下 102 个 `.py` 与 Mac 工作区逐文件哈希一致 |
| wheel 与工作区源码 | 预期差异 | 仅 `vardnox/core/gateway.py` 不同：wheel 为 `from ..dot.cli import cli` 精简入口，由 `_build_backend.build_wheel(..., edition="dot")` 显式替换；其余源码逐字节一致 |
| manifest 未跟踪文件哈希 | 部分不一致 | 37 项中 31 项一致（全部代码/测试/脚本）；6 个文档在冻结后被更新：`docs/dot-design`、`dot-implementation`、`dot-plan`、`dot-product`、`dot-tests`、`handoff-2027-01-01` |
| manifest `status_sha256` / `tracked_diff_sha256` | 不一致 | 当前工作区多出 `docs/dot-acceptance-2027-01-01.zh-CN.md`（未跟踪 38 项），且 `README.md` 在 16:12 更新；当前 tracked diff 与 `candidate.patch` 仅 `README.md` 不同 |
| manifest 之外的新改动 | 仅文档/README | 未发现 manifest 之外的代码、测试或配置改动；`candidate.patch` 只含 15 个 tracked 文件，不含未跟踪源码 |
| wheel 内嵌 README | 旧版 | wheel 的 `METADATA` 内嵌 README 仍为“Next design · not implemented”版本；当前工作区 README 已改为 Dot 候选说明。因此用当前工作区重建 wheel 不会得到同一 SHA |
| “macOS 构建与 Linux 重建一致” | 无法核实 | Linux 上没有独立重建产物或重建日志，只有同 SHA 的 wheel 副本；`wheel_content_digest=e74b4f…` 的归并算法未记录，按常见逐条目 SHA 归并方式复算未得到该值 |

结论：**候选 wheel 与冻结代码/测试一致，工作区无 manifest 之外的代码改动；但 manifest 已不再对应当前工作区文档/README，且“Linux 重建一致”缺少可复核证据。**

### 2.2 两处修复的正确性与安全性

**F1 错误码透传（`vardnox/editions/app_server.py::_request`）**：核实为一致且安全。
- 仅在 `dispatch` 抛出 `ValueError` 时取 `public_code`（若存在）或 `str(exc)`，要求完整匹配 `[a-z][a-z0-9_]{1,63}`，否则回退 `invalid_arguments`；不把异常类型、堆栈或正文拼入响应。
- 检查了 `vardnox/dot/` 与 `editions/` 全部 `raise ValueError`：工具路径均为固定蛇形错误码（如 `version_conflict`、`memory_confirmation_requires_user_evidence`），或含空格/路径的文案（不匹配正则，回退 `invalid_arguments`）。未发现可经工具路径泄露异常正文或私有数据的用例。
- 残留低风险：`public_code` 分支当前无任何调用方且无测试；正则本身允许任意 2–64 位小写字母数字下划线串，若未来有代码把用户输入直接作为单 token `ValueError` 文案可能被透传。当前代码无此情况。
- 新增 `tests/test_dot_native.py::ToolErrorRelayTests` 2 项确实能区分旧实现：旧实现会对 `version_conflict` 等返回 `invalid_arguments`，`test_safe_tool_error_codes_are_relayed` 会失败；`test_untrusted_error_text_is_not_relayed` 覆盖私有文本、混合大小写、超长与空串。Linux 全量日志包含这 2 项且通过。
- 既有测试断言：Linux rev3 全量 557 项 OK，未见回归。

**工具描述改动（`dot/assets.py`、`dot/operations.py`）**：核实为仅改 `TOOLS` 描述字符串，未改输入 schema、权限映射或执行逻辑。副作用：描述属于会话指纹 `_fingerprint` 的输入，更新描述会使已有原生线程在下一次请求时换新线程并附加“Conversation gap”提示；这是设计行为，但会体现在实联记录中（见 T04 问题）。

### 2.3 A/B 修复是否仍在代码与测试中

| 项 | 结果 | 证据 |
|---|---|---|
| A：提交后中断只报告已生效事实、不重放 | 存在且通过 | `vardnox/dot/session.py:19` `failure_report` 汇总本 inbox 已提交 operation 回执、脚本运行与记忆版本；`session.py:112` 失败时调用。`tests/test_dot_session.py:230` 测试存在，Linux 全量通过。实联 inbox 4、6 回复为“本轮未完成（process_exit）。没有改用旧入口执行。”与库内 `error=process_exit` 一致；最早 operation 由 inbox 8 产生，支持 4/6 时无业务写入 |
| B：排期/任务只携带已授权命名引用并跨改期继承 | 存在且通过 | `dot/assets.py:157` `validate_refs` 校验权限、重名、名称正则、owner/scope 可见性；`dot/operations.py` 在 task_submit、schedule_create、schedule_update 校验，`materialize` 将 `rule['asset_refs']` 写入 `dot_task_meta`；`assets.task_refs` 读取并附加脚本 data_ref。`tests/test_dot_assets.py:52` 覆盖创建→改期→物化继承与未列出引用拒绝；同文件 298–326 还覆盖任务引用可见性/权限。实联排期 #1 与任务 #1 的 `asset_refs` 均为 `{"data": ["ledger"]}` |
| B 测试缺口 | 轻微 | `schedule_update` 修改 `asset_refs` 的未授权拒绝分支有代码但未见直接测试用例（创建与任务提交已覆盖） |

### 2.4 文档数字与日志/数据库核对

**已核实一致：**
- Linux `out/full-final.log`：`Ran 557 tests in 485.100s`，`OK`，无 `skipped`；包含 `ToolErrorRelayTests` 2 项及全部 Dot 模块（assets 16、session 18、schedule 21、background 22、portable 9、native 8、scripts 22、wheel 1、worker 5、approval 3 等）。与文档“557 项、485.100 秒、OK、0 跳过”一致。
- `out/full-src.log`：`Ran 555 tests in 477.760s`，`OK (skipped=15)`；与文档 rev1 系统 Python 一致。`out/full-verbose.log` 也为 555/15 跳过。
- `out/slack-extra.log`：`Ran 66 tests in 16.920s`，`OK`；与文档一致。
- `out/dot-extra.log`：`Ran 37 tests in 6.530s`，`OK`；与文档 rev1 一致（native 6 + scripts 22 + wheel 1 + worker 5 + approval 3 = 37；scripts 22 含 2 个类属性别名测试）。
- 测试数量复算：86 = session 18 + assets 16 + schedule 21 + background 22 + portable 9；57 = ToolErrorRelay 2 + assets 16 + session 18 + schedule 21；均与文档吻合。
- 数据库只读快照（`home/tasks/state.sqlite3`，`user_version=8`，`integrity_check=ok`）：
  - `dot_inbox` 22 条 = 15 `completed` / 3 `control` / 4 `failed`；
  - `dot_attempts` 19；`deliveries` 25 条全部 `sent`；`dot_operations` 6；
  - 排期 1 条：`spec='0 10 * * *'`，`next_due=1798855200`（2027-01-02 10:00 北京）；`dot_schedule_meta.asset_refs={"data":["ledger"]}`，版本 4；
  - 例外 1 条：`original_due=1798855200` → `due=1798858800`（2027-01-02 11:00 北京），与文档 F3 描述一致；
  - 任务 #1 `succeeded`，结果 95/57/38 元，`dot_task_meta.asset_refs={"data":["ledger"]}`；
  - 记忆 #1：`certainty=inferred`、`source_kind=user`、`scope='*'`、`origin_inbox=20`，evidence 为 inbox 20 原文子串，value 为转述；
  - 脚本版本 1 个，运行 2 条（均为 `testing=1`：第 1 次 `assertion_failed`，第 2 次 `succeeded`，版本与输入 digest 相同）。
- 文档 §5 的失败回复、排期版本/操作数、任务结果、记忆写入、脚本保存/测试与数据库一致。

**不一致或无法核实：**
- **“约 25 次调用 `vardnox_memory_change` 均收到 `invalid_arguments`”**：数据库 `dot_operation_calls` 仅记录成功 operation，inbox 16 无记录，无法从快照核实次数；inbox 16 回复提到“一直返回参数错误”，方向一致但“约 25 次”无独立证据。
- **“前台轮询 4 次”**：数据库无该计数，无法核实。
- **“未调用 `vardnox_memory_query`”**：只读记忆查询不落库，无法从快照直接证明；inbox 22 回复确实未体现偏好，可支持“未体现偏好”。
- **“测试通过→运行得 57（版本 1，运行 2 次）”**：两条 `dot_script_runs` 均为 `testing=1`，没有非测试执行；第 2 次是修正 `expected_stdout` 后的测试运行，脚本输入为内联 JSON 而非命名 data_ref。T16 已标“部分”，但措辞易被理解为实际执行。
- **86 项（rev1 wheel Dot 测试）、57 项（rev3 复测）、macOS 555 项/60 项/39 项**：Linux `out/` 中没有对应日志（只有 full*、dot-extra、slack-extra）；测试方法数吻合，但无法独立复核运行环境、跳过数与输出。
- **实联轮次与候选版本**：文档 §1 称“下文回归与实联除注明外均对应 rev3”，但按时间线与 §5 自述，inbox 1–16 为 rev1（11:55–13:55），17 为 rev2（14:33），20–22 为 rev3（15:37–15:38）。因此 §5 中排期创建/改期/例外（F3）、后台任务 95-57-38、失败不重放等关键实联并非在冻结 rev3 上取得。
- **T04“实联 inbox 8–13 复用同一原生线程”**：数据库显示 inbox 8–11 使用线程 `01a2cf73-24f4-7b11-8437-163ecf716c91`，inbox 12–13 使用 `01a2cf74-83fd-7c91-bd18-32219344960c`，并非同一线程。inbox 12 在无“新对话”控制、无 rev2/rev3 工具说明变更时间点（12:14）出现新线程，文档“因工具说明变更触发新线程与缺口提示”无法解释该次切换。

### 2.5 验收记录诚实性（F3、F4、T01–T26）

- **F3**：披露诚实，事实与数据库一致（模型把下次运行日期与例外窗口算错一天；`next_due`/`original_due` 真值与回复文字不符）。但它是未修复的真实功能风险：单次例外落到错误日期，属于用户可见的错误业务效果；文档已标 S2 技术债并给出接口改进建议，未隐瞒。将其表述为“非日历逻辑错误”基本成立，但接口要求模型自行做本地日期↔UTC 纪元换算本身是设计缺口，生产升级前应处理。
- **F4**：披露诚实；`certainty=inferred` 与 value 为转述均有数据库证据；新线程未体现偏好有回复证据，但是否调用查询工具无法从快照证明。
- **T01–T26 统计**：行内计数确为通过 15 / 部分 10 / 未测 1，算术一致；绝大多数“部分/未测”标注与证据缺口相符（T02、T03、T06、T09、T10、T13、T16、T18、T25、T26 部分，T23 未测）。
- **判定偏宽/证据不足的“通过”行**：
  1. **T08（实联）**：标“通过”，但 T08 的核心判据“第二轮改变一个决定结论的值、结果随数据变化”在最终候选未重跑，仅引用更早候选的 7→20 元；行内也自述“最终候选未重跑换批样本”。按“冻结候选实际证据”标准应标“部分”或明确为“依赖上一轮候选的条件通过”。
  2. **T04（原生＋实联）**：离线/原生证据较完整，但实联“inbox 8–13 复用同一原生线程”与数据库不符（8–11 与 12–13 为两个线程），inbox 12 的新线程原因未查明；该行“通过”的实联部分表述不准确。
  3. **T16（部分）**：标“部分”合理，但“测试通过→运行得 57”应澄清两次均为测试运行。
  4. **T22（通过）**：单一免费路由实联与 401/429 不重试测试存在，但“未知计费拒绝”只有 `route()` 代码检查，测试中没有 `unsafe_billing`/未知 billing 用例，属低风险覆盖缺口。
  5. **T24（通过）**：wheel 内容与安装可核实，但“86 项在安装包上通过”无日志留档。
  6. **T11（通过（离线）；实联见 F3）**：离线日历测试充分，实联例外失败已披露；作为“离线＋原生”用例可接受，但不能据此认为实联单次例外可靠。

### 2.6 交接要求与遗漏

- 共享 v7→v8 迁移阻塞：**已明确说明**（§8、T25；`portable.stopped` 拒绝 `[task_queue]`，测试覆盖；未设计/演练统一源迁移）。
- 07 可选路由未验收：**已明确说明**（T23 未测、计划与结论）。
- 生产未切换、未迁移、未部署：**已明确说明**；本次审阅未触碰生产 112。
- 独立审阅：交接 §6.1 要求检查上一轮独立 reviewer 结果或重新安排；验收记录未注明独立审阅尚未完成，却已建议“可本地提交”。本次审阅即补足该环节，建议在验收记录中登记独立审阅结论。
- 交接 §6.3 要求保留实际命令、版本与输出：Linux 主要全量/定向日志已保留，但 86/57 及 macOS 定向无日志，证据可追溯性不足。
- 交接 §5.7 要求验收后更新旧快照：README、handoff、dot-plan、dot-tests、dot-implementation、dot-product、dot-design 已更新，但更新发生在冻结之后，manifest 未同步刷新。

## 3. 发现的问题分级

### S0（阻断/灾难性）
无。

### S1（严重）
未发现未修复的 S1 代码缺陷。文档自述的 F1 已修复；本次核实其错误码透传实现与回归测试有效，Linux rev3 全量通过。

### S2（重要，建议提交前修正）
1. **验收记录 §1 的 rev3 适用范围声明与实际实联轮次不符**：`docs/dot-acceptance-2027-01-01.zh-CN.md:19` 称“下文回归与实联除注明外均对应 rev3”，但 §5 的 inbox 1–16 实为 rev1、17 为 rev2、20–22 为 rev3；排期/例外/后台结果等关键实联证据来自 rev1/rev2。虽 rev1→rev3 代码差异有限且 rev3 全量回归通过，但“最终候选实联证据”的范围被夸大。建议逐轮标注版本，或补充 rev3 上的关键实联复测。
2. **T08 将“部分”写成“通过”**：最终候选未重跑“改变数据值后结果随之变化”的第二轮样本，仅引用上一轮候选证据；应改标“部分”或明确限定为依赖上一轮候选的条件通过。若修正，T01–T26 统计应为通过 14 / 部分 11 / 未测 1。
3. **T04 实联线程陈述与数据库不符**：inbox 8–11 与 12–13 分属两个 `native_thread`，并非“复用同一原生线程”；inbox 12 的换线程原因未被现有版本时间线解释。需更正陈述并查明该次续聊/缺口行为，避免把未解释的线程重置写成已覆盖。

### S3（次要/改进）
4. **manifest 与冻结后工作区漂移**：6 个文档哈希、`status_sha256`、`tracked_diff_sha256` 不再匹配；验收记录不在 manifest；wheel `METADATA` 内嵌旧 README（“Next design · not implemented”）。代码/测试哈希与 wheel 仍一致。建议明确 manifest 只锁构建输入/代码，或更新 manifest/重新冻结。
5. **Linux 重建 wheel 与内容摘要缺少可复核证据**：无独立重建日志/产物，`e74b4f…` 算法未记录且无法按常见方式复算；只能确认两侧 wheel 字节相同、Linux 源码与 Mac 工作区代码一致、venv 安装与 wheel 一致。
6. **部分回归数字缺少日志**：86 项、57 项、macOS 555/60/39 项无留档日志；建议保存到 `out/` 并记录命令与 Python/依赖版本。
7. **脚本实联表述易夸大**：两条 `dot_script_runs` 均 `testing=1`，无实际非测试运行；应改为“测试运行 2 次”，并注明输入为内联 JSON。
8. **T22/T24 及 A/B 的小覆盖缺口**：`unsafe_billing`/未知计费无测试；`public_code` 透传分支无测试且无调用方；`schedule_update` 的未授权 `asset_refs` 拒绝无直接测试。
9. **独立审阅状态未在验收记录中登记**：交接要求独立审阅，验收记录未注明该项待办/结果；本次审阅可作为该记录补充。

## 4. 独立意见

**是否可本地提交：可以，但有条件。** 候选代码与测试未发现 S0/S1 缺陷；wheel 与冻结代码一致，A/B 修复均在代码与测试中，Linux rev3 全量 557 项通过。但本地提交会把验收记录一并固化，建议提交前先修正 S2 项（§1 rev3 适用范围、T08 判定、T04 线程陈述），并同步或说明 manifest 与冻结后文档的差异；只做本地提交，不推送、不部署。

**是否可升级生产：不可以。** 至少存在以下未满足条件：
1. 生产为共享 SQLite v7（`[task_queue]`），`portable.stopped` 明确拒绝该形态；统一源迁移、一次且仅一次切换、备份校验与回退尚未设计/演练（§8 已承认）。
2. F3 未修复：单次例外在真实模型中会落到错误日期，属于用户可见错误效果；生产前应改为接受排期时区本地时间并由程序换算，或提供格式化本地时间回执与明确约束。
3. 最终候选 rev3 的实联证据仅覆盖 inbox 20–22（记忆写入、离线控制、查询/脚本测试）；排期、例外、后台任务与失败处理等关键实联来自 rev1/rev2，需在冻结 rev3 上补做或说明等价性。
4. 07/T23 可选路由未验收；多个 T 用例仍为“部分”；独立审阅发现的 S2 文档问题需先更正。
5. 共享迁移与生产切换需另行批准；在生产切换前不得触碰 112 或现有 v7 数据。

建议下一步优先级：修正 F3 的排期例外接口与回执 → 补 rev3 关键实联与日志留档 → 设计/演练共享 v7→v8 迁移 → 修正验收记录与 manifest 一致性 → 再由独立复审决定生产窗口。

## 5. 总结（不超过 200 字）

候选代码与冻结 wheel 一致，Linux 全量 557 项 OK、A/B 修复与 F1 修复均在且测试有效，未发现 S0/S1 代码缺陷。主要问题在验收记录：§1“除注明外均对应 rev3”与实联轮次不符，T08 关键换批未在最终候选复跑却标通过，T04“inbox 8–13 同一线程”与数据库矛盾，manifest 与冻结后文档/README 漂移，86/57 等日志缺失。结论：修正上述 S2 后可本地提交；生产不可升级，需先解决共享 v7→v8 迁移、F3 例外落错窗口与 rev3 实联补证。
