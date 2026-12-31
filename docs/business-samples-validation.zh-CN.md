# F01–F11 业务样本 · 受控验证记录

2026-12-31 · 脚本 [`scripts/f_sample_check.py`](../scripts/f_sample_check.py) · 对应[验收用例](delegation-tests.zh-CN.md)与[验证记录](delegation-validation.zh-CN.md)

**结论**　用本地受控样本（fixture HTTP 服务 + 替身模型端点 + 固定方案）经委派引擎执行 F01–F11：2 项受控通过（F02、F07），9 项部分通过（PARTIAL），无受阻项。验证的是**能力组合与执行器行为**，不是自然语言自主规划，也不是真实模型判断质量；真实数据源与真实模型判断仍未验证。

## 方式

- 脚本启动本地 fixture HTTP 服务（`web_endpoints` 白名单放行）与 Responses 替身模型端点，创建临时 home，配置 `[delegation] enabled = true`、`allow_network = true`、`web_endpoints = [...]`（F08 另配 4 个候选：stub/never/off/paid）。
- 每个样本用固定方案（`vardnox delegate --plan-file`）提交，`work --execute --once` 多轮驱动直至终态；从数据库读取任务、运行、步骤与结果契约。
- 不含真实外网、真实 Chromium、真实模型；浏览器渲染与真实公网已在[网页采集验证](delegation-validation.zh-CN.md)中另行实测。

## 本轮新增能力（对应上一轮缺口）

| 能力 | 作用 |
|---|---|
| `list.merge@1` | 按顺序合并多个列表（支持 `step:`/`ref:` 引用或内联列表） |
| `list.filter@1` | 按字段条件过滤（equals/not_equals/exists/not_exists/in/not_in/contains，条件取交集） |
| `list.sort@1` / `list.limit@1` | 按字段稳定排序（缺失值置后）/ 取前或后 N 条 |
| `number.threshold@1` | 批量数值阈值比较（le/lt/ge/gt/eq/ne，阈值可固定或按字段）；缺失/非数值保持未知，可选基线段输出差值 |
| `content.check@1` | 必含/禁含标记检查 |
| `links.screen@1` | 链接外站/写入类关键词筛查（login/delete/upload/publish…），仅标记待核实 |
| `state.models@1` | 只读模型运行态快照：候选配置、冷却、最近尝试（transport + harness 账本）、观测时间 |
| `data.dedupe@1` 扩展 | 新增 `key_fields`：按指定字段合并（如标题），保留多来源/多链接，不同日期标记 `date_uncertain` 并列出 `dates` |
| `web.fetch@1` 扩展 | 输出新增 `links`（提取自 HTML）与 `login_wall`（明显登录墙提示）；`duration_ms` |

## 结果

