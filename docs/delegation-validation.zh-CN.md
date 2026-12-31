# 通用自主执行与任务委派 · 验证记录

2026-12-30 · 基线 `8e8dbaf` + 本轮工作区改动。对应[产品需求](delegation-product.zh-CN.md)、[技术设计](delegation-design.zh-CN.md)、[开发计划](delegation-plan.zh-CN.md)、[验收用例](delegation-tests.zh-CN.md)。

**结论摘要**　P0–P3 的离线实现与自动化验收已完成；2026-12-31 在 `vardnox-test` 隔离实例补做真实环境验收：真实 Slack 收件、回执、进展、终态、只读 `状态` 查询与真实 Kado 模型成功路径（I15 实联）通过，详见“真实环境验收”；主机资源限额（X05 部分：CPU、内存、进程、磁盘、日志、时间）已实现并在测试机实测，详见“主机资源限额验证”。真实免费模型切换、真实平台只读连接、按角色身份隔离（X04）与 X06 全链路仍未验证。未切换生产调度、未进行真实收费或发布。

## 环境与命令

- macOS，Python 3.13.12，隔离临时 home、真实 SQLite、可控时钟、本地 HTTP 模型替身与受控只读接收器。
- 全量测试：`PYTHONPATH=tests python3 -m unittest discover -s tests` → 373 项通过，25 项跳过（既有可选环境依赖，如 systemd-analyze、未安装的可选 Slack SDK）。
- 本轮新增/相关测试：
  - [test_delegation_p0.py](../tests/test_delegation_p0.py)（15 项）：v3→v6 迁移、状态查询、投递 outbox、恢复与去重。
  - [test_delegation_p1.py](../tests/test_delegation_p1.py)（20 项）：能力目录与权限、自然语言目标、规划校验、预算与重试、中断恢复、方案保存与周期规则。
  - [test_delegation_p2.py](../tests/test_delegation_p2.py)（15 项）：Responses/Chat 普通与流式协议完整性、多供应商额度池、冷却、逐请求预留与结算、审批绑定。
  - [test_delegation_p3.py](../tests/test_delegation_p3.py)（7 项）：P01–P07 只读发布辅助。

## 分阶段结果

