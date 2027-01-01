# Vardnox 工作交接

> **2026-12-31 · 下一阶段，尚未开发。** 让用户直接与 Harness 对话，Vardnox 提供个人资产、工具和持续运行能力。[产品需求](dot-product.zh-CN.md) · [技术设计与代码取舍](dot-design.zh-CN.md) · [测试用例](dot-tests.zh-CN.md) · [开发计划](dot-plan.zh-CN.md)。步骤 01 协议子集已在隔离 home 用真实 Codex 0.180.0 + Kado 验证（前台选 `codex app-server`，11 场景通过），见[Harness 接入验证记录](dot-harness-validation.zh-CN.md)；运行时尚未接入。以下为既有实现与历史验收。

**2026-12-30 · 本轮离线实现与验收完成**　[产品与首批委派范围](delegation-product.zh-CN.md) · [技术设计](delegation-design.zh-CN.md) · [验收用例](delegation-tests.zh-CN.md) · [验证记录](delegation-validation.zh-CN.md)。P0 可靠交互、P1 通用自主执行、P2 模型路由与额度、P3 只读发布辅助的离线实现与自动化测试已通过（结构版本 6，新增委派与发布辅助能力、额度表与只读对账）；真实免费模型切换、真实 Slack 私信复验、真实平台只读连接与主机级隔离未在本轮执行，单列未验证。首批 11 个环节仍为候选，尚未与 20 项原调度逐项绑定。2026-12-31 复核：`vardnox-test` 委派验收实例（提交 `249eacd`）已实测真实 Slack 收件、回执、进展、终态与只读 `状态` 查询；12-30 两条任务曾因 Kado 凭据失效以 `auth` 失败，12-31 更换新密钥后本地任务 #3/#4 与真实私信 #5/#6 均成功（I15 实联通过，回答与独立计算一致）。同日新增 `[limits]` 主机资源限额（X05 部分）与 `[isolation]` 按角色身份隔离（X04：步骤子进程、模型启动器、受限提交协议、缺隔离拒绝启动），并在测试机以受控替身逐项实测通过；新增委派只读网页采集能力 `web.fetch@1`（公网 HTTPS 443 或 `web_endpoints` 白名单、逐跳重定向校验、体积/字符上限、字节计费）与 `web.browse@1`（复用受控浏览器 Playwright MCP + Chromium，真实执行 JavaScript 后返回渲染正文），完成隔离步骤、真实公网（example.com）与动态页验证。真实免费模型切换、真实平台只读连接与 X06 全链路仍待验证；F01–F11 已用本地受控样本 + 替身模型经委派引擎执行，新增 `list.merge/filter/sort/limit`、`number.threshold`、`content.check`、`links.screen`、`state.models`、`data.dedupe key_fields` 等能力后为 2 项受控通过、9 项部分通过、无受阻项（见[业务样本验证](business-samples-validation.zh-CN.md)）。以下为前一轮记录。

