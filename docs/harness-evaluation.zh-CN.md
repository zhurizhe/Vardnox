# 第二种 Harness 离线评估

评估日期：2026-12-27。源码基线：`5fb2bb28696242bef6fe3f28cec1264cf229c19e`。

**第 11 步四项评估已完成。Gemini CLI 0.25.2 具备本次离线验证所需的非交互调用、读文件工具和独立配置能力；当前 Vardnox 不能直接切换到它，接入需要新增适配器。** 本记录不是适配器上线验收，也不决定第 12 步的优先级。

## 候选与范围

从[架构说明](architecture.zh-CN.md)列出的候选中选择 Gemini。原因是本机已有可核验版本的 `@google/gemini-cli`，原生支持标准输入及结构化输出，可以将供应商端点指向本机回环，完成不调用真实模型的实验。本轮不比较模型质量，不评估 DeepSeek、WorkBuddy 或明确排除的 Claude Code。

- 本机入口 `/opt/homebrew/bin/gemini` 指向 Homebrew 安装的 `@google/gemini-cli` 0.25.2；包元数据声明 Apache-2.0 及 `google-gemini/gemini-cli` 官方仓库，实际 `--version` 返回 `0.25.2`。入口、包元数据和摘要已留存。
- 未下载、安装或升级任何包；未修改 Vardnox 实现或依赖。
- [官方非交互说明](https://geminicli.com/docs/cli/headless/)及[配置说明](https://geminicli.com/docs/reference/configuration/)用于确认方法。以下版本行为以本机 0.25.2 实测及安装包源码为准，不假设当前网页适用于所有旧版本。
- 使用真实 Gemini CLI、原生 `read_file`，供应商响应由 Python 回环 HTTP 服务合成。未调用 Google、Kado 或其他真实模型，未访问第 9 步机器或服务。

## 隔离条件

所有试验文件位于本机 `mktemp` 创建的私有证据目录 `<HARNESS_EVIDENCE_DIR>`。

外层目录权限 `0700`。以 `env -i` 启动控制器，候选子进程使用显式环境白名单：独立 `HOME`、`GEMINI_CLI_HOME`、XDG 目录、`TMPDIR`、空系统配置、假 API key，以及 `GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:<随机端口>`。工作目录的空 `.env` 阻止向上查找环境文件。Node 使用临时空 OpenSSL 配置文件。

实际启用 macOS `sandbox-exec`：禁止外部网络、禁止试验目录以外的文件写入，并禁止读取 `/Users`、`/Volumes` 等用户数据位置。允许目录元数据查询和系统运行库读取；网络例外为 **localhost 全部 TCP 端口**，并非只允许假供应商单端口。

在启动 CLI 前实际验证：试验目录外合成文件读写均返回 `EPERM`，向 TEST-NET 地址 `192.0.2.1:443` 的连接返回 `EPERM`；回环通信正常。未用真实用户文件测试拒绝行为。

A、B 都关闭遥测、使用统计和自动更新；没有安装扩展或配置 MCP。正式记录中仅提供 `read_file` 工具，子代理功能关闭。此结论只覆盖本次净化配置，**不是多租户隔离或任意原生扩展的安全保证**。

## 四项实际结果

| 验收项 | 实际证据 | 结论 |
| --- | --- | --- |
| 非交互调用 | 标准输入提交提示词，`--output-format json` 返回完整 JSON；A、B 均退出 0。假供应商 401 时退出 145，stdout 为空，stderr 含 `error.code=401`；该用例只发出 1 次请求。 | PASS，限回环模拟成功及 401。 |
| 工具能力 | `--output-format stream-json` 记录一次真实 `read_file` 调用。首次请求和输入提示词均不含文件独有值；第二次请求的 `functionResponse.response.output` 与 `fixture.txt` 内容逐字一致，最终回复确认该值。 | PASS，限本地文本读取；非模型自主决策能力测试。 |
| 配置隔离 | A 配置 `gemini-2.5-flash`，B 配置 `gemini-2.5-pro`，请求路径分别匹配。A 的请求只有 A 的合成 `GEMINI.md` 标记，B 只有 B 的标记；会话文件落在各自 HOME。 | PASS，限独立 HOME/配置及本次上下文。 |
| 切换成本 | 在临时目录复制未修改的 Vardnox 源码并核对文件摘要。`harness.name=gemini` 被拒绝；保留 `name=codex` 而只替换可执行文件也被版本预检拒绝。两项检查均未产生假供应商请求。 | 评估完成：需要独立适配器，不能配置直切。 |

正式四项 CLI 记录共 5 次回环 HTTP 请求：A 成功 1 次、读文件 2 次、401 失败 1 次、B 成功 1 次。此前探索轮另有保留记录，不能把上述数字当成全部进程尝试次数或 Vardnox 日预算计数。

成功 JSON 的 `response` 可用于 Vardnox 的最终文本结果；401 的退出码和 stderr 布局与 Codex 不同。`stream-json` 的 `tool_result.output` 在此版本为空，因此读文件成功的核心证据来自下一次供应商请求中的真实 `functionResponse`，没有仅凭最终回复判定工具成功。

供应商 `usageMetadata` 的 token 数量是夹具写入的常量；不是实测模型用量。CLI 耗时包含本地启动和回环服务，不能推断真实供应商速度、质量或费用。

## 接入工作与未验证边界

现有 `Harness.check()` / `Harness.run()` 接口、个人上下文和任务结果结构可以作为接入边界。以下是根据源码及实测差异识别的工作，**本轮均未实施**：

1. 新增 Gemini 适配器和固定名称绑定，验证版本、非交互参数，并解析 stdout 成功 JSON、stderr 错误与非零退出；不能复用 Codex 的版本与错误格式假设。
2. 为每个实例或调用明确原生配置与会话目录。Gemini 本次实际生成 `.gemini/tmp/.../chats/` 记录和失败诊断文件，不能假设具备 Codex 当前 `--ephemeral` 的同等行为；原生会话不承诺迁移。
3. 验证任务取消、超时、进程组清理、持锁等待及失败占额与当前 worker 的兼容性。现有只读执行边界也须独立验证，工具白名单不能直接替代系统限制。
4. 如要支持 Vardnox 浏览器，另行适配 Gemini 的 MCP 配置注入与清理；现有 `Browser.codex_overrides()` 是 Codex 专用格式。本轮未启动浏览器或 MCP。

没有足够实测依据估算开发工时。新增适配器属于后续实现，当前单实例单 Harness、暂停领取后切换和失败不重放等约定保持原有边界。

辅助超时探针为 **NOT_TESTED**：控制器等待 4 秒后尝试查询进程组，`/bin/ps` 被系统拒绝，控制器在显式终止进程组前异常结束。这是实验工具失败，不能计作 Gemini 超时清理通过。保留了失败脚本和异常记录；后续通过进程名称及精确临时工作目录检查，未发现遗留测试 Node/Gemini 进程。本轮不再扩大辅助实验。

其他未测：真实认证、真实模型响应及工具选择质量、真实费用/额度、其他错误及重试策略、Linux 行为、长时间稳定性、恶意工具或扩展、多租户安全、实际迁移/切换后运行。本实验未访问或操作第 9 步测试机与服务。

## 可复核证据与收尾

证据保存在 `<HARNESS_EVIDENCE_DIR>`。这是本机临时目录，可能被系统清理。仓库仅保存验收记录。

| 文件 | 内容 |
| --- | --- |
| `evaluate.py`、`profile.sb`、`criteria.json` | 可重跑的四项离线实验、隔离配置、判据；重跑会改写该目录证据，应先保留原记录。 |
| `verify.py`、`evidence/verification.json` | 对已记录输入、工具回传、输出、隔离、绑定拒绝及未测标记的 32 项证据一致性断言，实际全部通过；不是 32 个功能测试或模型调用。 |
| `evidence/success-a.json`、`success-b.json`、`tool-a.json`、`failure-a.json` | 完整合成请求、假响应、CLI 命令/净化环境、stdout、stderr、退出码。只含假凭据和合成内容。 |
| `evidence/isolation.json`、`switch-probe.json`、`filesystem.json` | 隔离拒绝结果、现有绑定拒绝、各 HOME 生成的文件清单。 |
| `evidence/manifest.json`、`package-provenance.json`、`vardnox-source-hashes.json` | 版本、路径、源码基线与摘要。 |
| `evidence/auxiliary-timeout.json`、`cleanup.json`、`cleanup.py` | 辅助检查未完成原因及测试进程收尾。 |
| `attempts/` | 启动隔离调试、首轮有效请求和失败辅助探针；未丢弃不利记录。 |

嵌套系统隔离最初被拒绝，后按正常工具审批运行 `sandbox-exec`；未关闭上述候选进程隔离。调试中出现 Node 配置读取受阻、父目录元数据读取受阻，分别用临时配置与仅开放元数据解决。首轮曾提供默认 `delegate_to_agent` 声明，但未调用；正式轮明确关闭后只提供 `read_file`。
