# Linux 更新与运行时验证

2026-12-26，测试版本 `2c6cda52856d291127b29f07a2ce1f06562161e5`。第 3–6 步使用此基线。后续候选包另按清单标识。第 4 步使用一次真实 Kado 任务，第 3、5、6 步未调用付费模型。

## 第 3 步　Linux 更新与浏览器环境变量传递

- 测试机 Ubuntu 24.04.5 LTS / WSL2，Codex CLI 0.180.0，Playwright MCP 0.0.88。系统、安装及历史任务记录与既有测试机记录吻合；主机名与历史文档所写名称不同。
- 更新前 `vardnox.service` 为 `inactive` / `not-found`，没有发现运行中的 worker、Codex 执行或 Playwright MCP 进程；任务状态无运行中任务。更新后服务状态仍相同。
- 使用 `git archive HEAD` 在隔离目录部署源码；Python `unittest discover` 全量 **77 项通过**，`scripts/smoke_codex.py` 离线模式通过。
- 通过 `scripts/install.sh` 更新原有虚拟环境，保留原安装副本与用户数据。安装后 19 个 Python 源文件与隔离源码逐字节一致，文件集合一致。安装版 `vardnox check` 对 Codex 和浏览器本地预检通过；不代表模型登录或额度可用。
- 在仓库外使用安装版生成覆盖项，真实 `codex mcp get --json` 成功解析；以解析出的命令和参数启动真实 Playwright MCP 并完成 MCP initialize。随机测试值存在于 MCP 子进程环境，不在覆盖项、Codex 解析结果及 MCP 进程参数中；私有快照权限为 `0600`，受管任务目录及快照在退出后移除。此验证未调用模型，也未启动浏览器导航。
- 扫描用户运行目录及 `/tmp` 顶层相关名称：运行目录仅见 browser/sessions 等目录，未见受管任务目录；`/tmp` 有两个名称含 `vardnox_browser` 的普通文件，归属未确认，未删除。本检查不证明其他位置没有历史残留。

### 证据和复验

测试机隔离源码位于 `<VALIDATION_SOURCE_DIR>`，受限证据目录为 `<RUNTIME_EVIDENCE_DIR>/`：`unittest.log`、`smoke.log`、`verify-browser.py`；旧安装备份为该目录下 `venv-before`，原命令链接目标记录在 `link-before`。备份保留原始虚拟环境路径引用；如需回滚，应先确认服务及所有任务停止，再将旧副本恢复到原虚拟环境位置并检查链接和 CLI。未执行回滚演练。

浏览器复验（运行于仓库之外；脚本读取现有浏览器配置，在隔离临时目录生成随机测试值，不打印值）：

```sh
cd /tmp
~/.local/share/vardnox/venv/bin/python <RUNTIME_EVIDENCE_DIR>/verify-browser.py
```

实际运行输出两项 PASS；检查使用 Linux `/proc` 验证进程环境与命令行，需有同用户进程读取权限。测试脚本不调用收费模型。

## 第 4 步　常驻服务真实任务联调

2026-12-26（起始时间 12:23 UTC），在同一源码和安装基线上完成一次真实任务。测试机实测主机名为 `yyc`，账号为 `vardnox`。

### 隔离与执行

- 使用临时 systemd 用户单元 `<LIVE_VALIDATION_UNIT>.service`，执行安装版 `vardnox work --execute`，未使用 `--once`。单元设置 `Type=exec`、`KillMode=control-group`、`TimeoutStopSec=15s`，未设置自动重启；这不是正式服务安装或开机启动验收。
- 独立 Vardnox home、工作目录和 `CODEX_HOME` 均置于权限 `0700` 的证据目录；只采用已有 Kado 提供方配置和浏览器运行时，未复制个人上下文、历史会话或正式任务。浏览器 `--output-dir` 指向本次独立目录，并开启 `--save-session`。
- 服务内通过登录 shell 读取已有 `KADO_API_KEY`，未将值置于命令行、systemd 属性或配置文件。隔离的 `[browser.env]` 保留 `LD_LIBRARY_PATH` 并显式将 `KADO_API_KEY` 设为空；未修改全局 Codex、正式 Vardnox 或 shell 配置。
- 仅提交任务 `1`，要求浏览器打开 `https://example.com`，从实际工具结果读取标题，再返回固定标记。共执行 **一次真实 Codex/Kado 任务，未重复提交或重跑**；不据此推断供应商内部请求次数或费用金额。

