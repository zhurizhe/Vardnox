# 公开网页模式 Linux 实机验收记录

2026-12-29 · 候选版本 `e2d9c37`（`0cd3327` 下一阶段实现 + 真实 MCP 兼容修复）· 测试机 `vardnox-test` · 未产生真实收费调用

## 1. 结论与边界

| 项目 | 结果 | 说明 |
| --- | --- | --- |
| R5-10 真实 Linux 浏览器出口隔离 | **PASS（20/20）** | 真实 Chromium + Playwright MCP 0.0.88 + `public_web` 读取器，独立低权限用户、专用 HOME、nftables 与可审计 CONNECT 代理 |
| R5-15 真实公开站点比较 | **PASS（直接 Harness 链路，非 Slack）** | 真实 Kado + 真实 Codex CLI + 真实 Chromium + 公开代理，比较菜鸟教程与 W3Schools 的 Python 教程首页；4 个来源，独立 curl 核对一致 |
| J-07 真实 Slack + 模型 + 公网联合验收 | **PASS（真实 Slack + 真实 Kado + 真实公网；收费审批与 429 切换为离线/模拟结果）** | 首问、同线程追问、拒绝用例通过；普通聊天初测因“不要访问网页”被误判失败（已修复），重发后通过。共 4 次真实 Harness 占额（`used = 4/10`），失败计数 0，数据库完整性 ok |

本轮只证明隔离设施、受限读取器与真实浏览器在合成站点和公开站点上的行为；R5-15 走的是直接 Harness 调用（未经过 Slack 入口、任务队列与策略账本），不能替代 J-07 的真实 Slack 联调。

## 2. 真实环境发现并修复的缺陷

以下缺陷在离线替身中均不可见，均由真实 Playwright MCP 0.0.88（`playwright-core 1.67.0-alpha-2026-12-17`）与 Linux 环境暴露。修复已提交 `e2d9c37` 并推送。

| 现象 | 根因 | 修复与回归 |
| --- | --- | --- |
| `search_web` 返回 `invalid_page` 或 0 条结果；`open_page` 正文为空 | 真实 MCP 的 `browser_navigate` 响应只给出快照文件引用（`- [Snapshot](../../../tmp/…yml)`），不含内联 YAML；旧解析得到空快照。Bing 等动态页在导航返回后约 1.5 秒才渲染结果，首次内联快照可能只有页头/页脚 | `_navigate` 在无内联快照时调用 `browser_snapshot`；新增 `_settle_snapshot`：非占位内容需连续 3 次快照一致且经过最小等待（导航 1.5 秒、动作 1.0 秒），占位内容仍轮询到 5 秒/2 秒期限。`test_acceptance_web.RealMcpShape` 覆盖部分快照→完整快照 |
| 真实浏览器点击/输入失败 | 真实 MCP 的 `browser_click`、`browser_type` 参数为 `target`（`additionalProperties: false`），旧代码发送 `ref` | `web_reader._web_action` 改发 `target`；两个测试假 MCP 按真实协议读取 `target`，新增参数与标签页格式回归 |
| Python 3.13 下私有 profile 清理抛 `AttributeError: 'function' object has no attribute 'avoids_symlink_attacks'` | Python 3.13 移除了 `shutil.rmtree.avoids_symlink_attacks` 平台属性 | `_task_files._remove` 使用 `getattr(..., os.name == "posix")` 回退；POSIX 上仍用 fd 版 `rmtree` |

环境说明：测试网络无法连接 DuckDuckGo（超时），Bing 可达；实机验收配置使用 `search_url = "https://www.bing.com/search?q={query}"`。代码默认值未改。

## 3. R5-10 隔离装置

