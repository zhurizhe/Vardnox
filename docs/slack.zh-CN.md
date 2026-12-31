# 用 Slack 私信给 Vardnox 交任务

下文为既有使用说明。管理员免模型查询（`状态` / `状态 #ID`）、入队即回执、故障通知与委派入口已实现并通过离线测试，并在隔离验收实例完成真实 Slack + Kado 复验（2026-12-31）；行为规格见[新阶段产品需求](delegation-product.zh-CN.md)与[技术设计](delegation-design.zh-CN.md)，验证边界见[验证记录](delegation-validation.zh-CN.md)。

一个实例只接受指定工作区中一位用户发给指定应用的文字私信。回复回到原私信线程。私信主窗口默认连续对话：新消息会带上本地已确认并成功投递的最近问答作为上下文；回复某条消息的线程继承该根消息截至当轮的上下文，分支之间互不串话。发送 `新对话` 可重置当前分支（不删除历史任务、不写长期记忆）。频道仍默认忽略；可选的指定频道 @ 模式只在同一线程内连续，见下文。群聊私信、机器人消息、文件、编辑和删除事件均忽略。

默认关闭。启用后，**指定用户可以使用该实例的个人上下文、工具和调用额度，任务结果可能含个人资料并会发到 Slack**。只绑定你信任的账号和工作区。Slack 入口与本地 worker 是两个进程，已有 systemd 服务只管理 worker。

## 1. 安装可选依赖

在仓库根目录，使用运行 Vardnox 的同一个虚拟环境。已用 `scripts/install.sh` 安装且未改过安装路径时，可执行：

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/vardnox/venv/bin/python" -m pip install '.[slack]'
vardnox init
```

在自行创建且已激活的虚拟环境中用 `python -m pip install '.[slack]'`。这会安装 [Slack 官方 Python SDK](https://pypi.org/project/slack-sdk/)。基础安装、普通 worker 和 `slack status` 无需此依赖。

## 2. 创建专用 Slack App

1. 在 [Slack Apps](https://api.slack.com/apps) 选择 **Create New App → From a manifest**，选择工作区，粘贴 [slack-manifest.json](slack-manifest.json) 的 JSON，核对权限后创建。清单启用 [Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/) 和可输入消息的 Messages 标签，无需公网回调地址。
2. 在 **Basic Information** 记录 App ID。到 **App-Level Tokens** 生成仅有 `connections:write` 的 App-Level Token（`xapp-`）。
3. 在 **OAuth & Permissions** 安装到工作区，取得 Bot User OAuth Token（`xoxb-`）。两个令牌须来自同一应用。Bot 只需 [im:history](https://docs.slack.dev/reference/events/message.im/) 接收 `message.im`，以及 [chat:write](https://docs.slack.dev/reference/methods/chat.postMessage/) 回信。修改权限后重新安装。
4. 从 Slack 网页版工作区地址 `https://app.slack.com/client/T…/…` 取得工作区 ID，从自己的个人资料菜单复制成员 ID。不要用显示名或机器人的成员 ID。

## 3. 配置和检查

编辑同一实例的 `~/.vardnox/config.toml`（自定义目录用 `--home` 或 `VARDNOX_HOME`）。修改已有的表，旧实例缺少时再追加。替换以下占位值，先保留顶层 `execution_enabled = false` 做入队测试。

```toml
[slack]
enabled = true
app_id = "A..."
team_id = "T..."
user_id = "U..."
```

只给 Slack 进程注入令牌。不要把令牌写进配置、命令行参数、任务文本或代码库。下面的 Bash 示例隐藏输入，退出后变量随子 shell 清除。

```bash
(
  read -rs -p 'App token: ' VARDNOX_SLACK_APP_TOKEN; echo
  read -rs -p 'Bot token: ' VARDNOX_SLACK_BOT_TOKEN; echo
  export VARDNOX_SLACK_APP_TOKEN VARDNOX_SLACK_BOT_TOKEN
  vardnox slack check && vardnox slack serve
)
```

