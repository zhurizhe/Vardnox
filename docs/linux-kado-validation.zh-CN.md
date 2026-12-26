# Kado 接入与验证记录

> 历史验收记录。结论仅适用于本文所列基线及运行条件。
> 当前实现基线 `f47220c` 的 Linux 更新与常驻真实浏览器验收为 NOT_TESTED，见 [交接索引](handoff.zh-CN.md)。
最终状态为 PASS。Kado 真实任务执行、成功结果落库及异常处理已实测，详见末节。前文保留密钥就绪前的操作记录。

应用基线为 3f982386381eab569db51cd6fade036b1eff39b0，Codex CLI 为 0.180.0。

## 已完成

服务器此前不存在 ~/.codex/config.toml，本轮创建此文件，权限为 600。配置如下。

```toml
model = "kado"
model_provider = "kado"

[model_providers.kado]
name = "Kado"
base_url = "https://api.kado.so/v1"
env_key = "KADO_API_KEY"
wire_api = "responses"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
```

当前 Codex 实测拒绝 wire_api="chat"，错误提示该协议已不再支持。采用 Kado 官方提供的 POST /v1/responses，模型仍为 kado。为控制验收期间重复请求，重试次数设为 0。

参考 [Codex 配置说明](https://developers.openai.com/codex/config-reference/)、[Kado 接口说明](https://kado.so/docs/reference/api) 和 [Kado 模型说明](https://kado.so/docs/products/llm)。

## 异常处理实测

隔离目录 /home/vardnox/.local/state/vardnox-kado-validation-20261226-173256/ 保存 summary.json 和测试数据库。测试显式移除 KADO_API_KEY，使用真实 Codex 二进制，在隔离 Vardnox 数据目录启用执行并提交两个任务。

第一项任务执行失败，worker 退出码 1，数据库 status=failed、result=null、error_code=process_exit，诊断为 Codex exited with code 1。第二项任务保持 queued。缺失凭据当前被归为通用进程退出，未细分为 auth。失败记录与诊断不含原生 CLI 输出或密钥。

首次异常测试的隔离初始化未指定可执行文件，非登录 SSH 的 PATH 缺少 ~/.local/bin，因而未触发预期任务执行。修正测试命令，显式指定 --harness-executable /home/vardnox/.local/bin/codex 后通过上述验证。

## 密钥就绪前的待办（历史）

需要 KADO_API_KEY 在新的登录会话可用后，继续执行真实模型任务、验证成功结果落库，并补验鉴权或网络等异常。Kado 商业密钥还要求 safety_identifier，具体兼容性须以真实请求结果确认。

本轮仅为 Codex 保存提供方配置。正式 Vardnox 数据目录的真实执行开关尚未开启，服务尚未启动。

## 密钥就绪后最终验收

新的 SSH 登录 shell 已能读取 KADO_API_KEY，仅检查是否非空，未输出密钥。正式 ~/.vardnox/config.toml 的 execution_enabled 已设为 true，timeout_seconds 保持 120。模型为 kado，实际使用 Kado 原生 /v1/responses 接口。

通过正式安装的 CLI 执行以下操作。

```sh
vardnox check
vardnox enqueue 'Use no tools. Reply with exactly VARDNOX_KADO_OK and nothing else.'
vardnox work --execute --once
vardnox status 1
```

任务 1 的 worker 退出码为 0，耗时约 19.87 秒，status=succeeded，result=VARDNOX_KADO_OK，error 和 error_code 均为空。直接查询正式 tasks/state.sqlite3 得到相同记录，PRAGMA integrity_check 返回 ok。证据保存在服务器 /home/vardnox/.local/state/vardnox-kado-live-20261226-173519/summary.json，修改前应用配置保存在同目录 config.before.toml。

### 异常处理

使用隔离的 Vardnox 数据目录及 CODEX_HOME，复制提供方配置后执行真实 Codex CLI。各组预先提交失败测试任务与后续哨兵任务，再运行一次 worker，并通过 CLI 和 SQLite 核验。

| 场景 | 实测结果 |
| --- | --- |
| 明确无效的 KADO_API_KEY | 约 2.06 秒后 worker 退出 1，任务 failed，error_code=auth |
| 提供方地址改为 http://127.0.0.1:9/v1 | 约 30 秒后由 Vardnox 超时终止，任务 failed，error_code=timeout。未得到独立 network 分类 |
| 真实提供方、合法密钥，应用超时设为 1 秒 | 约 1 秒后 worker 退出 1，任务 failed，error_code=timeout |

三组失败均无成功结果，后续哨兵任务保持 queued，数据库完整性通过。证据在服务器 /home/vardnox/.local/state/vardnox-kado-faults-20261226-173606/summary.json 和各场景数据库。

最终复查正式数据中只有成功任务 1，执行开关为 true，未发现残留 Codex 原生进程。本轮使用一次性 worker，未启动常驻服务。以后从登录 shell 运行可加载 ~/.profile 中的密钥，systemd 服务仍需单独注入环境。

本轮无需修改项目代码。密钥缺失仍归类 process_exit，不可达连接此次归类 timeout，均按实际结果记录。未验证限流、额度耗尽、工具调用和多轮对话。