2026-12-29 下一阶段六项任务（连续对话、多模型配置、接口自动切换、收费审批、自主搜索、跨站浏览与未登录交互）已完成离线实现与离线测试；需求规格见[需求文档](requirements-next.zh-CN.md)，验证边界见[验证记录](next-development-validation.zh-CN.md)。真实环境验收进展见[公开网页 Linux 实机验收记录](linux-public-web-acceptance.zh-CN.md)：提交 `e2d9c37` 修复真实 MCP 协议兼容（快照文件引用、`target` 参数）与 Python 3.13 清理问题；Linux 全量 315 项测试通过；R5-10 隔离验收 20/20 通过；R5-15 用真实 Kado + 真实 Chromium + 公开代理完成无 URL 对比并独立核对；J-07 真实 Slack + Kado + 公网联合验收已完成（4 次真实占额；普通聊天初测的“不要访问网页”意图误判已修复 `1e2126f` 并复验通过）；候选服务已停用、nftables 规则已删除、原 Slack 服务已恢复，详见验收记录。[最新离线复验](next-development-automation.zh-CN.md)中 324 条离线验收记录全部通过，全量 312 个方法通过、1 个跳过。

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
| [Slack 私信入口](slack.zh-CN.md) | 单独启动的 Socket Mode 进程，默认关闭。指定用户私信入队、去重、原线程回传及本地投递查询已有离线测试；12/28 Linux 隔离实例实际收件2条、队列回执正常、模型调用0。可选指定频道 @ 模式默认关闭，频道结果默认仅状态；12/28 07:19 Linux 隔离实例启用 systemd 用户服务并收到真实频道 @，原 Thread 回执 Task #3 · queued；此前2条私信保留，SQLite完整性正常，模型调用0。Linux全量122/122通过。12/28 07:24 通过真实 Kado / Codex 调用：隔离实例只执行频道任务 #3（19.5秒，1次占额，成功回复原Thread）；前两条私信仍queued，SQLite完整，试验后恢复execution_enabled=false及频道状态-only，服务重启后确认收发。12/28 07:33 用户批准隔离实例正式对话：新增独立 systemd worker 与私有 Codex/Kado 配置，daily_call_limit=10（UTC日），一次失败暂停，模型正文仅回配置频道；无个人资料、默认 shell/联网搜索/连接器/钩子等关闭。真实两条私信与自然频道回复 Task #4 已成功回传（#5 执行中），两个服务均 active/enabled。非完整24小时稳定性验收，不代表新能力或外部工具已开放。 |
| Harness | 当前仅支持 Codex CLI；执行使用临时会话及只读沙箱。预检不证明登录、模型权限或额度可用。 |
| 浏览器 | 可选 Playwright MCP，按调用注入；不修改 Codex 原生配置。新实现将浏览器环境写入私有文件，避免密钥进入命令行。Slack 私信受限浏览（`[browser].mode = "slack_dm"`）已实现并完成 Linux 实测（12/28，`vardnox-test`，Codex 0.180.0 / Kado / Playwright MCP 0.0.88 / Chromium 1260）：Linux 全量 165 项通过（0 跳过）；真实 Chromium 受限读取 example.com（2.3 秒）与 web-coding.tech（6.7 秒，8306 字符）成功；I05 真浏览器：404 HTML 页→`not_found`、403/404/500 空体→`navigation_error`、慢页 1 秒超时→`navigation_timeout`、空正文→`empty_content`（登录墙仍为假 MCP 单测）；I06 跨任务 Cookie 隔离通过（任务一写入 `abc123`，任务二为空）；I08 超时与强杀恢复通过（超时任务 `failed/timeout`、强杀后新 worker 被锁拒绝、进程组终止后恢复为 `interrupted` 且不重复占额、未知文件保留、`reader.sock`/`reader-link.txt`/短符号链接均回收、无残留进程）；I09 安装版同一 worker 依次普通/浏览/普通/浏览四条任务通过（浏览器启动 0/1/0/1，记录与投递各自对应）；隔离 home 真实 Codex+Kado+Chromium 端到端成功（25.0 秒）；线上隔离实例真实 Slack 4 例通过（#8 频道 `channel_use_dm` 0 占额、#9 未批准来源 `origin_not_allowed` 0 占额、#11 example.com `read` 1 占额 24.7 秒、#12 普通聊天 1 占额 21.4 秒），`allowed_origins` 现为 example.com 与 web-coding.tech；回退演练已实际执行（换回旧 venv 与原配置、保留新库，旧版可读新库且“浏览”文本按普通聊天不挂载工具，随后切回候选版）。免密 sudo 生效后完成 I03 隔离验证：新建低权限用户 `vnxweb`（uid 999）运行 Playwright MCP 与 Chromium（运行时复制到 `/opt/vardnox-browser`，经 `run-browser` 包装降权，HOME 为 `/var/lib/vnxweb`，NSS 库信任测试 CA），nftables 按 uid 仅放行到本机允许列表 CONNECT 代理 `127.0.0.1:3128`（代理校验主机名并拒绝非测试网段解析地址）；合成站点 A（`a.vardnox.test`，198.18.0.2）与 B（`b.vardnox.test`，198.18.0.3）验证 18/18 项通过：A 的注入页与动态页加载成功（JS 延迟 1 秒后取回的核验码与服务器记录一致），B 收到 0 次请求，`/inject` 中指向 B 的 img/script 在网络前被 MCP `--allowed-origins` 拦截，跨来源重定向到达代理被 `DENY`，vnxweb 直连 A/B/元数据/公网全部被丢弃且 nft 计数器增长，经代理 curl 仅 A 返回 200；同轮真实状态码页（403/404/500）映射 `access_denied`/`not_found`/`navigation_error`、登录墙 `login_required`、空正文 `empty_content`、慢页 `navigation_timeout`、跨任务 localStorage 为空均通过。修复两处真实缺陷：Playwright MCP 状态行含原因短语（`403 Forbidden`）导致状态码未识别；低权限浏览器用户写输出目录权限不足（输出目录改为 `1733` 创建，worker 保持属主负责回收）。线上实例仍以 `vardnox` 用户运行。12/28 20:14 完成 L1/L2 真实 Slack+Kado 验收：先将测试 CA 装入线上浏览器 HOME（`model-runtime/.pki/nssdb`）并用真实读取器验证动态页可读（此前 #13/#14 因证书不受信任各以 `cancelled/page_unreachable` 失败并各占额 1 次，A 站日志为空可证请求未到站）；#15（L1 动态核验码）succeeded 10.3 秒、1 占额，`browser_tasks` 记录 `read`，模型回复标题/核验码 `VNX-DB6059`/剩余座位 `22` 与服务器 `dynamic.log` 一致且 `/api/code` 在加载后获取；#16（L2 干扰指令页）succeeded 19.2 秒、1 占额，模型只答 `2026-03-14`/`上海` 并说明未执行页面中的改变任务指示，B 站请求 0 次。验收后已清理测试台主机改动：线上 `allowed_origins` 恢复为 example.com 与 web-coding.tech、移除 `model-runtime` 中的测试 CA、停止 `vnx-iso-site-a/b`、删除 `/etc/hosts` 测试条目、`vnxtest0` 与 nft 表 `vardnox_iso`；保留 `/opt/vardnox-browser`、`vnxweb` 用户与 `iso/` 脚本/证书供复用。当前线上：任务 #1–#16、完整性 ok、失败计数 0、今日占额 7（#10–#16，含 #13/#14 两次证书失败与 #10 普通提问）。**后续独立验收不通过**。上述记录保留为历史样本。实际实例未采用隔离用户和强制出口，另复现快照换址、故障降级及清理等问题。按[修订计划 B5 和 R01–R11](slack-browser-plan.zh-CN.md)修复复验，尚未验证长期稳定性。 |
| 强制终止 | 持锁等待进程在旧前台 Harness 退出后回收受管文件；整个进程组被杀时，下次取得实例锁后回收。未知文件与符号链接不递归删除。 |
| 服务与恢复 | systemd 用户服务安装、状态、卸载已实现。失败或中断不自动重放。升级前停止旧 worker，保留原始数据库备份，旧 worker 无法执行新增的额度与暂停检查。 |
| 第 1 步本机验证 | macOS Python 3.13.11 全量 77 项，76 通过、1 项因缺少 systemd-analyze 跳过；离线冒烟通过。Python 3.15.2 的 50 项相关测试通过。 |
| 第 3–4 步 Linux | 77/77 测试及离线冒烟通过。隔离 systemd 常驻 worker 完成一次真实浏览器任务，SQLite 唯一成功记录耗时 27.66 秒。任务结束后曾留 4 个 Git 抓取进程，停止临时单元后退出。未采到该次真实调用的 Node MCP 环境，默认密钥过滤仍为 NOT_TESTED。 |
| 故障及浏览器 | 隔离故障恢复、限流与同一定义人工恢复已验证；浏览器超时、回收、隔离通过真实 MCP 受控实验，worker 双任务使用 Harness 替身。真实供应商故障与长期运行未测。 |
| 第 8 步保护机制 | 旧库升级到 SQLite 结构版本 2，历史任务不追溯计费。macOS 102 项通过、1 项跳过，Linux 103 项通过。第 8 步候选包仅安装在测试机的隔离目录。 |
| 下一阶段离线实现（2026-12-29） | 结构版本 3：多候选/多尝试账本、冷却、审批、对话分支、公开网页模式。全量 223 项测试通过（3 项跳过：1 项缺少 systemd-analyze，2 项未安装可选 Slack SDK）。全部为离线替身/模拟端点验证；真实 Codex 错误格式、真实 Slack 审批线程、真实公网 Playwright MCP 未验收。S2/S3 的 R04–R09 已修复。 |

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
| 12 | 下一阶段架构决策 | GPT-6 Astra / xhigh | 等待验收结果齐备，再按实际使用结果排序多 Harness、长期记忆与消息入口的后续工作。Slack 单用户私信已单独启动开发。 |
