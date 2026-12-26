# Linux 测试机 Vardnox 浏览器能力验收

> 历史验收记录。结论仅适用于本文所列基线及运行条件。
> 当前实现基线 `f47220c` 的 Linux 更新与常驻真实浏览器验收为 NOT_TESTED，见 [交接索引](handoff.zh-CN.md)。
日期：2026-12-26（北京时间）  
项目基线：`3f98238` 之上新增 `[browser]` 配置与浏览器能力注入（提交 `c60db36`）  
最终状态：**PASS**——真实模型任务经 Vardnox worker 使用 Vardnox 注入的 `vardnox_browser` MCP 完成。

## 1. 目标与范围

在现有任务执行机制中加入浏览器能力的配置与启用：

- `config.toml` 新增 `[browser]`：`enabled`、`headless`、`max_concurrent_sessions`、
  `navigation_timeout_seconds`、`idle_timeout_seconds`，以及启动 Playwright MCP 所需的
  `command`、`args`、`[browser.env]`。
- 启用时由 Vardnox 在每次 Codex 调用中通过 `-c mcp_servers.vardnox_browser...` 注入 MCP 配置，
  不修改 `~/.codex/config.toml`；关闭时不注入。
- 预检校验浏览器运行时版本与必要参数，失败时在领取任务前停止 worker，队列保留。
- 用本地槽位锁限制并发浏览器会话（`max_concurrent_sessions`），会话空闲超时与导航超时映射到
  Playwright MCP 的 `--idle-timeout` / `--timeout-navigation`。

## 2. 服务器变更

服务器：`vardnox-test`（Ubuntu 24.04 WSL2，`codex-cli 0.180.0`，`@playwright/mcp 0.0.88`，Chromium 1260）。

- 备份：`/home/vardnox/.local/state/vardnox-browser-20261226/backup/{codex.config.before.toml,vardnox.config.before.toml}`。
- `~/.codex/config.toml`：移除原先原生 `[mcp_servers.playwright]` 与 `[mcp_servers.playwright.env]` 配置，
  保留 Kado 模型提供方设置，使浏览器能力仅由 Vardnox 注入提供。
- `~/.vardnox/config.toml`：在原有 `timeout_seconds = 600` 与 `[harness]` 基础上增加：

```toml
[browser]
enabled = true
headless = true
max_concurrent_sessions = 1
navigation_timeout_seconds = 30
idle_timeout_seconds = 300
command = "/home/vardnox/.local/share/node/bin/node"
args = [
  "/home/vardnox/.local/share/playwright-mcp/node_modules/@playwright/mcp/cli.js",
  "--executable-path",
  "/home/vardnox/.cache/ms-playwright/chromium-1260/chrome-linux64/chrome",
  "--output-dir",
  "/home/vardnox/.local/state/vardnox-browser-20261226/output",
  "--save-session",
]

[browser.env]
LD_LIBRARY_PATH = "/home/vardnox/playwright-verify/sysroot/usr/lib/x86_64-linux-gnu"
```

- 同步源码到 `~/vardnox-src-browser`，通过 `scripts/install.sh` 重新安装到既有 venv。

## 3. 验证结果

### 3.1 离线测试

- 本机 macOS arm64（Python 3.13.12）：`67` 项测试通过（1 项 systemd 测试因无 systemd 跳过）。
- 服务器 Linux（Python 3.12.3）：`67` 项测试全部通过。
- 新增 `tests/test_browser.py` 覆盖：配置默认值与非法值、`--version`/`--help` 预检与超时清理、
  启用/禁用时的 `-c` 注入内容、headed 模式、会话槽位上限与释放、预检失败保留队列、
  运行中修改 `[browser]` 阻止下一次领取、浏览器运行时变更要求重启。

### 3.2 服务器预检与配置解析

- `vardnox --home ~/.vardnox check` 输出：

```text
codex-cli 0.180.0 at /home/vardnox/.local/bin/codex (local CLI check only)
browser: Version 0.0.88 at /home/vardnox/.local/share/node/bin/node (local check only)
```

- 用实际生成的 `-c` 覆盖项执行 `codex mcp get vardnox_browser --json`，Codex 正确解析出
  `command`、`args`（含追加的 `--headless --isolated --timeout-navigation 30000 --idle-timeout 300000`）、
  `env.LD_LIBRARY_PATH`、`startup_timeout_sec = 30`、`tool_timeout_sec = 120`。

### 3.3 真实任务（经 Vardnox worker）

- 任务 4：`打开 https://example.com，报告页面标题，并说明标题来自浏览器工具返回的内容。`
- 结果：`status = succeeded`，耗时 27 秒（2026-12-26 19:26 左右），回复：
  `页面标题：Example Domain；来源：该标题取自浏览器工具打开 https://example.com 后返回的页面信息中的 “Page Title” 字段。`
- 证据：`output/session-1798284388296/session.md` 记录 `browser_navigate` 调用
  （`https://example.com`，返回 `Page URL: https://example.com/`、`Page Title: Example Domain`）；
  `output/page-*.yml` 为页面快照。
- 任务结束后未发现残留 Chromium、Playwright 或 `codex exec` 进程；`runtime/browser/sessions/slot-0.lock`
  存在且 `flock` 可立即获取（槽位已释放）。
- 说明：先前的任务 3 因非登录 SSH 环境缺少 `KADO_API_KEY` 立即失败（`process_exit`，未进入模型调用），
  不是浏览器配置问题；在登录环境（`bash -lc`）重跑任务 4 成功。systemd 常驻服务仍需保证环境中有 `KADO_API_KEY`。

## 4. 局限与待确认

- 仅在 Kado 模型 + Playwright MCP 0.0.88 + Chromium 1260 上验证；`enabled = false` 的真实任务路径仅离线测试覆盖。
- 固定 `--isolated`，不跨任务保留登录态/Cookie；如需持久登录态需另行设计。
- 空闲回收（300 秒）与导航超时（30 秒）已作为参数传给 Playwright MCP，但本次任务耗时 27 秒，
  未触发空闲关闭与超时边界。
- 浏览器 MCP 运行在 Codex 沙箱之外，具有 worker 用户与网络权限；仅应对可信任务启用。
- 服务器 `~/.codex/config.toml` 的原生 Playwright MCP 已移除（备份保留），浏览器入口改由 Vardnox 管理。
