# 通用自主执行与任务委派 · 验证记录

2026-12-30 · 基线 `8e8dbaf` + 本轮工作区改动。对应[产品需求](delegation-product.zh-CN.md)、[技术设计](delegation-design.zh-CN.md)、[开发计划](delegation-plan.zh-CN.md)、[验收用例](delegation-tests.zh-CN.md)。

**结论摘要**　P0–P3 的离线实现与自动化验收已完成；2026-12-31 在 `vardnox-test` 隔离实例补做真实环境验收：真实 Slack 收件、回执、进展、终态、只读 `状态` 查询与真实 Kado 模型成功路径（I15 实联）通过，详见“真实环境验收”；主机资源限额（X05 部分）与按角色身份隔离（X04，受控替身）已实现并实测；新增委派只读网页采集能力 `web.fetch@1`（静态 HTTP）与 `web.browse@1`（真实 Chromium 执行 JavaScript），完成隔离步骤、真实公网与动态页验证。真实免费模型切换、真实平台只读连接与 X06 全链路仍未验证。未切换生产调度、未进行真实收费或发布。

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
| P1-08 复用与周期 | 离线 PASS | 保存方案、从周期委托生成规则、手动/定时统一业务键去重、暂停/恢复/移除、基线比较与迟到窗口。 | F01–F11 业务样本见[业务样本验证记录](business-samples-validation.zh-CN.md)。 |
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
- **结论**：安装版的真实 Slack 收件、回执、进展、终态与只读 `状态` 查询，以及真实 Kado 模型成功路径（I15 实联）已实测通过。仍未验证：真实免费模型切换（M09/M11/M16）、真实平台只读连接（P07）、X06 全链路与 F01–F11 业务样本。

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
- **边界**：本项只覆盖 X05 的主机资源限额（受控替身、单 worker 单元）。按角色身份隔离（X04）已在同日另行实现并实测，见下节；入口与 worker 资源独立保留未在同一实例实测（测试机桥接为独立进程/单元）。

## 主机级身份隔离验证（X04，2026-12-31）

- **实现**：新增 `vardnox/core/isolation.py` 与可选 `[isolation]` 配置（`enabled`、`step_launcher`、`model_launcher`、`step_home`、`model_scratch`），以及内部命令 `vardnox step-run`。启用后：委派能力步骤经 `step_launcher` 在独立低权限身份的子进程中执行（JSON stdin/stdout 协议，worker 严格校验并自行提交结果，拒绝 `task_id`/`approval`/`quota`/`destination`/`delivery`/`policy`/`limits` 等保留控制字段，违规记 `isolation_violation`）；Codex 模型调用经 `model_launcher` 以独立身份、干净环境运行，回复写入 `model_scratch` 下的临时目录（`1733`）；启动器、工作目录或 scratch 缺失时 `check` 失败且对应能力拒绝启动（`isolation_unavailable`），不回退到 worker 身份。`State` 打开数据库时将 `tasks/` 置 `0700`、SQLite 文件置 `0600`。新增 `tests/test_isolation.py` 13 项；全量 389 项测试通过（25 项跳过）。
- **测试环境**：`vardnox-test`；独立系统用户 `vnxstep`（uid 997）、`vnxmodel`（uid 995），既有浏览器角色 `vnxweb`（uid 999）；`/opt/vardnox-isolation/` 下 root 所有的 `run-step`（`sudo -n -u vnxstep env -i ... python3 -m vardnox step-run`）、`run-model`（`sudo -n -u vnxmodel env -i ... "$@"`）、`tamper-step`（伪造提交）与受控 harness 替身 `fake-codex`；实例 `~/.local/state/vardnox-x04-20261231`；共享输入 `/var/lib/vardnox-x04/shared`（0644，vnxstep 可读）、`step/` 归 vnxstep、`scratch/` 归 worker。nftables 表 `inet vardnox_x04`：三个角色 UID 仅放行到 `127.0.0.1:18080`（受控只读接收器），其余出站全部 `drop` 并计数；`127.0.0.1:18081` 为禁止目标监听。
- **实测结果**：
  - 模型角色：普通聊天任务 `succeeded`；替身回报 `uid=euid=995`、cwd 为 `model_scratch/run-*` 临时目录，对数据库读/写、备份读/写、列出 worker home 全部 `PermissionError:13`。worker 为 uid 1000；数据库 `0600`、`tasks/` 与 home 均 `0700`。
  - 步骤角色：委派运行 #1（`file.read@1` → `publish.reconcile@1` → `report.render@1`）`succeeded`；生成的 `report.md` 与 `publish/ledger.json` 属主均为 uid 997；对账经 `GET http://127.0.0.1:18080/v1/records` 命中 `published`（接收器记录 1 次请求），文档正文经协议返回并提交到运行结果。
  - 越权提交：`tamper-step` 返回带 `approval=approved`、`task_id=1`、`quota`、`destination`、`status=succeeded` 的伪造响应 → 任务 `failed`/`isolation_violation`；`approvals` 0→0、`policy_days` 不变、`call_attempts` 不变、旧任务与旧运行记录逐项一致，仅产生一条正常的 `task_failed` 计数事件（失败计数 1，未产生任何审批/额度/目的地变更）。
  - 关闭隔离：`step_launcher` 指向不存在路径 → 委派任务 `failed`/`isolation_unavailable`；`model_launcher` 缺失 → worker 以 rc=1 退出并报 `Isolation model launcher is missing or not executable`，聊天任务保持 `queued` 未被以 worker 身份执行。
  - 角色探针：`vnxstep`/`vnxmodel`/`vnxweb` 真实 UID 分别 997/995/999；三者读/写数据库与备份、列 home 均 `PermissionError:13`；访问禁止目标 `127.0.0.1:18081` 与 `198.18.0.3:80` 全部超时，nft 丢弃计数分别 +4/+7/+4 包，禁止监听收到 0 次连接；`vnxstep` 与 `vnxweb` 访问允许接收器返回 200，`vnxmodel` 被丢弃（`URLError`）；三者 `sudo -n true` 均 rc=1（无管理员权限）。
  - 收尾：删除 nft 表、停止接收器，无残留进程；其他验收服务未受影响。