| 样本 | 状态 | 已核实 | 剩余缺口 / 未验证 |
|---|---|---|---|
| F01 GitHub Issue 增量 | PARTIAL | 第 2 页断流后 `network` 重试（attempts=2）恢复；`list.merge` 合并 6 条、`data.dedupe(key_fields=id)` 去重为 5 条、`list.filter(not_exists=pull_request)` 得 4 条；与旧快照 `data.diff`：`added=2（102、105）, unchanged=2, changed=0`，PR（104）未计入 | 缺页时“不推进完整水位”的分页水位语义未在样本内验证（需规则/基线窗口） |
| F02 GitHub PR / CI | PASS（受控） | 目标提交 `abc123` 过滤后按 `attempt` 降序取最新一条 → 第 2 次尝试 `failed`（不报通过）；`abc124` 最新 `pending`（不报通过）；`abc126` 无检查 → `count=0` | 本地受控数据；真实 GitHub 私有仓库/受限 API 需凭据，未接 |
| F03 网站可用性 | PARTIAL | 200 与 503 作为数据返回；`duration_ms` 实测存在；重定向到禁止地址 → `redirect_blocked`；连接拒绝 → `network`，重试 3 次后失败 | 超时与证书失败未用真实网络复现；异常/恢复各通知一次需周期规则窗口，本样本未跑 |
| F04 网站内容健康 | PARTIAL | `content.check` 对正常页 `passed=true`、错误模板页 `passed=false` 且 `missing=["MARKER-OK"]`；HTML 提取出相对链接绝对地址并确认 404；合法重定向最终地址与跳数正确 | 页面限额用尽与“未查项不能报正常”的汇总判定未在样本内触达 |
| F05 模型额度 | PARTIAL | 币种过滤（5 条）与过期过滤（4 条）筛出有效项；`number.threshold(le, 阈值 100, baseline=local)`：`alerts=2`（equal、low），high 不告警，missing `alert=null`/`missing_value`（未写成 0）；差值 high=+10、low=-10、missing=null；期间模型调用 0 次 | 接口异常与恢复的时序样本未建模 |
| F06 模型可用性 | PARTIAL | `state.models@1` 返回 4 个候选（stub/never/off/paid）：stub 启用且免费、off 禁用、paid 标记为收费、never 已配置但无调用记录；stub 最近尝试 `success`（来自 transport 账本）；`cooldowns` 列表与 `observed_at` 存在；期间模型调用 0 次 | 冷却状态样本未触发（cooldowns 为空）；快照过期由调用方按 `observed_at` 判断 |
| F07 需求雷达采集 | PASS（受控） | `data.dedupe(key_fields=title)`：4 条合并为 2 条；同源 `utm_source` 变体与转载（不同链接）合并，保留 3 个原始链接与多来源；不同日期标记 `date_uncertain=true`、`dates` 列出两天；缺日期条目未补写 | 不同标题的转载仍需内容指纹或模型判断 |
| F08 需求雷达初筛 | PARTIAL | 替身模型路由调用 1 次，返回替身文本；模型不可用（缺凭据）时运行 `partial`，采集步骤保留、`analyze` 失败、证据 8 条、错误码 `no_model_route` | 真实模型判断质量（正反证据、无依据评分、不自动立项）未验证 |
| F09 推广渠道发现 | PARTIAL | 5 条去重为 4 条；同入口 `spm` 变体合并；同名异站不误并；登录墙页 `login_wall=true`；页面链接筛查 `write_like_count=1`（`/admin/delete` 标记待核实）、`external_count=1` | 同渠道不同入口（不同路径）未合并：无渠道归并/判定能力；写入类标记仅为关键词筛查，不是授权判断 |
| F10 渠道规则初筛 | PARTIAL | 五类样本页已备好 | 规则分类与冲突判断依赖模型分析；替身模型仅验证管线，真实“待核实”输出未验证 |
| F11 渠道变化追踪 | PARTIAL | v1→v2 差异 `added=1（rule3）, changed=1（rule1）, unchanged=1（rule2）`、`changed_any=true`；相同快照对比 `changed_any=false` | 临时失败不清基线、恢复不重复提醒需周期规则窗口（委派基线逻辑已有离线单测，本样本未跑） |

## 仍待补齐

1. **规则窗口语义**：F01 分页水位、F03/F11 异常恢复通知与“临时失败不清基线”，需用周期规则窗口样本验证（能力已有，样本未跑）。
2. **真实模型判断**：F08/F10 需要真实模型做初筛/规则分类，当前只有替身管线。
3. **渠道归并**：同渠道不同路径入口的合并判定（F09）。
4. **网络边界样本**：F03 超时与证书失败、F05 接口异常与恢复时序。

## 复现

```sh
python3 scripts/f_sample_check.py
```

输出为 JSON 报告（各样本 checks 与 gaps），全部在临时目录内运行，结束后清理。

## 2026-12-31 · 周期数据完整性回归

新增 `tests/test_periodic_integrity.py`，使用独立本地 HTTP fixture、真实委派 worker 和 SQLite 周期窗口验证：

- F01 / F05：`web.fetch@1` 保留 HTTP 状态作为探测证据；`json.parse@1` 拒绝非成功状态、206 部分响应和截断响应，不将合法空 JSON 错认成完整采集。失败窗口不推进完整基线；正常 200 空列表仍可清空数据。
- F03：直接 HTTP 探测将 URL 与状态纳入基线，耗时及正文保留在原结果中；周期结果新增 `health`，区分首次异常、持续异常、恢复及迟到窗口，不以旧窗口发出恢复提示。超时、TLS 证书校验失败和普通网络故障分类明确；未在本轮重新联通真实 Slack，周期结果中的事件不等于已完成外部通知送达验收。
- F11：周期基线比较忽略顶层采集元数据 `fetched_at`、`retrieved_at`、`observed_at`（仍保留原始快照和证据）；业务更新时间、正文等变化照常报告。
- P07：发布规则可分别配置 `body_max_bytes`、`title_max_bytes`（UTF-8 字节数，正整数），与已有字符限制同时生效，例如 YouTube 描述设置 `"body_max_bytes": 5000`。缺少正文实际字节数时标记未验证，不使用字符数推算或复用已通过的字节预检记录。

