# Linux systemd 实机验收

> 历史验收记录。结论仅适用于本文所列基线及运行条件。
> 当前实现基线 `f47220c` 的 Linux 更新与常驻真实浏览器验收为 NOT_TESTED，见 [交接索引](handoff.zh-CN.md)。
日期为 2026-12-26。应用基线为提交 `3f982386381eab569db51cd6fade036b1eff39b0`，服务器为 Ubuntu 24.04.5 LTS / WSL2 x86_64，systemd 255.4。

## 结果

本轮验证通过，采用已安装的 Vardnox CLI、真实 systemd 用户服务与隔离的离线 Codex 替身。替身支持项目要求的预检选项，成功任务返回 `VARDNOX_SYSTEMD_OK`，指定故障任务退出 7。

| 验收项 | 实测 |
| --- | --- |
| 常驻 | `service install` 实际生成并启用 `vardnox.service`，状态 active/running，空闲后 PID 保持 2629 |
| 强制终止恢复 | `systemctl --user kill --kill-whom=main --signal=SIGKILL vardnox.service` 后进入 auto-restart，30 秒后 PID 2701，NRestarts=1 |
| 任务失败恢复 | 测试任务 1 失败，记录 process_exit。worker 退出后约 30 秒自动重启为 PID 2712，NRestarts=2，后续任务 2 成功。失败任务保留失败状态 |
| 周期调度 | `schedule add SCHEDULE_TEST --every 60`，约 61.25 秒后物化任务，任务 3 成功并推进 next_due。规则暂停后继续观察 5 秒，未重复入队 |
| 数据完整性 | SQLite `PRAGMA integrity_check` 返回 ok |
| SSH 断开 | 重新启动测试服务，提交延迟 10 秒的任务 4，关闭本次 SSH 连接。重连时同一 PID 2843 仍 active，任务 4 已成功 |
| 日志 | `journalctl --user -u vardnox.service` 可读，含服务启动、SIGKILL、任务失败原因、两次重启计数及停止记录 |

`loginctl enable-linger vardnox` 成功，状态从 no 变为 yes，本轮保留此配置供后续常驻服务使用。断线复查时仍存在另一登录会话，因此“全部用户会话退出后”和 WSL/Windows 重启后的自启均为 NOT_TESTED。

## 环境与命令

测试数据保存在服务器 `/home/vardnox/.local/state/vardnox-systemd-validation-20261226-165036/`。其中 `commands.log` 记录主要命令、输出及退出码，`summary.json` 保存 PID、重启计数和任务状态，`journal.log` 保存日志，`logout-task.json` 保存断线期间任务结果。SQLite 位于 `home/tasks/state.sqlite3`。

核心命令使用绝对 CLI 路径，并以 `--home <隔离目录>/home` 指定测试数据。

```sh
vardnox --home <TEST_HOME> init --harness-executable <OFFLINE_STUB>
vardnox --home <TEST_HOME> service install
systemctl --user show vardnox.service -p MainPID -p NRestarts -p ActiveState -p SubState
systemctl --user is-enabled vardnox.service
systemctl --user kill --kill-whom=main --signal=SIGKILL vardnox.service
vardnox --home <TEST_HOME> enqueue FAIL_ONCE_TEST
vardnox --home <TEST_HOME> enqueue RECOVERY_TEST
vardnox --home <TEST_HOME> schedule add SCHEDULE_TEST --every 60
vardnox --home <TEST_HOME> schedule pause 1
journalctl --user -u vardnox.service --no-pager -n 100
loginctl enable-linger vardnox
vardnox --home <TEST_HOME> enqueue LOGOUT_TEST --delay 10
vardnox --home <TEST_HOME> status 4
vardnox --home <TEST_HOME> service uninstall
systemctl --user reset-failed vardnox.service
```

仅隔离测试目录中的 execution_enabled 设为 true。正式 `~/.vardnox/config.toml` 前后字节一致，执行开关为 false。

## 清理与局限

测试服务已卸载。最终 LoadState=not-found、ActiveState=inactive、SubState=dead，验收数据与日志保留。正常人工停止时应用退出码为 130，systemd 日志将该次退出记为失败；显式停止没有触发自动重启。卸载后的 failed 残留已用 reset-failed 清除。

本轮采用离线替身，实际模型认证与调用、长期稳定性、启动频率上限触发及人工恢复未测试。成功任务详情写入 SQLite，本轮 journal 验证覆盖服务生命周期与失败诊断。