- `vardnox check` 仅做本地配置和 Harness 预检。
- `vardnox slack check` 联网调用 [auth.test](https://docs.slack.dev/reference/methods/auth.test/) 核对机器人及工作区，并通过 [apps.connections.open](https://docs.slack.dev/reference/methods/apps.connections.open/) 申请临时连接地址。不会发消息。成功仍需实测应用 ID、用户 ID、订阅及收发权限。
- `vardnox slack serve` 在前台收发，每个数据目录只能运行一个。修改 `[slack]` 后须重启。按 Ctrl+C 停止收发，已入队的任务会保留。

## 4. 先验证入队，再启用执行

1. 用指定用户给应用发一条无敏感内容的私信。保持 worker 关闭时，应在原线程看到 `Task #… · queued`。另开终端运行 `vardnox slack status` 查看最近 30 条 Slack 任务，再用 `vardnox status ID` 查看本地详情。即使执行关闭，已启动的 Slack 入口仍可入队。
2. 只测收发时，用 `vardnox cancel ID` 取消这条排队任务。原线程应收到 `cancelled`，无需模型调用。
3. 要运行真实任务，先用 `vardnox status` 检查所有排队任务并确认个人上下文、工具和额度。开启顶层 `execution_enabled = true`，另开终端运行 `vardnox work --execute` 或使用已有 worker。每条私信都走同一套串行调度、失败暂停与日预算。用 `vardnox policy status` 查看阻断原因。Slack 无法修改策略或启动 worker。

## 5. 可选：在指定频道接收 @Vardnox

默认不接收任何频道消息；私信仍按原逻辑工作。

1. Slack App 的 Event Subscriptions 中增加 [app_mention](https://docs.slack.dev/reference/events/app_mention/)，核对新增 Bot Scope 仅为 `app_mentions:read`，保留 `message.im` 和已有权限，重新安装 App。
2. 将 App 加入目标频道（建议私有频道），在配置中填写获准使用的频道 ID，不要添加频道历史读取权限。
3. 在现有 [slack] 表中添加以下字段，保持执行关闭做收发测试：

```toml
channel_ids = ["C..."]
channel_results = false
```

只有配置中的指定用户在允许的频道明确 @ 此应用时才入队，回复原 Thread（已有 thread_ts 则沿用）。机器人消息、其他用户、未列入的频道及 Slack Connect 外部共享频道事件忽略，避免无限循环。同一线程内连续对话（只读取该线程已投递的问答），不同线程互不串话；新 @ 开启新线程。移除频道后不会继续向它投递已记录的待发回执。

频道中的成功任务默认只回状态和编号，模型正文保留在本地，避免个人上下文泄露。**仅在确认频道所有成员有权看到该实例的任务结果、私有上下文和工具权限后**，可为已明确允许的频道设置 `channel_results = true`；公开频道建议使用只包含公开资料的独立实例。私信的成功正文回传不受该选项影响。测试时须保持 `execution_enabled = false`，确认入队、原 Thread 回执及去重后再决定是否启用 worker。

## 6. 可选：在私信里读取指定网页（受限浏览器模式）

**当前候选版未通过常驻试用验收。** 本节给出配置格式和目标行为。此前评审发现的 R04–R09（加载占位、调用记录重放、占额后 MCP 异常退出、无标题来源、旧库只读状态）已在离线回归中修复；真实环境与常驻试用仍需按[计划 B5 和第 5 节](slack-browser-plan.zh-CN.md)重验，完成前保持关闭。

默认关闭，且**不能与原有的全量浏览器注入同时用于 Slack 实例**。在 `[browser]` 中显式选择受限模式并列出精确来源；只开 `enabled = true` 而不写 `mode` 时，`vardnox check` 与 worker 都会拒绝启动，避免每次 Slack 调用都拿到完整浏览器工具集。

```toml
[browser]
enabled = true
mode = "slack_dm"
allowed_origins = ["https://example.com"]
# 与原有 [browser] 相同的命令与参数，例如本机已安装的 Playwright MCP：
# command = "node"
# args = ["/path/to/@playwright/mcp/cli.js", "--no-sandbox", "--executable-path", "/path/to/chrome"]
navigation_timeout_seconds = 30
idle_timeout_seconds = 60
```

- `mode = "slack_dm"` 要求 `headless = true`、`allowed_origins` 非空，且每个来源只是 `https://主机`（仅 443 端口、不带路径）。`args` 中禁止 `--save-session`、`--storage-state`、`--cdp-endpoint`、`--user-data-dir` 等扩大权限或保存状态的选项。`[browser.env]` 在受限模式下只接受非凭据的运行参数（`HOME`、`PATH`、`LANG`、`LC_ALL`、`LC_CTYPE`、`TZ`、`TMPDIR`、`LD_LIBRARY_PATH`、`SSL_CERT_FILE`、`SSL_CERT_DIR`、`NODE_EXTRA_CA_CERTS`）；模型密钥、Slack 令牌、代理变量和 `LD_PRELOAD`/`NODE_OPTIONS` 会被拒绝。
- 预检、MCP 和 Chromium 使用独立的最小环境白名单，不继承 worker 的 `HOME` 和凭据。常驻试用必须通过独立低权限启动器提供专用 HOME、低权限身份和强制网络出口（例如 `sudo -u <browser-user> env -i HOME=... node ...` 加按 UID 限定的出口规则）；应用内校验不能替代部署层的身份与网络隔离。若 worker 服务单元设置了 `NoNewPrivileges=true`，需要 `sudo` 降权的启动器会被内核拒绝（表现为预检失败、浏览任务 `cancelled/browser_unavailable`，普通聊天不受影响），启用浏览前需调整该服务定义或改用不需要提权的低权限启动方式。
- 普通私信、本地 CLI、周期任务、频道 @ 和旧队列都没有浏览权限；它们的调用不会挂载任何浏览器工具。

**消息格式**：私信首词为 `浏览`，后跟一个 HTTPS 地址和任务说明，例如：

```
浏览 https://example.com/ 用中文概括这个网页的用途，给出标题和来源。
```

- 支持裸链接、Slack 自动包装的 `<https://example.com/>` 和 `<https://example.com/|显示文字>`；只采用链接的真实目标，显示文字不参与取址。
- 只接受无查询参数、无片段、无凭据的 HTTPS 地址，端口只允许 443，主机须在 `allowed_origins` 内；一条消息只能有一个链接。
- 不合规、未开放来源或频道 @ 中的浏览请求会立即记为 `cancelled` 并回固定中文提示（如“请改用私信”），原始链接和凭据不写入任务库，不进入 Harness、不占额。其他普通聊天保持不变。
- 浏览器运行时不可用或受限预检失败时，只取消该条浏览任务并回固定提示，不阻断普通聊天；运行时缺失、不可执行或配置异常不会把“浏览”请求降级为普通聊天。修改 `[browser]` 配置沿用现有规则：worker 在下次领取前停止，需重启后生效。

**执行时的限制**

- 入口在同一事务中写入规范地址与 `browser_tasks` 绑定；worker 在占额前重新核对用户、应用、工作区、私信来源和当前允许来源，撤权或改绑即取消且不占额。
- 两种受限模式只允许本次 `vardnox_browser` 服务。Codex 可附带三个原生资源函数，读取器不提供资源、模板或 URI 读取。隔离或启动失败即停止，详见[受限工具边界](requirements-next.zh-CN.md#6-r5-自主搜索与跨站浏览)。
- 配置 `[models]` 后，受限任务使用独立的临时 Codex 主目录。沿用原生登录时请使用只含目标接口、没有其他 MCP 服务的专用配置。服务清单不符时以 `browser_preflight` 停止，已保留的调用额度不退。调整后重新发送请求。普通聊天不受这项检查影响。
- 单页模式只提供一个无参数业务工具 `read_page()`，不能指定 URL、脚本或文件。实际导航由 worker 侧的受控读取器发起：每个任务最多导航一次，重复读取返回缓存；禁止把文件路径、原始 HTML 或调试日志交给模型。
- 读取器校验最终地址仍属于同一来源，跨来源重定向、HTTP 4xx/5xx 错误页、登录墙和空正文都按“未读到”处理，不保存模型补写的答案。
- 浏览上下文只包含规则、用户本次问题和不可信网页内容，不含身份、个人资料、目标与记忆；浏览器子进程使用最小环境白名单，Slack 令牌、模型密钥和代理凭据不会传入。
- 首次导航上限为 `navigation_timeout_seconds`，动态内容额外等待最多 5 秒，均受任务总时限约束；正文超过 12,000 字符时截断并标注。
- 不提供登录、Cookie 复用、下载、表单提交或点击。`allowed_origins` 与重定向检查是应用层约束，网页自身仍可能向其他站点发起子资源请求；Vardnox 不自行建立网络出口隔离，常驻试用前必须在实际环境验证独立低权限身份、专用 HOME 和强制网络出口。

**结果与状态**

- 读取成功：任务 `succeeded`，`browser_tasks` 记录结果类别、最终地址、标题、读取时间（UTC）与是否截断。私信回复先给出程序核验的 `来源 … ｜ 标题 ｜ 读取于 … UTC`，再接模型摘要，总长仍受 4,000 字符限制（超长时优先保留来源）。
- 页面级失败（无法连接、拒绝访问、不存在、需要登录、空正文、导航超时、跳转到未批准来源等）：任务 `cancelled`，`browser_outcome = unavailable`，回固定中文提示；若已进入 Harness 则保留本次占额，但不增加连续失败计数，也不保存模型输出。
- 模型没有调用 `read_page()`、记录与调用不符、占额后 MCP 异常退出分别记为 `browser_no_read`、`browser_record`、`browser_runtime`。任务 `failed`，按普通失败计数并可能触发失败暂停，Slack 只回 `Task #N · failed`。
- 本地排查：`vardnox status ID` 查看任务；`vardnox slack status` 查看最近 Slack 任务；数据库 `browser_tasks` 表只保存脱敏审计字段（地址、标题、时间、结果类别），不保存完整页面内容。

**回退**

1. 先停收，核对在途、排队和投递不确定项，停止 worker 并确认无遗留浏览进程。备份一致的数据库、配置和服务定义。
2. 在候选版将 `[browser]` 的 `enabled` 改为 `false`，**同时删除** `mode` 和 `allowed_origins`。也可移除整个浏览器配置（含子表）。只做前半步会保留要求启用的受限模式，只删两个键会回到 Slack 禁用的全量模式。先执行离线 `check`。
3. 先用候选版核对旧队列。仍有浏览任务时，在候选版逐条取消或隔离，再核实没有待领取的浏览任务。候选版在浏览关闭后领取旧授权任务时也应取消且不占额。若策略暂停或额度耗尽，不能依靠 worker 自动清空队列。核对已有投递，禁止自动重发。
4. 如需换回旧包，保持浏览关闭，沿用现有数据库，切勿用旧快照覆盖新记录。确认旧版兼容后恢复单 worker 和单入口。用合成任务验证普通聊天无浏览工具、历史任务不重放、额度不倒退、数据库完整。关闭模式下新发的“浏览”文本按普通聊天处理，不要发送敏感链接。

## 7. 连续对话、上下文与新对话

- **私信主线**：未带 `thread_ts` 的私信进入 `dm:<工作区>:<私信频道>:main` 分支。每条新消息在模型执行前读取该分支最近的已投递问答；同分支后续消息按收件顺序处理。
- **私信线程分支**：回复某条消息时，分支键为 `...:thread:<根消息 ts>`，上下文 = 根消息所在主线截至根消息的已投递问答 + 本线程此前的已投递问答。不同线程分支、主线后续消息互不包含对方内容。
- **频道**：仍只接受指定用户在允许频道的明确 @；对话键为 `channel:<工作区>:<频道>:thread:<根 ts>`，仅同一线程连续，不读取其他线程或频道历史。频道成功回复仍默认只回状态，`channel_results = true` 才回正文。
- **哪些内容进入上下文**：只取 `tasks.status = 'succeeded'` 且 `slack_messages.delivery = 'sent'` 的 `chat` / `browser` 轮次。失败、取消、排队/等待回执、`新对话` 控制消息、审批消息、内部记录都不进入。较早成功回复若尚未投递或投递不确定，提示词会显示“上下文可能不完整”。
- **长度限制**：`config.toml` 可选：

```toml
[conversation]
max_turns = 12     # 1–50，默认 12
max_chars = 8000   # 500–50000，默认 8000
```

  只保留最近的完整轮次；发生截断时提示词显式包含“较早的 N 轮对话已省略”。

- **新对话**：在当前私信或频道线程发送纯文本 `新对话`，入口立即生成新分支并回复“已开始新对话。”，不调用模型、不删除任何历史任务、不写入长期记忆。之后的消息只看到新分支内容。
- **网页追问**：受限浏览器与公开网页任务只携带此前已核验的公开网页结果与来源（URL、标题、读取时间），不带私密聊天、身份、个人资料、目标或长期记忆；每次浏览仍需重新授权，不能沿用上次权限。
- **重启**：对话分支与轮次保存在 SQLite；重启 Slack 入口或 worker 后可以继续追问。重复 Slack 事件（相同 `event_id`）只写一轮。
- **排查**：`vardnox status ID` 返回任务详情及 `attempts`、`approval`、`browser`；`vardnox slack status` 列出最近 30 条 Slack 任务及投递状态。

## 8. 多模型、多接口与自动切换

一个实例可配置多个按优先级排列的候选；未写 `[models]` 时保持旧单接口行为。

```toml
[models]
approval_timeout_seconds = 600
rate_limit_cooldown_seconds = 60
# task_timeout_seconds = 120     # 可选：整个任务（含切换）的总时限，默认等于 timeout_seconds

[[models.candidates]]
alias = "primary"
provider = "kado"
model = "gpt-5"
credential = "KADO_API_KEY"      # 环境变量名，不是密钥
enabled = true
permission = "auto"              # auto 或 paid；缺省按 paid（必须审批）
data_classes = ["personal", "public"]
# limit_pool = "kado-key"        # 相同限额池共享冷却
# fee_info = "约 ¥0.02/千 token"  # 缺省显示“费用未知”

[providers.kado]
base_url = "https://api.example.com/v1"
wire_api = "responses"
```

- `vardnox models check` 离线校验重复别名、无效 provider 引用、缺凭据与无可用项，输出不含密钥的候选摘要与可用顺序；`vardnox check` 同时校验配置。
- 候选按列表顺序尝试；`permission = "paid"`（或未声明权限）的候选永远排在全部自动候选之后，且只有用户逐次批准后才会使用。
- `credential` 指向环境变量名；Codex 适配器只在本次调用通过 `-c` 追加 `model`、`model_provider` 与该 provider 的 `base_url`/`env_key`/`wire_api`，不修改全局 Codex 配置，不向任务库、命令行或日志写入密钥。
- `data_classes` 限制候选可处理的数据：普通聊天/本地任务默认 `personal`，公开网页任务为 `public`；不匹配的候选不会收到该任务。
- **自动切换条件**：仅当 Codex 终端错误行明确表明供应商额度耗尽（如 `insufficient_quota`、`quota exceeded`）或 HTTP 429/限流（`rate_limit_exceeded`、`status 429`）时，按顺序尝试下一自动候选。401、一般网络错误、未知退出、超时、网页或 Slack 的 429、提示词内的报错文本都不触发切换。
- **冷却**：429 优先采用错误行中的 `retry after N`，否则使用 `rate_limit_cooldown_seconds`；额度耗尽有已知重试时间则按时间，否则需人工恢复。相同 `limit_pool` 共享冷却，成功调用清除该池冷却。人工清除：`vardnox models reset` 或 `vardnox models reset <alias>`。
- **账本**：每次尝试在 `call_attempts` 单独占额并记录候选别名、模型、结果和错误码；旧库升级保留原单次记录（`outcome = 'legacy'`）。每候选每任务最多一次；失败计数只在任务最终失败时增加一次；最终结果只投递一次。
- **预算与总时限**：每次启动 Codex 前在同一事务复核执行开关、配置绑定、暂停状态、剩余日预算与任务总时限。中途日预算耗尽立即失败（`daily_budget`），不得改用收费候选。崩溃或结果不明不自动重放。
- **浏览进度**：公开网页任务的中途切换会保存已核验的搜索/读取/动作结果；下一候选只复用缓存，不重复导航或点击；无法确认时停止并提示进度。

## 9. 收费兜底逐次授权

当全部自动候选不可用（冷却、缺凭据、禁用或不支持该数据类别）且存在可用收费候选时：

1. 任务转为 `awaiting_approval` 并释放 worker 与浏览器槽位；同一会话后续消息排队等待，其他会话/分支可继续运行。
2. 入口向授权用户发送 Slack 私信（频道来源任务也发到授权用户私信），包含任务编号、切换原因、收费候选与模型、费用信息（未知时写“费用未知”）、将发送的上下文范围、有效期和精确指令，例如：

   > 任务 #42 的常规接口均受限。是否允许本次使用收费接口 C（模型 M）？费用未知。请在 10 分钟内回复 ‘允许 #42’ 或 ‘拒绝 #42’。

3. 只接受该审批私信线程内、来自配置授权用户的精确指令 `允许 #<任务号>` / `拒绝 #<任务号>`。错人、错线程、错频道、普通聊天、频道消息、网页内容、模型输出、旧申请和伪造指令都不授权。
4. 同意后任务重新入队；真正调用收费接口前在同一写事务内复核审批未过期、候选配置指纹未变、权限/数据类别/预算仍允许，然后消费授权并占额。一次同意只允许指定任务使用指定收费候选启动一次 Codex；重复回执或重启不会重复消费，下一任务必须重新申请。
5. 过期（默认 600 秒）、拒绝、候选配置变化或任务取消均不调用收费端点，任务以 `approval_expired` / `approval_denied` / `approval_config_changed` 取消，零收费请求。
6. 本地任务（无 Slack 路由）使用本机 CLI 审批：`vardnox approval list`、`vardnox approval approve <任务号>`、`vardnox approval reject <任务号>`；Slack 任务必须在其审批私信线程回复，CLI 会拒绝代批。

## 10. 公开网页模式（自主搜索、跨站浏览与未登录交互）

在 `[browser]` 中设置 `mode = "public_web"`（与 `slack_dm` 单页白名单模式并存，二者都要求 `enabled = true`、`headless = true`，且禁止全量 `full` 与 Slack 同时启用）：

```toml
[browser]
enabled = true
mode = "public_web"
command = "/path/to/node"
args = ["/path/to/@playwright/mcp/cli.js", "--executable-path", "/path/to/chromium"]
navigation_timeout_seconds = 30
idle_timeout_seconds = 60
search_url = "https://html.duckduckgo.com/html/?q={query}"
max_sites = 6
max_pages = 12
max_actions = 30
```

- **触发**：仅私信中自然语言明确包含搜索/搜一下/查一下/查证/联网/上网/比较/对比/查找/检索等意图时，自动创建公开网页任务；无需用户提供网址。普通闲聊、只粘贴链接、频道 @ 不会获得联网权限。`浏览 <https 地址>` 可指定起始公开地址。
- **受控工具**：公开模式只提供 `search_web(query)`、`open_page(url|ref)`、`web_action(action, ref, text)` 三个业务工具，不暴露原始 Playwright MCP 工具，不开放任意脚本、文件或宿主操作。
- **搜索与正文分离**：`search_web` 返回结果标题、链接、引用与“未打开正文”的摘要；`open_page` 返回已核验正文；`web_action` 返回动作后的页面。最终 Slack 回复先列出程序记录的来源（URL、标题、读取时间），再接模型摘要。
- **公开地址限制**：仅 HTTPS、标准 443 端口、无凭据；拒绝 IP 字面量、localhost、`.local`/`.internal` 等后缀、元数据地址与本地文件；DNS 解析结果必须全部为公网单播地址。每次导航、重定向最终地址、每个快照 URL、标签页与待点击链接都重新校验。
- **只读动作白名单**：`click`、`scroll`、`expand`、`next_page`、`sort`、`filter`、`type`、`submit`、`switch_tab`。点击/翻页/排序/筛选仅接受当前快照中存在的引用；带删除、发布、发送、购买、支付、上传、退出、登录、注册等写入/认证含义的控件或输入直接拒绝。
- **禁止登录与外部写入**：不提供账号密码、验证码、扫码、第三方授权或登录态导入；遇到登录墙停止该路径并可改用其他公开来源。首版不执行发布、发消息、交易、上传、删除等外部写入。
- **限额与部分结果**：每任务受 `max_sites`、`max_pages`、`max_actions` 与任务总时限约束；到限返回 `limit_reached`，模型应基于已核验内容给出部分结果，不补写未读事实。
- **进度与切换**：中途 429/额度不足切换时，已读取页面、搜索与动作结果保存到 `browser_tasks.progress`；下一候选只复用缓存结果，不重复点击或提交；无法确认动作效果时标记不确定并停止。
- **进程与隔离**：每任务启动全新 Playwright MCP/Chromium 进程，使用最小环境白名单；结束、超时或失败时终止整个进程组并回收输出目录与进程记录。应用层逐跳校验不能替代部署层的独立低权限用户与按 UID 网络出口隔离；常驻开放前须按[浏览器方案](slack-browser-plan.zh-CN.md)完成真实验收。

## 投递和恢复

- 使用 [event_id](https://docs.slack.dev/apis/events-api/) 去重，任务与路由记录在同一事务提交后才确认收件。入口在持锁时创建或升级 `slack_messages` 和 `browser_tasks`，旧记录不补授权。迁移前同时停止入口与 worker，保护含私信、回复和路由 ID 的数据库与备份。
- 轮询时若任务仍在排队或执行，先尝试发送一次状态回执。已结束则直接发结果。失败和中断仅回传编号及状态。取消的浏览请求可附固定提示。成功回复超过 4,000 字符时截短，全文保留在 `vardnox status ID`。本地和周期任务不会通过此入口发出。
- `pending` 表示尚未投递，`waiting` 表示等待任务结束，`sending` 表示已预留最终发送，`sent` 表示 Slack API 已确认。重启只继续处理绑定一致的待发任务。遇到 [HTTP 429](https://docs.slack.dev/apis/web-api/rate-limits/) 按 `Retry-After` 等待。最终发送超时、报错或进程在发送中退出，记录为 `unconfirmed`（异常退出后下次启动更新），不自动重发。先核对原线程和本地结果，避免重复提交任务。
- Socket Mode 断线由 SDK 尝试重连。入口离线时未收到的消息不保证补收。停用时停止入口并将 `[slack].enabled` 改为 `false`，再检查或取消仍在队列里的任务。

## 11. 状态查询、入队回执与委派入口

完整行为规格见[新阶段产品需求](delegation-product.zh-CN.md)与[技术设计](delegation-design.zh-CN.md)。本节只说明当前实现的使用方式。

- **免模型状态查询**：授权用户私信精确发送 `状态`，入口回复入口与 worker 心跳、执行开关、等待/执行数量、暂停原因、当日剩余尝试、候选概况与未确认投递；发送 `状态 #<任务号>` 查看本人该私信任务的进度、原因、可采取动作与投递状态。查询不创建任务、不启动 worker、不占额；频道与错绑定的编号只得到统一的不可查询提示。本机可用 `vardnox health` 查看同一份只读状态。
- **入队回执与终态**：任务事务提交后立即排队发送独立回执（如 `Task #N · 已入队（queued）`），终态另发一条，顺序固定为先回执后终态；若任务在回执发出前已结束，回执改为说明“已入队且已结束”。回执、进展、终态与核对提示分别持久化在 `deliveries`；仅平台明确 429 时按 `Retry-After` 重排，发送结果不明记为 `unconfirmed` 不重发，并在通道恢复后发送一次独立核对提示。
- **委派入口**：私信中明确交代目标（非讨论、引用或否定）时进入委派流程，行为与 CLI `vardnox delegate` 一致：先生成运行、计划与步骤，再由 worker 按已授权能力执行；缺少关键输入时保留任务号等待补充。周期委托会创建可管理的规则，可用 `vardnox rule list|pause|resume|remove` 管理。查看本机运行：`vardnox run show ID`。
- **真实环境验证边界**：上述入口与投递链路已完成离线与安装版自动化测试；真实 Slack 私信复验记录见[验证记录](delegation-validation.zh-CN.md)。