- **边界**：模型角色使用受控 harness 替身，未消耗真实模型；委派的 `model.analyze@1` 与 HTTP 模型传输仍在可信 worker 进程内执行（未拆为独立传输子进程）；受限浏览器模式沿用既有 `[browser] command`（vnxweb）启动器；步骤输出目录归步骤身份私有（`report.md` 在 `step_home` 下 0700 目录，正文随运行结果返回）；worker 崩溃时 `model_scratch` 临时目录未做自动回收；X06、F01–F11 与 P07 真实平台仍未完成。

## 网页采集能力（web.fetch@1，2026-12-31）

- **实现**：能力目录新增 `web.fetch@1`（`vardnox/core/web_fetch.py`），供委派步骤做受控只读 HTTP(S) GET。需 `[delegation] allow_network = true`；未列入 `[delegation] web_endpoints` 的目标仅允许公网 HTTPS 443（拒绝 IP 字面量、凭据、私网/环回/链路本地/元数据主机与私有后缀，DNS 解析须全部为公网单播）；`web_endpoints` 中显式批准的来源（如本机受控接收器）可用 HTTP 或私有地址。重定向最多 3 跳且逐跳按同一规则校验，越权即 `redirect_blocked`；不发送凭据、Cookie 或请求体。返回 `status`、`url`/`source_ref`、`title`、去标签纯文本 `text`（JSON/纯文本原样保留）、`sha256`、`fetched_at`/`observed_at`、`truncated`、`bytes`、`redirects`；原始响应上限 512 KB、文本上限 100,000 字符，字节计入运行预算；二进制内容 `unsupported_content`，非 2xx 状态作为数据返回（便于可用性类任务）。`[isolation]` 步骤子进程协议同步传递 `web_endpoints`。新增 `tests/test_web_fetch.py` 10 项（HTML 标题/正文提取、与 `json.parse@1` 组合、开关关闭拒绝、未批准目标各类拒绝、重定向放行与拦截、二进制与体积/预算上限、404 作为数据、配置校验、隔离步骤传递 `web_endpoints`）。
- **主机验证（隔离步骤 + nft 出口）**：`vardnox-test` X04 实例配置 `web_endpoints = ["http://127.0.0.1:18080"]` 并重跑 `x04_setup.sh`。经 `vnxstep` 隔离步骤执行 `web.fetch@1` 抓取允许接收器 `/page.html`：任务与步骤 `succeeded`，返回标题「X04 页面」、正文含 `X04WEB`、`source_ref=http://127.0.0.1:18080/page.html`、`status=200`、`bytes=96`。重定向到禁止目标 → `failed`/`redirect_blocked`；未批准的本机 HTTP 目标 → `failed`/`https_required`；IP 字面量 HTTPS 目标 → `failed`/`invalid_url`；禁止监听收到 0 次连接。
- **真实公网验证**：测试机临时实例（非隔离、`allow_network = true`、无 `web_endpoints`）经委派步骤抓取 `https://example.com/`：`succeeded`，标题 `Example Domain`，状态 200，`source_ref=https://example.com/`，正文 577 字节。
- **边界**：仅做静态 HTTP GET（不执行 JavaScript）；动态渲染页面仍需既有 Slack 聊天路径的受控浏览器；DNS 校验后按主机名连接（与既有公开网页模式一致，未做连接级 IP 固定）；F01–F11 业务样本本身尚未逐项执行（能力已具备，真实数据源与样本待定）。