### 实测结果

| 检查 | 结果 |
| --- | --- |
| 完整调用链 | systemd → 常驻 Vardnox worker → Codex（现有 `kado` 提供方）→ Vardnox 注入的 Playwright MCP → example.com，成功 |
| 唯一任务与结果 | SQLite 只有任务 `1`，`status=succeeded`，`error=null`、`error_code=null`；耗时 **27.66 秒** |
| 落库内容 | `VARDNOX_SERVICE_BROWSER_OK \| Example Domain \| https://example.com/` |
| 浏览器独立证据 | 唯一 `session.md` 中恰有一次 `browser_navigate`，工具结果含 `Page URL: https://example.com/`、`Page Title: Example Domain` |
| 成功后常驻状态 | worker PID `15001` 仍为 `active/running`，`NRestarts=0`；未自动退出或再次领取同一任务 |
| 数据完整性 | 成功后及停止服务后 `PRAGMA integrity_check` 均为 `ok`，唯一成功记录保留 |
| 任务资源 | `runtime/codex-runs/` 为空，浏览器槽位锁可立即取得；未发现该单元内仍运行的 Codex、MCP 或 Chromium |
| 服务退出清理 | 停止临时单元后 cgroup 无剩余进程，worker 锁可立即取得；临时单元清理后为 `not-found/inactive/dead` |
| 正式实例 | 正式数据库文件 SHA-256 在联调前后相同；正式 `vardnox.service` 始终 `not-found/inactive/dead` |
| 密钥持久化检查 | 对证据目录 109 个文件及本次单元 journal 做现有密钥字面值匹配，均未命中；只记录脱敏结果 |

任务完成后，原生 Codex 在隔离 `CODEX_HOME/.tmp/plugins-clone-*` 下仍留有 4 个 Git 抓取进程，已脱离 Codex 父进程但仍属于临时服务 cgroup。因此不能声称“任务完成后只剩 worker”。停止临时单元时，这些进程随组全部退出；本轮未修改原生插件行为。

停止时 worker 按现有中断逻辑返回 `130`；临时单元未将该退出码配置为成功，因此 systemd 短暂显示 `failed/exit-code`。核对退出码后已仅对本次临时单元执行 `reset-failed`，最终单元消失，未影响正式服务。任务成功状态未被停止操作改变。

本次**未直接取得实际 Node MCP 的环境样本**：首次 `/proc` 选择器误匹配了命令行含 MCP 覆盖项的等待进程及 Codex，修正选择器后 MCP 已退出。误匹配记录在远端 summary 中标为 discarded，不作为 MCP 环境证据。隔离配置显式清空提供方密钥，但实际 Node 环境及 Codex 默认过滤路径仍为 **NOT_TESTED**；不据此推断默认泄露或默认安全，也未为补采样追加收费任务。

### 证据位置

测试机受限目录：`<LIVE_SERVICE_EVIDENCE_DIR>/`。

- `summary.json`：服务状态、唯一任务、完整性、进程与锁清理、正式数据库校验及脱敏扫描结果。
- `browser/<BROWSER_SESSION>/session.md`：实际浏览器工具调用、页面返回与快照。
- `home/tasks/state.sqlite3`：隔离任务数据库；`home/config.toml` 为本次浏览器配置。
- `codex/config.toml`：仅现有提供方配置，不含密钥；`launch-worker.py` 为服务内启动脚本，不含密钥值。

证据目录保留供复核；临时单元和运行进程均已停止。未对正式队列执行 enqueue、work、recover 或配置修改。

## 第 5 步　隔离故障恢复验证

2026-12-26 12:29–12:43 UTC，在同一 `2c6cda5` 安装版上依次验证网络断流、凭据缺失、进程崩溃、启动限流及人工恢复。没有调用真实模型 API，也未修改正式网络、凭据、服务或任务。本轮关闭浏览器；浏览器故障恢复不在此轮范围。