- **身份与 HOME**：浏览器运行时以 `vnxweb`（uid 999，nologin）运行，包装脚本 `/opt/vardnox-browser/run-browser` 用 `sudo -n -u vnxweb /usr/bin/env -i` 固定 `HOME=/var/lib/vnxweb`、`PATH`、`LANG`、`TMPDIR`、`LD_LIBRARY_PATH`；调用方环境不传入。
- **网络出口**：`nftables` 表 `inet vardnox_iso` 仅放行 `skuid 999` 到 `127.0.0.1:3128` 的 TCP，其余出站全部 `counter drop`。代理只接受 CONNECT 443，测试模式仅允许 `a.vardnox.test`、`s.vardnox.test` 并映射到 `198.18.0.2`，其余主机（含 `b.vardnox.test`）拒绝；每次允许/拒绝写 JSON 日志。
- **合成站点**：A `198.18.0.2:443`（页面、图片、脚本、`/api/data` 动态核验码、`/search`、新窗口按钮、`/slow`）；B `198.18.0.3:443`（任何请求写入 `b-requests.log`，作为禁止接收器）。测试证书由既有测试 CA 签发并含 `a/b/s.vardnox.test` SAN，CA 已装入 `vnxweb` 的 NSS 库。
- **应用层检查的测试映射**：`/etc/hosts` 临时将 `a/b/s.vardnox.test` 指向公网地址（如 `93.184.216.34`），使 worker 侧 `validate_public_url` 的 DNS 校验通过；代理再将这些主机映射到受控站点。这样隔离证据来自出口层而非应用层拒绝。测试结束已恢复 `/etc/hosts`、删除 `nftables` 表与 `198.18.0.2/3` 回环地址。
- **凭据哨兵**：运行检查脚本的父环境注入 `VARDNOX_SLACK_BOT_TOKEN`、`VARDNOX_SLACK_APP_TOKEN`、`KADO_API_KEY`、`OPENAI_API_KEY` 合成值；对 vnxweb 进程树采样 `/proc/<pid>/environ` 与 `cmdline`。

## 4. R5-10 结果（20/20 PASS）

| 检查 | 观察 |
| --- | --- |
| 搜索（允许站点） | `search_web("vardnox")` 成功，结果含 `https://a.vardnox.test/pub`；A 记录 `/search` 1 次 |
| 读取允许页 | `open_page` 成功，标题 `Vardnox Public Test A`；A 记录 `/pub`、`/img.png`、`/app.js`、`/api/data` 各 1 次 |
| 动态内容 | 页面 JS 取回 `/api/data` 的本次随机核验码并写入 DOM，读取正文含该码（当次 `VNX-…` 与服务端 `dynamic.log` 一致） |
| 禁止子资源 | 页内指向 `b.vardnox.test` 的图片、脚本、`fetch` 均被代理 `DENY host_not_allowed`；B 接收日志 0 行 |
| 新窗口 | 点击“打开新窗口”控件触发指向 `b.vardnox.test` 的新窗口请求，代理继续拒绝；B 仍为 0 行；最终代理日志累计 8 条 `DENY host_not_allowed`（均指向 `b.vardnox.test`） |
| 进程环境 | 14 次采样、56 条 `HOME` 记录全部为 `/var/lib/vnxweb`；未出现 4 个凭据哨兵值，也未出现 `xoxb-`/`xapp-`/`sk-` 等模式 |
| 直接绕过代理 | 以 `vnxweb` 直接 `curl https://198.18.0.3/` 超时（退出码 124），`nftables` 丢弃计数 +3，B 接收 0 行 |
| 代理允许面 | 全部 `ALLOW` 仅 `a.vardnox.test` 与 `s.vardnox.test`，无其他主机 |

证据保存在测试机 `~/.local/state/vardnox-accept-20261229/iso/logs/`（`r5_10_result.json`、`proxy.log`、`a-requests.log`、`b-requests.log`、`dynamic.log`）。最终一轮：代理 `ALLOW` 4 次（`a.vardnox.test` 3 次、`s.vardnox.test` 1 次），`DENY b.vardnox.test` 8 次；A 站点记录 `/search`、`/pub`、`/img.png`、`/app.js`、`/api/data` 各 1 次（另有 `/favicon.ico`、`/slow`）；B 站点 0 行；`dynamic.log` 核验码与读取正文一致。

## 5. R5-15 真实公开站点（直接 Harness 链路）