## 浏览器渲染采集能力（web.browse@1，2026-12-31）

- **实现**：新增能力 `web.browse@1`（`vardnox/core/browser_page.py`），复用既有受控公开网页会话（Playwright MCP + Chromium，经 `[browser]` 的 `command`/`args` 启动器，如 `run-browser` 降权到 vnxweb）。需 `[delegation] allow_network = true`、`[browser] enabled = true` 且配置启动器（如 `mode = "public_web"`）；URL 校验与 `web.fetch@1` 共用（公网 HTTPS 443 或 `web_endpoints` 白名单）；导航后等待动态渲染稳定、遇到登录墙停止、超时/错误映射为能力错误码（`login_required`、`not_found`、`navigation_error`、`empty_content` 等）；返回渲染后的 `text`、`title`、`url`/`source_ref`、`truncated`、`sha256`、`fetched_at`、`links`（最多 40）与 `rendered: true`，文本计入运行字节预算。会话目录经 `task_directory(..., isolated=True)` 管理，结束或崩溃后按既有回收逻辑清理进程组与输出目录。该能力与 `model.analyze@1` 一样由可信 worker 执行，浏览器子进程仍由配置的启动器以独立身份（vnxweb）运行。`WebSession` 增加可选 `url_validator`，默认行为不变。新增 `tests/test_web_browse.py` 4 项（渲染结果返回、开关/浏览器缺失拒绝、未批准 URL 在启动浏览器前拒绝、HTTP 错误映射）。
- **主机验证（真实 Chromium）**：`vardnox-test` X04 实例配置 `[browser] enabled = true, mode = "public_web", command = "/opt/vardnox-browser/run-browser"`（Playwright MCP + Chromium 1260，vnxweb 身份）并启用 nft 出口限制。受控接收器 `/dynamic.html` 的正文由脚本在 600ms 后计算生成（源码不含结果字符串）：`web.browse@1` 经委派步骤执行 `succeeded`，标题「X04 动态页」、渲染文本 `JS-42-RENDERED`、`rendered=true`、`source_ref=http://127.0.0.1:18080/dynamic.html`；同一 URL 用 `web.fetch@1` 静态抓取仅得到 `X04 动态页 loading...`（无 JS 结果）。任务结束后无残留 Chromium/Playwright 进程，禁止监听收到 0 次连接，接收器日志仅 `/dynamic.html` 与 `/favicon.ico`。`vardnox check` 通过。
- **边界**：`web.browse@1` 仅读取单页正文（不执行点击/输入等交互，交互仍走 Slack 聊天路径的 `web_action`）；`web.fetch@1` 仍为静态 HTTP GET；两者都未执行 F01–F11 具体业务样本。

## 已知限制与后续

- 发布辅助核验/观察账本保存在 `home/runtime/publish/ledger.json`（单 worker 串行写入），未新增 SQLite 表；如后续需要多进程或审计查询可迁移入结构版本 7。
- `publish.reconcile@1` 的网络只读查询需显式配置 `[delegation] allow_network = true` 与 `publish_endpoints` 来源白名单；仅 GET、不跟随重定向、不带凭据。
- 真实免费模型切换（M09/M11/M16）、真实平台只读连接（P07）与 X06 完整串联仍为未验证项；F01–F11 已用本地受控样本与替身模型经委派引擎执行（F02/F07 受控通过，其余 9 项部分通过，无受阻项；缺口与新增能力见[业务样本验证记录](business-samples-validation.zh-CN.md)），真实数据源与真实模型判断未验证；X04/X05 为受控替身主机验证，模型传输仍在 worker 进程内；`web.fetch@1` 为静态 HTTP GET、`web.browse@1` 为浏览器单页渲染（无交互）；不因离线通过或部分主机验证而宣称已验收。
- 原计划 11 个业务样本（F01–F11）已用本地受控样本执行，见[业务样本验证记录](business-samples-validation.zh-CN.md)。