### 方法与结果

每个场景使用独立 home、`CODEX_HOME` 和唯一命名的 systemd 用户测试单元。启动脚本以最小环境 `execve` 启动安装版 CLI，不读取登录 shell；测试不加载真实密钥。

| 场景 | 实际操作与结果 |
| --- | --- |
| 网络中断 | 真实 Codex 连接仅监听 `127.0.0.1` 的模拟 Responses 提供方，收到 `response.created` SSE 后由服务器主动断开 TCP，未发送完成事件。Vardnox 场景记录 1 次 `/v1/responses` 请求；任务 `failed`、`result=null`、`error_code=process_exit`，后续哨兵仍 `queued`。这验证的是本地传输断流，不代表真实供应商断网、DNS 或 TLS 故障 |
| 凭据缺失 | 真实 Codex 使用同一回环提供方配置，但执行环境不含 `KADO_API_KEY`。任务 `failed/process_exit`，后续哨兵保持 `queued`；模拟提供方请求总数没有增加，确认此次未发起提供方请求 |
| worker 崩溃 | 可控 Harness 替身正在执行 `hold-crash` 时，仅对测试单元主 worker 发送 `SIGKILL`。服务进入 `auto-restart`；当时任务仍为 `running`。按 `RestartSec=30` 重启后，旧任务变为 `interrupted`、无结果，后续 `crash-later` 成功落库，`NRestarts=1` |
| 不重放 | 崩溃替身调用记录恰为 `hold-crash`、`crash-later` 各一次。启动限流恢复后的 6 个任务也各调用一次，先前 4 个失败任务状态和结果未变 |
| 数据与清理 | 五个隔离数据库 `integrity_check=ok`，受管任务目录均为空，worker 锁均可取得。全部 7 个测试单元（含补充复验、诊断及回环提供方）已清理为 `not-found/inactive/dead`，无剩余测试 cgroup 进程；临时运行时单元文件已删除 |
| 正式实例 | 正式数据库文件 SHA-256 与开始前相同，正式服务保持 `not-found/inactive/dead` |

另做一次不经过 Vardnox 的真实 Codex 回环诊断，原始安全错误行为 `stream disconnected before completion: stream closed before response.completed`，确认失败来自未完成流而非模拟事件解析。计入该诊断后回环提供方总计 2 次请求，均未连接真实模型 API。

上述两项真实 Codex 故障未得到独立的 `network` 或 `auth` 分类。当前安全诊断为 `Codex exited with code 1.`，记录的是实际 `process_exit`，不能根据故障注入名称替换分类。成功恢复回复来自可控替身，不是模型生成结果。

### 生产参数下的启动限流（首轮 transient 单元）

实际测试参数为 `Restart=on-failure`、`RestartSec=30`、`StartLimitBurst=5`、`StartLimitIntervalSec=600`，没有加速等待。各次真实启动间隔为 **31.20–31.30 秒**，首次启动后约 **156.23 秒**，journal 出现 `Start request repeated too quickly`，服务进入 `failed`。

- 启动记录共 **5 次**：首次启动加 4 次实际自动重启。每次 worker 都失败退出，其中第 3 次为领取前预检失败，其他 4 次各失败一个任务。因此任务级结果是 **4 个 failed、1 个 queued**，不是 5 个失败任务。
- 此时 `NRestarts=5`：日志记录了第 5 个自动重启请求，但该次启动被速率限制拒绝，没有产生第 6 个 worker。不能将 `NRestarts` 直接当作成功启动数或失败任务数。
- 测试机此时 `Result` 保留为 **`exit-code`**，并非 `start-limit-hit`。限流结论由 journal、5 次实际启动记录及后续手动启动被拒绝共同确认。
- 修复替身故障后，先尝试手动 `start`，仍被拒绝，实际启动数仍为 5，任务保持原状态。之后执行 `reset-failed`，再完成下述人工恢复。

### 同一定义普通单元的完整人工恢复复验