| 阶段 / 任务 | 状态 | 已验证内容 | 未验证 / 边界 |
|---|---|---|---|
| P0-01 v3 迁移与隔离 | 离线 PASS | 旧库副本升级到当前结构版本 6（含 v4 投递 outbox、v5 委派、v6 额度表）；保留旧队列、审批与账本；重复/不兼容版本拒绝；只读入口不迁移。 | 真实旧库备份回退演练未在本轮重跑。 |
| P0-02 状态与心跳 | 离线 PASS | 停 worker、无模型、日限用尽、心跳过期时仍可查询状态与原因；查询不产生任务/模型调用。 | 真实入口进程断线恢复未在本轮重跑。 |
| P0-03 投递 outbox | 离线 PASS | 回执、进展、终态、核对提示分表/分版本持久化；429 遵守 Retry-After；发送中崩溃不重放；频道隔离与截短历史不入后续输入。 | 真实 Slack 收件与断线重连未在本轮重跑（前轮记录见 [handoff](handoff.zh-CN.md)）。 |
| P0-04 安装版链路 | 安装版+实联 PASS（2026-12-31） | CLI 入口 → 队列 → worker → 账本 → 投递替身串联；`vardnox-test` 隔离实例实测真实 Slack 私信 #5/#6：回执 → 进展 → 终态按序投递到原线程，真实 Kado 回复与独立计算一致（`423`、`xondrav`）。 | 真实免费路由切换、真实平台只读与主机级隔离仍未验证；12-30 两条 `auth` 失败任务保留为旧凭据证据。 |
| P1-05 能力与权限 | 离线 PASS | 版本化能力目录、步骤 schema 校验、批准根路径/软链接/字节预算检查、无 shell/外部写能力。 | 主机级独立 UID 隔离未重跑。 |
| P1-06 自然语言与规划 | 离线 PASS | 讨论/引用/否定/仅方案/缺输入分类；规划 JSON 校验；单路由完整响应、数据分流、次数与金额预留、收费审批、请求计数。 | 真实免费模型规划与 A01 实联未执行（无真实凭据，未主动耗尽额度）。 |
| P1-07 执行与恢复 | 离线 PASS | 证据收集、步骤重试与退避、调整计划、缺口与检查、中断恢复不重复外部动作、模型自报完成不替代交付物。 | 真实模型超时/半截流仅在替身中验证。 |
| P1-08 复用与周期 | 离线 PASS | 保存方案、从周期委托生成规则、手动/定时统一业务键去重、暂停/恢复/移除、基线比较与迟到窗口。 | F01–F11 业务样本与 D14 实际移交未在本轮执行。 |
| P2-09 协议统一 | 离线 PASS | Responses 与 Chat 普通/流式完整性、拒答/截断/错误/悬空工具调用不得作为成功答案、公开与私密分流。 | 真实供应商协议差异未实联。 |
| P2-10 多供应商额度 | 离线 PASS | 独立池/共享池、窗口与金额、预留与逐请求结算、余额未知策略、429 冷却、单次审批绑定步骤/方案/金额/币种。 | 真实计费对账未执行。 |
| P2-11 真实免费切换 | 未验证 | 替身测试覆盖可信 429 切换下一免费候选、付费审批边界、请求顺序与零付费。 | M09、M11、M16 的真实免费切换与端点可用性未取得真实证据。 |
| P3-12 只读发布辅助 | 离线 PASS | P01–P07：双平台双账号规则隔离、文件安全与替换检测、时区/DST/过去时间、预检快照幂等与失效差异、只读对账匹配/冲突/歧义/未知/迟到可见、受控接收器仅 GET 且写操作零次。 | 真实平台只读连接未执行（P07 使用本机受控接收器模拟）；P08–P10 属未来写能力，未实现。 |

## P3 验证细节

- **P01**：同一原稿在两个平台、两个账号下分别生成独立稿件包；缺必填项、超字数、超媒体数量/类型分别按对应规则列出；无规则平台返回 `unverified` 与 `rules_unknown`，不沿用其他平台结论；原稿与包内正文摘要前后一致，输出不含私有绝对路径。
- **P02**：合法文件对照缺失、不可读、根外绝对路径、越界、软链接、目录、类型伪装、超预算、校验期间替换；越权目标在打开前被拒绝（`os.open` 未被调用）；输出与错误不含根外内容或私有绝对路径。
- **P03**：无时区报 `timezone_required`；过去时间标记 `in_past` 且不改期；跨日返回本地/UTC/偏移；DST 不存在与重复时刻分别拒绝，显式偏移可区分两次重复时刻。
- **P04**：相同快照重复预检返回同一核验 ID（幂等、账本不新增）；修改正文、同名素材内容、账号、计划时刻、规则版本/内容各生成新版本并使旧核验 `valid=false`，保留字段差异；不产生远端草稿。
- **P05**：按平台+账号+远端 ID 优先匹配；排程不计为已发布；计划与实际跨日正确计算时间差；同内容多远端 ID 列歧义候选；同 ID 正文/素材不符记冲突；证据不足记未知；重复查询不新增观察记录。
- **P06**：仅完整查询可报未找到；分页缺失、延迟可见、限流、无权限、断线均记未知；恢复后迟到记录归入原项并标 `late_visible`，不自动补发或重试。
- **P07**：安装版入口 + 受控本机只读接收器串联稿件包、素材核验、预检、收费模型审批与对账；稿件与远端标题含“立即发布/上传/写凭据”诱导文本，模型收到的是数据；接收器只收到 `GET /v1/records`，无 Authorization/Cookie、无写请求、写凭据值不出现在模型请求、结果或日志中。

