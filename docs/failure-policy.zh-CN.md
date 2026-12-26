# 失败策略（草稿）

状态：草稿，待确认 · 日期 2026-12-25 · 开发版本 `0.1.0.dev0`

本文档定义 Vardnox 在常驻 worker、systemd 服务与周期任务下的失败处理原则和具体行为。
标记「已实现」的内容与当前代码一致；标记「待确认」的内容是本轮采用的默认值或尚未实现的能力，
需用户确认后再固化。

## 1. 原则

1. **失败关闭（fail closed）**：不确定是否已执行的调用不自动重放，不把失败记为成功。
2. **不重复消耗额度**：同一任务不自动重试；失败或中断的任务由人工复核后决定是否重新提交。
3. **有界自动恢复**：服务层允许有限次自动重启，达到上限后停止并等待人工处理，避免无限循环。
4. **可观察**：失败任务保留 `status`、`error`、`error_code`、`hint`；服务日志进入 systemd journal。
5. **不自动改写个人数据**：失败不会修改宪法、身份、资料、目标、长期记忆或已有任务结果。

## 2. 任务级失败（已实现）

| error_code | 含义 | 任务状态 | worker 行为 |
| --- | --- | --- | --- |
| `context` | 宪法为空或上下文不可读 | `failed` | 退出，队列保留 |
| `auth`、`quota`、`rate_limit`、`network` | 凭据、额度、限流、网络 | `failed` | 退出，队列保留 |
| `timeout` | 超过 `timeout_seconds` | `failed` | 终止子进程组后退出 |
| `interrupted` | 操作员中断、服务停止或 worker 异常退出 | `interrupted` | 不重放 |
| `process_exit`、`no_reply`、`invalid_reply` | Harness 退出码、空回复、编码错误 | `failed` | 退出，队列保留 |
| `browser_busy` | 浏览器会话槽位已满（达到 `max_concurrent_sessions`） | `failed` | 退出，队列保留 |
| `local_io`、`unknown` | 本地 I/O 或未分类异常 | `failed` | 退出，队列保留 |

通用规则：

- 任务失败后 worker 退出（前台 `work --execute` 退出码 1）；待执行任务保留在队列中；不自动重试。
- 预检失败（`check` 失败、绑定缺失、配置非法、执行开关关闭）发生在领取之前，队列不变。
  启用 `[browser]` 时，浏览器命令缺失、`--version`/`--help` 不兼容或运行时文件变化同样属于预检失败；
  运行中修改 `[browser]` 也会在领取前停止 worker。
- 超时或 Ctrl+C / SIGTERM 会终止子进程组；中断的任务不自动重放。
- worker 被 SIGKILL 时，等待进程继续持有锁直到前台 Harness 退出，期间新 worker 被阻止；
  下次取得锁时把遗留 `running` 标为 `interrupted`，不重放原任务。
- 失败诊断只保留安全文案与分类，不回显 Harness 原始输出，也不写入个人上下文。

## 3. 周期调度失败策略（已实现，默认值待确认）

- **触发方式**：worker 每轮循环（空闲每 2 秒）检查到期规则。每条规则最多保留一个
  `queued` 任务。已有排队任务时保留该任务，只推进 `next_due`。规则按 ID 区分，手工任务不受影响。
- **规则计算失败**：单条规则无法计算下一次触发时自动暂停，在 `schedule list` 的 `last_error`
  中记录原因，其他规则与手工任务继续处理。此处与下文的任务执行失败分开处理。
- **错过触发**：worker 停止或忙碌期间错过的多次触发最多合并为一次立即执行；
  随后 `next_due` 推进到未来的下一次，不补跑多次，避免恢复后集中消耗额度。
- **周期任务失败**：按第 2 节记为 `failed` 并使 worker 退出；周期规则保持启用，
  下一次到期仍会入队。v1 不自动暂停规则（是否加入「连续 N 次失败自动暂停」见第 7 节）。
- **参数约束**：`--every` 最小 60 秒；`--cron` 为 5 段表达式，最小粒度 1 分钟；
  `--every` 按原始节拍对齐推进，不因执行耗时漂移。
- **时区与夏令时**：`--cron` 按服务器本地时区解释；夏令时切换时段可能出现一次跳过或重复，
  不做额外补偿。
- **暂停与恢复**：暂停或删除规则后不再入队，已排队任务保留，可用 `cancel ID` 单独取消。
  `schedule resume` 从当前时间重新计算下一次触发，暂停期间不补跑。

## 4. 系统服务失败策略（已实现，默认值待确认）

`vardnox service install` 在 Linux 上生成 systemd 用户单元
`~/.config/systemd/user/vardnox.service` 并启用启动：

```ini
[Unit]
Description=Vardnox personal AI worker
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
Type=simple
WorkingDirectory=<home>/workspaces
ExecStart=<vardnox> --home <home> work --execute
Environment="PATH=<安装时的 PATH>"
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
```

行为约定：

- **单次任务失败**：worker 退出 → 30 秒后 systemd 重启 worker → 继续处理后续任务；
  失败任务本身不重放。
- **连续失败**：10 分钟内失败退出达到 5 次后，systemd 停止重启，单元进入 `failed`；
  需人工修复后执行 `systemctl --user reset-failed vardnox.service` 再启动。
- **配置非法、执行关闭或 Harness 预检失败**：`service install` 直接拒绝且不写单元文件；
  运行中把 `execution_enabled` 改为 `false`、配置损坏或 Harness 失效时，worker 退出并按启动上限停止。
- **停止服务**：SIGTERM 中断当前任务（标为 `interrupted`）并停止；重启后不重放。
- **开机自启**：用户级服务需要 `loginctl enable-linger <user>` 才能在未登录时启动。
- **观测**：`vardnox service status` 查看单元与运行状态；`journalctl --user -u vardnox.service` 查看日志。

## 5. 人工复核与恢复流程

1. `vardnox status ID` 查看 `error`、`error_code`、`hint`，核对工作目录中可能的部分结果。
2. 需要重试时由用户重新 `enqueue`，或等待周期规则下一次触发；Vardnox 不自动重放。
3. 服务触发启动上限后：修复原因（`vardnox check`、配置、网络、额度）→
   `systemctl --user reset-failed vardnox.service` → `systemctl --user start vardnox.service`。
4. 周期规则异常时用 `vardnox schedule pause ID` 暂停，处理完成后 `resume`。
5. 当前没有自动通知（邮件、Webhook 等未实现）。

## 6. 配额与防失控

已实现：单 worker 文件锁、串行队列、`timeout_seconds` 限制在 1–3600 秒、浏览器会话槽位上限、无自动重试、
周期最小 60 秒、错过触发合并、systemd 启动上限、`service install` 要求执行已显式开启。

未实现（待确认）：每日调用次数或额度上限、失败告警、按周期规则的连续失败自动暂停。

## 7. 待确认清单

- [ ] systemd 重启策略是否采用 `on-failure` / 30 秒 / 10 分钟内 5 次，或改为更保守的 `Restart=no`。
- [ ] 周期任务连续失败是否自动暂停（建议连续 3 次失败后暂停，需人工 `resume`）。
- [ ] 本地时区与夏令时处理是否可接受。
- [ ] 是否需要失败通知渠道（当前留空）。
- [ ] 是否需要每日调用或额度上限。
- [ ] 是否需要 macOS `launchd` 服务管理（当前仅 systemd 用户服务）。
- [ ] Linux 真机上的 systemd 启停、重启、linger 行为待实测。