最终人工恢复结论来自补充的普通用户单元 `<FAULT_VALIDATION_UNIT>.service`。文件以排他创建方式写入 `~/.config/systemd/user/`，不覆盖已有文件，未执行 `enable`，前后 `is-enabled` 均为 `disabled`。

该单元采用同一组生产参数，实际启动间隔 **31.32–31.43 秒**，约 **156.75 秒**后触发启动限流。限流时同样为 5 次实际启动、4 个失败任务、1 个排队任务，`NRestarts=5`，journal 确认启动被拒绝；`Result` 仍为 `exit-code`。

修复替身后，未执行重置时手动启动仍失败，实际启动数维持 5。随后对**同一单元**依次执行 `reset-failed`、`start`，均返回 0，服务恢复为 `active/running`、`NRestarts=0`。唯一剩余任务 `persistent-5` 落库为 `OFFLINE_RECOVERED persistent-5`，数据库最终恰有 **4 个 failed、1 个 succeeded**，没有新增或重放失败任务；5 项任务的 Harness 调用各一次，完整性为 `ok`。

全过程单元文件未修改，前后 SHA-256 均为 `9119875b23d866c186b242a5128e88da146f4c0388c7f170203f02aabed3e7ff`；恢复后 `FragmentPath` 仍为同一用户单元文件、`Transient=no`。因此已在同一份未改变的普通用户单元定义上完成「生产限流 → 修复 → reset-failed → start → 后续唯一成功」验证。

首轮 transient 单元的记录也保留：它在 `reset-failed` 后卸载，直接 `start` 返回 5，后续使用同名等价运行时普通单元完成了两个排队任务，原 4 个失败任务未重放。该首轮结果不能独立证明同一定义恢复；上述补充复验已单独补齐此项证据。

测试完成后停止服务、清除本次失败状态并删除用户及运行时测试单元文件。所有测试单元最终均为 `not-found/inactive/dead`。停止时现有 worker 返回码为 `130`，与上一阶段观察一致。

### 证据位置

测试机受限目录：`<FAULT_EVIDENCE_DIR>/`。

- `summary.json`：基线、正式数据库校验、最终单元状态、清理、启动间隔和限流时间。
- `network/result.json`、`missing/result.json`：真实 Codex 的失败记录及回环请求计数；`provider-requests.jsonl` 仅记录时间和路径，不保存请求正文或凭据。
- `crash/result.json`、`crash/calls.jsonl`：杀进程前后状态、自动恢复及不重放。
- `limit/result.json`、`starts.jsonl`、`calls.jsonl`、`journal-selected.json`（后 3 项均在 `limit/` 下）：实际启动、任务调用及限流日志。
- `limit/recovery.unit`：首轮已删除的等价运行时普通单元副本。
- `persistent/result.json`、`persistent/starts.jsonl`、`persistent/calls.jsonl`：同一定义普通单元的完整限流与恢复证据；`definition-before.service`、`definition-after.service` 均在 `persistent/` 下，字节一致。
- `diagnostic/result.json`：真实 Codex 的回环断流错误行；`provider.py`、`stub-codex`、`launch.py`、`driver.py` 为无真实凭据的隔离夹具。

## 第 6 步　浏览器可靠性受控实验

在测试机上从仓库外使用已安装的 `2c6cda5`、真实 Playwright MCP 0.0.88 和 Chromium，通过 MCP stdio 直接调用工具；独立临时 home 使用安装版 `Browser.codex_overrides`、受管任务目录及浏览器槽位。仅访问回环 HTTP 测试页面，未调用模型或使用真实密钥。导航超时设为 1 秒、空闲超时设为 2 秒；这是短时边界实验，不代表默认配置的长期稳定性。

- **导航超时：PASS。** 本地慢页面延迟 3 秒，`browser_navigate` 返回 `Timeout 1000ms exceeded`。
- **空闲回收与重建：PASS。** 空闲等待 5 秒后，首次记录的 Chromium 进程均无存活，MCP Node 进程仍在；后续导航成功，进程树显示新的 Chromium PID。
- **任务间隔离：PASS（本实验路径）。** 首个会话在空闲重建后、结束前正向确认 cookie 和 localStorage 均写入；第二个独立会话访问同源页面，cookie 为空、localStorage 为 null。
- **结束清理：PASS（本实验路径）。** 结束各 MCP 后，记录的 Node/Chromium PID 无存活进程；后续复查 32 个记录 PID 均已不存在（不只是僵尸）。受管任务目录被删除，槽位可重新取得，实验临时 home 未残留。