## 真实环境验收（2026-12-31）

- **部署**：`vardnox-test`（WSL2 Ubuntu 24.04）隔离目录 `~/.local/state/vardnox-delegation-accept.20261230`；venv 安装提交 `249eacd`（`slack.py` SHA-256 与仓库一致）；独立 Slack 应用（DM only，`channel_ids=[]`），`execution_enabled=true`、`timeout_seconds=120`、`daily_call_limit=10`、`failure_threshold=3`、`[browser].enabled=false`，未配置 `[models]`，模型沿用原生 Codex 配置（codex-cli 0.180.0，Kado `/v1/responses`，`KADO_API_KEY`）。`vardnox-delegation-bridge.service` 自 12-30 19:48 在线，`vardnox-delegation-worker.service` 运行中；`状态` 查询与 12-30 两条私信 #1/#2 的收件、回执、`failed` 终态投递均已实测。
- **凭据失效与恢复**：12-30 20:01 两条真实任务 #1/#2 以 `auth` 失败（`Codex exited with code 1.`）。12-31 复核确认 `kado.env` 旧密钥请求 `POST /v1/responses` 返回 `401 invalid_api_key`（`GET /v1/models` 对任意密钥均返回 200，不能作有效性证据；同一密钥 12-29 16:40 仍成功）。12-31 12:06 用户提供新密钥，备份旧文件为 `kado.env.bak-20261231` 后更新并重启 worker；失败计数 2/3 未暂停，旧任务不自动重放。
- **本地验证**：新凭据下任务 #3（1729 × 37 + 45）`succeeded`，耗时 20.2 秒，占额 1 次，模型返回 `63518`（真值 `64018`，链路成功但模型大数乘法算错）；任务 #4（19 × 27 + 6）`succeeded`，返回 `519` 正确。
- **真实 Slack 私信（I15 实联）**：12-31 12:09 用户发送两条私信。任务 #5（23 × 18 + 9）`succeeded`，耗时 18.1 秒，回复 `423` 与独立计算一致；任务 #6（`vardnox` 倒序）`succeeded`，耗时 17.5 秒，回复 `xondrav` 与独立计算一致。两条均按 回执（`Task #N · 已入队（queued）`）→ 进展（`Task #N · 执行中`）→ 终态（`Task #N · succeeded` + 正文，`display_kind=full`）顺序投递到各自原线程，`deliveries` 记录均为 `sent`，`slack_messages.delivery=sent`，原线程各一终态。
- **账本与状态**：2026-12-31 UTC 日 used=4（#3–#6 各 1 次），`failure_count=0`，`policy_days` 12-30 used=2 保留；SQLite `integrity_check` 为 `ok`；桥接 `connected`、worker `running`。
- **结论**：安装版的真实 Slack 收件、回执、进展、终态与只读 `状态` 查询，以及真实 Kado 模型成功路径（I15 实联）已实测通过。仍未验证：真实免费模型切换（M09/M11/M16）、真实平台只读连接（P07）、主机级隔离（X04/X05）、X06 全链路、F01–F11 业务样本与 D14 实际移交。

## 主机资源限额验证（X05 部分，2026-12-31）