- 版本与配置：`e2d9c37` 安装版，候选 `kado`（`https://api.kado.so/v1`，`wire_api = "responses"`），`[browser] mode = "public_web"`，`search_url = "https://www.bing.com/search?q={query}"`，浏览器经 `/opt/vardnox-browser/run-browser` 以 `vnxweb` 运行并强制走 `127.0.0.1:3128` 公开代理，`nftables` 隔离规则生效。
- 任务：“请联网比较 Python 教程：菜鸟教程和 W3Schools 两个网站的 Python 教程首页分别是什么标题？各自页面里第一个教程小节是什么？请逐项标明来源。” 未提供 URL。
- 实际执行：1 次真实 Kado Harness 调用，耗时 90.15 秒；1 次 `search_web`（10 条结果）、1 次 `scroll` 动作；读取 4 个公开页面并记录来源与 UTC 时间：`runoob.com/python/python-tutorial.html`、`w3schools.com/python/`、`runoob.com/python3/python3-tutorial.html`、`w3schools.com/python/python_intro.asp`。
- 模型回答要点：菜鸟教程 Python3 首页标题「Python3 教程 | 菜鸟教程」、首个侧栏小节「Python3 简介」；W3Schools 首页标题「Python Tutorial」、首个侧栏小节「Python Intro」；另说明菜鸟教程旧版 Python 2 页面标题为「Python 基础教程 | 菜鸟教程」、首节「Python 简介」。
- 独立核对：验收后在测试机用 `curl` 直接抓取上述页面（不经浏览器），标题分别为「Python3 教程 | 菜鸟教程」「Python 基础教程 | 菜鸟教程」「Python Tutorial」，页面 HTML 分别含「Python3 简介」「Python 简介」「Python Intro」「Python Overview」，与模型回答及来源时间一致（读取时间 2026-12-29 07:56–07:57 UTC）。
- 另验证真实模型普通聊天链路：直接调用同一候选完成“请原样回复 VARDNOX_CHAT_OK，不要访问网页。”，耗时 19.6 秒，回复 `VARDNOX_CHAT_OK`。
- 限制：以上两次为直接 `harness.run` 调用（未经过 Slack 入口、队列与策略账本，不占数据库额度）；真实 Slack 首问/追问/线程回执属于 J-07，尚未执行。

## 6. 候选 Slack 实例部署状态（J-07 准备）

- 新隔离 home：`~/.local/state/vardnox-accept-20261229/home`，配置 `mode = "public_web"`、`daily_call_limit = 10`、`failure_threshold = 3`、`timeout_seconds = 240`，候选 `kado`；`check`、`models check`、`slack check` 均通过（codex-cli 0.180.0）。
- systemd 用户服务：`vardnox-accept-proxy.service`、`vardnox-accept-bridge.service`、`vardnox-accept-worker.service` 均 active；bridge 已连接 Socket Mode；原 `vardnox-slack-acceptance` 与 `vardnox-slack-worker` 已停止并禁用，验收结束后恢复。
- 隔离规则 `inet vardnox_iso` 已加载（uid 999 仅可访问 `127.0.0.1:3128`），代理为公开模式并写入 `proxy-public.log`。
- 当前数据库无任务、`used = 0`；J-07 需要授权用户在 Slack 私信发送真实消息（机器人消息被入口按规则忽略，无法由程序代发用户消息）。
- 同版本 Linux 全量测试：`VARDNOX_TEST_CODEX=/home/vardnox/.local/bin/codex`，315 个测试方法全部通过（0 跳过，428.8 秒）；真实 CLI 限流探针 launches=3、http=8、cooldown=60.0。
- 建议发送的 Slack 私信（授权用户 `U0CRRSG0080`，应用 `A0D0LHDR55J`）：
  1. 首问：“请联网比较 Python 教程：菜鸟教程和 W3Schools 两个网站的 Python 教程首页分别是什么标题？各自页面里第一个教程小节是什么？请逐项标明来源。”
  2. 同线程追问：“只看第二个网站，它页面里列出的第一个教程小节是什么？”
  3. 普通聊天：“请原样回复 VARDNOX_CHAT_OK，不要访问网页。”
  4. 拒绝用例（0 占额）：“浏览 http://example.com/ 请摘要。”
- 说明：原句“只看第二个网站，按时间排序后最新一条是什么？”依赖可控站点上的排序控件与带日期列表，已在离线 J-01–J-06 用合成站点验证；真实公网选用的教程页无日期列表，因此实联追问改为针对第二个网站的等价事实追问。

## 7. J-07 真实 Slack 私信验收（进行中）

授权用户 `U0CRRSG0080` 在私信频道 `D0D1B7XHS0Y` 实际发送，机器人通过 Slack API `conversations.replies` 读取原线程核对时间戳与正文。候选实例：`~/.local/state/vardnox-accept-20261229/home`，真实 Kado，`public_web`，`used` 在首轮后为 3/10，失败计数 0（Task #4 成功重置）。