实验直接驱动 MCP 并使用任务文件与槽位上下文模拟两次任务的生命周期，**未运行真实 worker 或真实 Codex 模型调用**，不能替代第 4 步未取得的真实 Codex 下 MCP 环境样本，也不能证明强制杀死整个进程组后的行为。首轮探索中会话状态在空闲前写入，无法单独排除空闲回收影响；最终复验在任务结束前重新写入并验证，消除了这一混杂。实验前的探索版本在 `/tmp` 工作目录生成过 MCP 页面快照，本轮未将可能含其他内容的目录整体删除。

### 安装版 worker 两任务补验

使用独立 home 和本地同源 HTTP 页面，向**已安装版 worker** 的队列依次提交两条任务，分别运行 `work --execute --once`。离线 Codex 替身解析 worker 实际传入的 `-c` 配置，按其中的 launcher 启动真实 MCP 和 Chromium，再通过 MCP stdio 调用页面工具；没有调用真实模型。

第一条任务在浏览器内正向读回 `cookie=worker_check=yes`、localStorage 值 `yes`，第二条任务读回空 cookie 和 null localStorage。两条任务在数据库中的状态均为 `succeeded`，回复分别为 `OFFLINE_WRITE_OK`、`OFFLINE_READ_OK`。各次进程树记录到 1 个 Node 及 10 个 Chromium 进程；任务结束后记录的 PID 均已不存在，受管任务目录为空，worker 锁和浏览器槽位锁均可重新获取，隔离 home 最终删除。该补验覆盖真实 worker 的队列和运行生命周期；Harness 仍是离线替身，不能证明真实 Codex 的 MCP 环境传递。

补验证据为同目录的 `worker-driver.py`、`worker-stub.py`、`worker-run.log` 和 `worker/{write,read}.json`。这些文件记录合成数据与本地进程观测。首轮探索输出明确记录的一个 `<BROWSER_TEMP_DIR>/` 页面快照，经核对文件类型、所有者和时间后已单独删除；其他文件及目录因归属未确认而保留。

测试机受限证据目录 `<RUNTIME_EVIDENCE_DIR>/reliability/` 保存 `experiment-v2.py`、`run2.log` 和首轮脚本及日志；复验时从仓库外执行安装版 Python 运行 `experiment-v2.py`。结束后正式 `vardnox.service` 仍为 `inactive` / `not-found`。

## 第 3–6 步的验证边界

当前基线已验证常驻 systemd 下单次真实浏览器任务、唯一成功落库和停止清理，以及上述隔离回环断流、缺凭据、SIGKILL 自动恢复、生产参数启动限流及同一未改变普通单元定义下的完整人工恢复。浏览器超时和空闲回收通过 MCP 直接验证，任务间隔离另以两次安装版 worker 单次运行验证。

以下仍为 **NOT_TESTED**：真实供应商网络或凭据修复后的恢复、系统重启及全部会话退出后的自启、同一常驻 worker 连续多次真实模型调用与长期稳定性、真实 worker 下浏览器超时，以及第 4 步未取得的真实 Codex 子进程 MCP 环境样本。


## 第 8 步　失败暂停与调用预算

2026-12-27（北京时间），基于 `2c6cda5` 加本地保护机制改动，在全新目录安装独立候选包。没有替换测试机原安装、修改正式数据或连接模型服务。