该回归不改变真实平台规则来源，不新增平台写入、模型调用或付费路径；F09 跨路径渠道归并、F10 真实模型判断质量、M16 上游真实配额切换与结算证据仍需另行验收。

实际验证：修复前四组核心反例均未通过；修复后新增八项回归通过。另在真实 loopback 上用 0.15 秒请求超时及自签 TLS 证书分别观察到 `timeout`（可重试）与 `tls_certificate`（不可重试），未关闭证书校验。112 非 root 隔离环境运行全套 420 项，0 失败、24 跳过；使用已有 Slack 可选依赖单独补跑此前跳过的 13 个测试方法全部通过（含子用例），随后在同一隔离候选源码上补跑剩余 9 项：复制并核对真实 Codex CLI 0.180.0 的 SHA-256，借助 VARDNOX_TEST_CODEX 指向该二进制，使用受控 loopback Responses 端点与合成密钥，9/9 通过（129.306 秒），没有实际外部模型调用。至此初次跳过的项目全部补验通过；这不等于真实上游配额或 Slack 联机验收。

### F09 / F10 / M16 证据层后续修复

- F09：`data.dedupe@1` 支持 `alias_evidence: ["step:fetchAlias"]`。仅接受真实成功的 `web.fetch@1` 前序步骤、完整同源 301/308 跳转；临时跳转、登录墙、跨站、循环、矛盾映射或无法证明的路径不自动合并。保留原地址、来源和跳转证据。没有稳定身份的条目不再按空键或同名合并。受控 HTTP 301 和反例测试通过。
- F10：`rules.reconcile@1` 将模型分类与独立原始目标输入 `evidence: "ref:rules"` 核对。原始规则条目包括 id、text、source、date、authority；模型条目包括 id、decision、scope、quote、condition。只有来源标为官方且原文、范围、日期和条件都能核对才标记 evidence_matched；这一状态不意味着分类正确或已授权发布。相同范围的潜在冲突、未核实及覆盖缺口均独立显示；始终需要人工审核。
- M16：沿用已有 transport_requests.provider_receipt 字段，记录实际观察到的 HTTP 状态、端点类别、请求标识摘要和有限用量字段。局部模拟/网关不冒充上游，供应商返回用量不冒充最终现金账单；本地配额拒绝没有网络回执。受控 429 切换测试通过；**实际供应商自然 429 后同任务切换和独立计费记录尚待真实验收**，不为测试耗尽免费额度。

真实接口补验（2026-12-31，北京时间，独立 QA、虚构公开样本）：

- F10：Adaption GLM-5.2 Responses HTTP 200、34.97 秒、2032 Tokens；5/5 分类符合预期，周五展示范围的相互矛盾规则被保留，第三方及缺失来源均为未核实，发布授权为 false。仅证明这个样本，不代表任何真实平台的规则已判定或所有模型都能正确分类。
- M16：七牛统一免费接口早先自然返回 HTTP 429；随后一次独立真实路由任务使用 Conatus 成功（HTTP 200、15.02 秒、4107 Tokens，计划结构通过），记录真实 HTTP 回执、请求标识摘要及用量。因首选已恢复，未触发本次任务的备用模型切换。不能将两个独立任务拼接成一次同任务切换；也不能将本地 settled_amount=0 当成供应商独立结算证明。M16 真实切换和实际结算仍待观察。

全量验收：112 独立非 root QA 环境（含 Slack 可选依赖及真实 Codex CLI 0.180.0，受控端点）运行 426 项，457.286 秒，0 失败、0 跳过。全量快照启动后将 M16 原占位断言替换成实质回归；该最终测试另在 macOS 和同一 Linux QA 环境各通过一次（Linux 0.708 秒）。未改动生产服务或配置。