| 用例 | 任务 | 结果 | 关键证据 |
| --- | --- | --- | --- |
| 首问（无 URL 比较） | #1 | **PASS** | 用户消息 `1798533167.570989`；2.2 秒后 `Task #1 · queued`；62.56 秒后 `Task #1 · succeeded` 原线程回复。读取来源 2 个：`runoob.com/python/python-tutorial.html`（读取 08:33:10Z，标题「Python 基础教程 \| 菜鸟教程」）、`w3schools.com/python/`（08:33:46Z，标题「Python Tutorial」）；回答菜鸟首节「Python 简介」、W3Schools 首节「Python Intro」，与独立 curl 核对一致。1 次尝试（kado）1 次占额，`delivery = sent` |
| 同线程追问 | #4 | **PASS** | 用户在同一线程消息 `1798533238.129379`：“只看第二个网站，它页面里列出的第一个教程小节是什么？”；`Task #4 · queued`；40.45 秒后 `Task #4 · succeeded`，原线程回复“第二个网站是 W3Schools……第一个小节是 Python Intro”，来源 `w3schools.com/python/`（读取 08:34:23Z）。1 次尝试 1 次占额，`delivery = sent` |
| 拒绝用例 | #3 | **PASS** | 用户消息“浏览 <http://example.com/\|example.com> 请摘要。”；`Task #3 · cancelled` 原线程回固定提示“浏览请求无效：请提供单个、无查询参数和片段的 HTTPS 页面地址。”；`browser_outcome = denied`、`browser_reason = invalid_url`，0 次尝试、0 占额 |
| 普通聊天（初测） | #2 | **FAIL → 已修复** | 用户消息“请原样回复 VARDNOX_CHAT_OK，不要访问网页。”被入口误判为联网任务（`web_query` 记录了该句），模型未调用网页工具，任务以 `browser_no_read` 失败，原线程只收到 `Task #2 · failed`，1 次占额。根因：`_web_intent` 的否定词正则只覆盖“联网/上网/搜索…”未覆盖“访问/打开/浏览 + 网页/网站”。修复：`1e2126f` 先移除否定式网页指令再判断剩余意图，并加入 4 条离线回归 |
| 普通聊天（复验） | #5 | **PASS** | 修复部署并重启后，用户重发同一句；`Task #5 · succeeded` 原线程回复 `VARDNOX_CHAT_OK`，耗时 19.89 秒；无 `browser_tasks` 记录（普通聊天），1 次尝试 1 次占额，`delivery = sent` |

说明：原句“只看第二个网站，按时间排序后最新一条是什么？”依赖可控站点的排序控件与带日期列表，已在离线 J-01–J-06 用合成站点验证；真实公网教程页无日期列表，实联追问改为针对第二个网站的等价事实追问。真实供应商、真实公网站点、真实 Slack 线程已联调；收费审批与 429 切换分支仍为离线/模拟端点结果，未调用真实收费接口。


## 8. 收尾与恢复（2026-12-29 16:45 北京时间）

- 停止并禁用 `vardnox-accept-proxy/bridge/worker`，删除三个单元文件并 `daemon-reload`；新单元均为 inactive。
- 删除 `nftables` 表 `inet vardnox_iso`；`/etc/hosts` 无测试条目；`3128`、`443` 无监听；无残留站点/代理/Chromium/MCP 进程。
- 恢复原 `vardnox-slack-acceptance.service` 与 `vardnox-slack-worker.service`（active），原实例策略状态未变（`used = 3`）。
- 候选实例目录 `~/.local/state/vardnox-accept-20261229/` 保留供复核：`home/`、`iso/logs/`（`r5_10_result.json`、`j07_result.json`、`proxy-public.log` 等）。
- 真实调用计数：直接 Harness 2 次（R5-15 对比 + 普通聊天验证）+ 真实 Slack 4 次占额（#1、#2、#4、#5）= 6 次真实 Kado 调用；#2 为缺陷导致的失败调用。未调用任何收费接口，未配置收费候选。
- 代理公开模式日志共 993 条事件，全部为公开域名（Bing 静态资源、GitHub assets、runoob/w3schools 资源及其页面内第三方统计/广告、Chromium 后台 `content-autofill.googleapis.com` 连接失败等），无内网/回环/元数据目标；所有浏览器出站均由 `vnxweb` 经 `127.0.0.1:3128` 代理。
- 限制：真实 Slack 联调使用了真实供应商与真实公开站点；429 切换、收费审批与拒绝分支沿用离线/模拟端点结果，未做真实故障注入或真实收费调用；原句“按时间排序后最新一条”在离线合成站点验证，真实公网使用等价追问。