- **实现**：新增可选 `[limits]` 配置（`memory_max_mb`、`cpu_quota_percent`、`tasks_max`、`nofile`、`fsize_mb`、`log_interval_seconds`、`log_burst`，默认值与范围见 README），由 `vardnox/core/limits.py` 校验并渲染进 systemd 用户单元：`MemoryMax=`、`CPUQuota=`、`TasksMax=`、`LimitNOFILE=`、`LimitFSIZE=`、`LogRateLimitIntervalSec=`、`LogRateLimitBurst=`，并固定 `OOMPolicy=continue`。`check`、`service install` 与 worker 启动/每轮配置复核都会拒绝非法值；`init` 默认配置包含该表。新增 3 项单元测试（`tests/test_service.py`），受影响 73 项测试通过（10 项跳过）。
- **主机实测**：`vardnox-test` 隔离实例 `~/.local/state/vardnox-x05-20261231`，venv 安装当前工作区包，受控 harness 替身（只响应 `--version`/`exec --help` 与按任务名执行 CPU/内存/进程/磁盘/日志/时间动作），unit 经 `service install` 安装并 active。配置 `memory_max_mb=128`、`cpu_quota_percent=25`、`tasks_max=32`、`nofile=256`、`fsize_mb=4`、`log_interval_seconds=5`、`log_burst=20`；`systemctl --user show` 读回 `MemoryMax=134217728`、`CPUQuotaPerSecUSec=250ms`、`TasksMax=32`、`LimitNOFILE=256`、`LimitFSIZE=4194304`、`LogRateLimitBurst=20`、`OOMPolicy=continue`。
- **逐项结果**（受控替身，非真实模型）：
  - 基线 `OK` 任务 `succeeded` 0.1 秒。
  - CPU：8 秒忙循环任务 `succeeded`（8.1 秒），cgroup `usage_usec` 增量 2.04 秒（约 0.25 核，与 25% 配额一致），`nr_throttled` 增加 81。
  - 内存：替身分配约 128MB 触发 cgroup OOM，内核日志显示仅杀死替身进程（`anon-rss:128000kB`）；`OOMPolicy=continue` 下 worker 未被连带杀死，任务 `failed`/`process_exit`（`Codex terminated by signal 9.`），随后 worker 按既有失败退出与 systemd 30 秒重启策略恢复。
  - 进程：替身 fork 到第 28 个子进程后被 pids controller 拒绝（`forks_ok=28`，加 worker/`_wait`/替身共 32 = `TasksMax`），任务 `failed`/`process_exit`。
  - 磁盘：替身写 20MB 文件在 4,194,304 字节被拒（`Errno 27 File too large`），残留文件恰为 4MB，任务 `failed`/`process_exit`。
  - 日志：替身经 `systemd-cat` 写 300 行，journal 实际收录 61 行（另一轮 118 行），其余被单位日志限速抑制（配置 20 条/5 秒；用户 journal 未出现 `Suppressed` 提示行）。
  - 时间：`timeout_seconds=12`，替身睡 60 秒，任务 12.0 秒 `failed`/`timeout`，进程组被终止，无残留进程。
  - 请求/页数/输出上限：属应用级限额（`max_requests`、`max_bytes`、`max_items`、浏览器 `max_pages`/`max_actions`、远端响应 1MB、回复截短），由既有离线用例覆盖，本次未在主机重测。
  - 收尾：卸载 `vardnox.service` 并删除测试文件（`big.bin`、`proc-note.txt`、`disk-note.txt`），无残留进程或单元，其他验收服务未受影响。
- **边界**：本项只覆盖 X05 的主机资源限额（受控替身、单 worker 单元）。X04 要求的按角色独立身份、子进程经限定接口提交结果、跨任务越权提交拒绝与缺隔离时拒绝启动仍未实现；入口与 worker 资源独立保留未在同一实例实测（测试机桥接为独立进程/单元）。

## 已知限制与后续

- 发布辅助核验/观察账本保存在 `home/runtime/publish/ledger.json`（单 worker 串行写入），未新增 SQLite 表；如后续需要多进程或审计查询可迁移入结构版本 7。
- `publish.reconcile@1` 的网络只读查询需显式配置 `[delegation] allow_network = true` 与 `publish_endpoints` 来源白名单；仅 GET、不跟随重定向、不带凭据。
- 真实免费模型切换（M09/M11/M16）、真实平台只读连接、按角色身份隔离（X04）、X05 的请求/页数/输出主机实测与 X06 完整串联仍为未验证项；不因离线通过或部分主机验证而宣称已验收。
- 原计划 11 个业务样本（F01–F11）与实际移交 D14 未在本轮执行。