- 36 个源文件、测试及构建输入的清单 `manifest.json` SHA-256 为 `219f34a6906988052782671513ed4bd105ff1f41a862e68be55da2baf716680d`。安装后比对全部 20 个 Python 包文件，内容与源码一致。
- macOS Python 3.15.2 全量 103 项中 102 项通过，缺少 systemd-analyze 跳过 1 项。Linux Python 3.12.3 全量 103 项全部通过。两端离线冒烟通过。新增 26 项策略测试涵盖跨进程占额、提交失败、占额后被杀、恢复、时间及配置边界。
- 另用 macOS Python 3.13 从 `2c6cda5` 创建旧库并用新版升级，原配置、历史结果、排队任务和规则未变，历史占额为 0，完整性通过。默认配置下连续启动 12 次单次 worker，只调用替身 10 次，任务 11 保持排队，耗尽事件仅一条。
- 曾复现日限从 2 下调为 1 时，等待最终写锁的任务仍会执行。修复后在取得写锁后重读配置，同一用例只调用一次，第二条任务恢复为 queued。跨进程回归见 `test_limit_lowered_while_final_transaction_waits_for_writer`。

### Linux 安装版 systemd 实测

仅使用离线替身，实例失败阈值 3。为在恢复后验证预算边界，将本次日限配置为 4。前两次失败分别由独立 worker 产生，第三次由隔离用户单元产生。第三次失败后约 30.5 秒自动重启，实例暂停，任务 4 和 5 保持排队。执行 `policy resume` 后任务 4 成功，实例失败计数归零，已用额度 4/4，任务 5 仍排队。两次等待中 PID 不变，未重复告警，失败任务未重放。再次执行单次 worker 也未触发第 5 次调用。

SQLite 完整性为 `ok`，受管目录为空，策略事件与 journal 中未见测试敏感标记，临时服务收尾为 `inactive/dead`。测试机证据在 `<POLICY_EVIDENCE_DIR>/` 下，包括 `manifest.json`、`tests.log`、`smoke.log`、`install.log`、`accept.py`、`accept.json` 及 `offline-check/tasks/state.sqlite3`。本次验证没有测试真实供应商的计费或限额。

## 第 9 步　24 小时离线验收

**FAILED，未完成 24 小时。** 北京时间 2026-12-27 05:57:49.564891 至 06:06:29.172106，墙钟约 519.61 秒，单调计时 480.4 秒。监督脚本因 `clock or sampling gap` 停止。该条件包括墙钟回退、相邻两时钟增量偏差超过 3 秒或单调采样间隔超过 45 秒。触发时样本未保存，单凭该样本无法区分具体触发分支。监督脚本收尾终止 worker，退出码 130，不能据此判定 worker 自行崩溃。

- 使用隔离安装版、新建 home、离线替身，浏览器关闭。预期一条即时任务和两条间隔 42,300 秒的周期任务，日限与窗口上限均为 3。实际仅首条成功，调用及占额各 1 次，UTC 桶为 12 月 26 日；后两条触发前已停止。未使用真实供应商，费用未测。
- 保存 32 个样本，最大已记录间隔 15.1 秒，最后样本单调计时 465.4 秒。同一 worker，稳定样本首末 RSS 18,356→18,372 KiB，FD 5、线程 1、进程树 1。实例普通文件 41,282 字节。SQLite 完整性为 `ok`。短时样本不足以判断长期稳定性。
- 证据保留于 `<SOAK_EVIDENCE_DIR>/`，包括 `started.json`、`expected.json`、`samples.jsonl`、`calls.jsonl`、`progress.json`、`summary.json`、`supervisor-error.log`、`supervise.py`、`verify.py` 和隔离数据库。只读复核 `verify.py` 返回 1、`passed=false`。不得重启原脚本或自动补跑。
- 原定北京时间 12 月 28 日 06:00 的回访已暂停。用户决定换环境后再做完整的 24 小时离线验收，届时根据结果确认是否使用真实 Kado。第 12 步等待验收结果齐备。

### 校时异常补充记录

- Windows 系统日志北京时间 05:50–06:15 未发现休眠唤醒事件。WSL journal 中 realtime 与 monotonic 的差在 06:06:14 增加 2.56813 秒，06:06:20 dpkg 更新 systemd-timesyncd，06:06:21 重启同步服务，06:06:22 初始同步再增加 0.65996 秒。同一采样周期合计 3.22809 秒，超过脚本 3 秒阈值，06:06:29 拦截退出。校时前后均反复出现时间差变化。
- 后续对照 Mac 39.725 秒、Windows 秒表 39.732 秒、WSL MONOTONIC_RAW 39.724 秒、MONOTONIC 37.806 秒，内核 tick 读数分别为 9563、9455。持续走慢的根因仍为 UNKNOWN。上述证据支持时钟异常导致保护退出，不能据此认定 worker 故障。
- 用户决定换环境后再测校时。本轮保留原始失败记录及系统时间配置。

### 12 月 28 日首次短时离线复核

使用新建隔离 home、独立 systemd 用户单元、仅允许 Unix 套接字及本地替身，配置 60 秒周期。首次周期任务失败，监督进程随 worker 退出而停止。SQLite 记录任务 1 为 `failed/process_exit`，占额 1 次，完整性为 `ok`。替身调用日志为空，脚本缺少 `time` 导入，写入调用时间时会抛出异常。该异常源于测试夹具，未取得两周期成功、去重或长期稳定性证据。

连同原轮的 1 次占额，首次短测停止时累计占额 2 次。失败任务未重放。服务主进程已退出，运行目录仅见锁文件和空目录。首次短测未验证锁能否重新获取。证据保留在测试机的 `<SHORT_FAILED_EVIDENCE_DIR>`。未调用真实模型。

### 12 月 28 日修复后重跑两个周期

**短时离线验收通过。** 用户单独授权重跑两个 60 秒周期。原 24 小时试验仍为 FAILED，换环境后再做完整验收。原回访已暂停。

[短测脚本](../scripts/short_offline_check.py)在替身进程内导入 `time`，并在异常退出时保存已收集的样本与错误。先独立自检替身写入日志和回复的路径，前两次成功，第三次被上限拒绝。正式短测使用第 8 步隔离安装版、新建实例、一个周期规则和同一常驻 worker。实例日限和替身上限均为 2，禁用浏览器，仅允许 Unix 套接字。未使用真实供应商。

| 周期 | 替身调用时间（北京时间） | 相对规则计划时间的延迟 | 任务结果 | 调用账本 |
| --- | --- | --- | --- | --- |
| 1 | 05:53:19.848 | 1.262 秒 | succeeded | 1 笔 |
| 2 | 05:54:19.052 | 0.465 秒 | succeeded | 1 笔 |

- 两条任务的 ID 与占额记录一一对应，每个周期各有一次调用。规则的下一到期时间前进 120 秒，UTC 日用量为 2，SQLite 完整性为 `ok`。本次无遗漏或重复。此前两次试验各有一笔占额，记录保留。
- 原始单调时钟计时 136.95 秒，墙钟 137.18 秒，采样 27 次。排除启动瞬间后，RSS 从 18,400 增至 18,520 KiB，文件描述符 5 个，线程 1 个。长期资源趋势待完整验收。
- 监督脚本主动发送 SIGTERM，worker 按 CLI 信号处理逻辑退出 130。临时单元为 `inactive/dead`、`Result=success`，主进程和两次替身调用的 PID 均已退出。worker 锁可重新获取，运行目录仅留锁文件，受管任务目录为空。

测试机私有证据目录 `<SHORT_RETRY_EVIDENCE_DIR>` 包含 `initial.json`、`samples.json`、`calls.jsonl`、`summary.json` 和隔离 SQLite 数据库。已复核前四份文件的本机副本。运行脚本与仓库副本的 SHA-256 均为 `c7d1c0be69ef60e412ef195756cf1753ad24be98f91c47d047f3589b35e84eae`。

以下命令在 Linux 上使用。先设置独立单元名 `UNIT`，并将 `RUN_DIR`、`SCRIPT` 和 `BINARY` 分别设为新建私有目录、短测脚本和隔离安装版 Vardnox 入口的绝对路径。

```sh
systemd-run --user --unit="$UNIT" --property=Restart=no \
  --property=RestrictAddressFamilies=AF_UNIX --property=RuntimeMaxSec=210 \
  --property=UMask=0077 /usr/bin/env -i HOME="$RUN_DIR" PATH=/usr/bin:/bin \
  LC_ALL=C.UTF-8 TZ=UTC /usr/bin/python3 "$SCRIPT" \
  --binary "$BINARY" --evidence-parent "$RUN_DIR"
```
