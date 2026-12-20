# Git 托管兼容方案 · 0.5

[返回索引](../README.md) · [技术架构](architecture.md) · [产品需求](product.md) · [追踪与实施](delivery.md)

## D1 / D8 定位与 Polling-first 通信

[D1](delivery.md#决策记录) 锁定：**GitHub 为首个真实端到端集成目标**（先于 GitHub.com 隔离测试仓验收并记录账户方案、规则快照与应用权限，GHES 按版本另验）；**GitLab、Bitbucket Cloud、Bitbucket Data Center** 自首版纳入同一 M6 契约与 `C01–C06` 验收计划；内置 **第 0 环境：本地 Bare Git 离线替身（`LocalBareGitAdapter`）** 作为一等适配器支撑零外网自验证。四外部平台真实集成按 [S2 / S5](delivery.md#分阶段实施) 推进实测。

控制面、执行工作区与对象库坚持本地/自托管运行。接入外部托管须显式审查出网策略、数据驻留、最小权限 Token 与分支保护规则；未授权时停在只读或未连接态，绝不自行迁移仓库或切换平台。

**Polling-first 通信模式**：本机 `127.0.0.1` 运行无公网回调地址，M6 默认采用 **Polling-first 主动轮询**——所有读请求配合 `ETag` / `If-None-Match` / `If-Modified-Since` 条件请求、自适应退避与配额水位守卫，避免触碰平台 API Rate Limit。公网或内网回调可达的团队服务端部署可选开 **Webhook 实时加速**，但轮询对账常驻作为防漏兜底。

## 第 0 环境：本地 Bare Git 离线替身

`LocalBareGitAdapter` 在单机文件系统上以真实 `git init --bare` 仓库 + 轻量状态侧车（记录模拟 PR/MR 编号、审批名单、必需检查、分支保护与队列状态）提供零依赖离线托管模拟：

- **一等契约平级切换**：完整实现 M6 全部 8 个接口，与 `GitHubAdapter` 平级替换，核心状态机与方案数据零改动。
- **确定性故障注入**：精准注入 `C01–C06` 全量边界（预读后目标抢跑、审批突发撤销、检查重跑、`202` 异步挂起与断电超时、重复/乱序事件、能力降级为仅 head 校验）。
- **核心用途**：驱动 L1 离线合成靶场 4 类黄金回归场景（正常交付、缺陷自动返工、并行上游修订失效传播、基线漂移/冲突阻断）、S1 离线闭环验收及 N-1 驱动 N 自举基线门禁。

## 四托管环境能力矩阵与官方依据

下表基于各平台公开官方文档，实际行为受套餐、实例版本、仓库规则与凭据身份影响，须按 `capabilities` 实测为准。

| 环境与对象 | 事件与审批 | 检查与合入 | 官方参考 |
| --- | --- | --- | --- |
| GitHub PR · 首发实测 | `pull_request`、`pull_request_review`、`push` 触发重读（默认轮询+ETag）；核对有效评审、过期批准清理及最近推送限制。 | 读取必需 checks 与 commit statuses。REST 合入 `sha` 仅校 PR 头；依赖 Branch Protection/Rulesets 开启 `Require branches to be up to date` + required checks/approvals，或启用 Merge Queue（`merge_group` 临时组合须重跑必需检查，不得沿用原 PR 绿灯）。 | [PR 合入](https://docs.github.com/en/rest/pulls/pulls) · [事件](https://docs.github.com/en/webhooks/webhook-events-and-payloads) · [分支保护](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches) · [合入队列](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue) |
| GitLab MR · 契约覆盖 | Merge Request / Push / Pipeline Hook（或轮询）触发重读；区分单人撤销与整体 unapproved，按 `approval_state` 逐规则判断。 | 核对流水线与详细合并状态；合并 `sha` 限源头。Merge Train 可能重建组合流水线，须重新绑定组合结果。 | [MR 合入](https://docs.gitlab.com/api/merge_requests/) · [事件](https://docs.gitlab.com/user/project/integrations/webhook_events/) · [审批规则](https://docs.gitlab.com/api/merge_request_approvals/) · [合并列车](https://docs.gitlab.com/ci/pipelines/merge_trains/) |
| Bitbucket Cloud PR · 契约覆盖 | `pullrequest:updated`、`approved`、`unapproved` 与 `repo:push`（或轮询）提示重读参与者与目标。 | 区分提醒级与强制阻止检查，核实 Premium 强制配置与最新提交构建。合入可能返回 `202`，须保存任务 ID 轮询终态。 | [事件](https://support.atlassian.com/bitbucket-cloud/docs/event-payloads/) · [PR 与异步任务](https://developer.atlassian.com/cloud/bitbucket/rest/api-group-pullrequests/) · [合入检查](https://support.atlassian.com/bitbucket-cloud/docs/suggest-or-require-checks-before-a-merge/) |
| Bitbucket Data Center PR · 契约覆盖 | `pr:from_ref_updated`、`reviewer:approved`、`unapproved` 与 `repo:refs_changed`（或轮询），核对参与者与实例策略。 | 按版本查可合入性与否决理由，区分最低成功构建数与指定必需构建。合入请求的 `PR version` 不能充当目标提交锁。 | [事件](https://confluence.atlassian.com/bitbucketserver/event-payload-938025882.html) · [8.14 PR 接口](https://developer.atlassian.com/server/bitbucket/rest/v814/api-group-pull-requests/) · [合入检查](https://confluence.atlassian.com/bitbucketserver/checks-for-merging-pull-requests-776640039.html) |

## M6 统一契约

M6 独占远端 Git 仓库写凭据，向控制面暴露 8 个统一端口操作：

- **`capabilities`**：探测并返回托管类型、实例版本、仓库稳定 ID、权限范围、轮询/事件可用性、审批可见性、检查强制性、队列模式、条件更新能力与合入档位（`protected_auto_merge` / `guided_manual_merge`）。每项标 `supported` / `unsupported` / `unknown` 及验证依据与时间；迁移、权限或规则变更立即重探，文档声明不替代实测。
- **`publishCandidate`**：候选通过 M4 校验后，将纯净补丁提交至隔离候选分支并推送远端，幂等创建或更新 PR/MR，返回稳定变更 ID、远端分支名与源头 SHA。调用前先落盘持久化意图与幂等键，严禁 M2/M3 直接触碰远端推权。
- **`publishSummary`**：按配置将脱敏验收摘要、逐条款证据索引或检查状态回写至 PR/MR 评论或 Commit Status；仅作可观测辅助，回写失败记审计告警但不改写主状态机。
- **`normalize`**：将 Webhook 通知或轮询差分映射为 `ChangeUpdated`、`ReviewChanged`、`TargetMoved`、`ChecksChanged`、`QueueChanged` 或 `MergeObserved`。Webhook 强制验签与防重放，统一按实例、仓库与投递标识去重。**通知与轮询差分仅触发重读，严禁直接授予审批或宣告合入**。
- **`readSnapshot`**：读取 PR/MR 稳定标识、源头 SHA、目标引用与基线 SHA、有效审批与规则摘要、逐项检查名称/签发者/绑定提交/状态/强制级别，及可选的远端合入树或组合提交信息；保留原生字段追溯。缺失、不可读或仅提醒级检查不得映射为强制通过。
- **`enqueue`**：接收持久化意图键、包摘要、合入档位与预期快照；仅在满足[放行与降级规则](#放行与降级规则)档位 A 时发送条件合入或入队请求，返回拒绝、排队、未知或已确认及远端句柄。适配器不假设远端支持客户端幂等键。
- **`lookup`**：按意图键与远端句柄主动查询合入请求、队列/异步任务（如 `202`）及目标分支历史，用于崩溃恢复、超时对账与人工合入事后树核对。
- **`cancel`**：仅在平台支持取消挂起合入并收到明确确认后生效；未确认前保持“等待远端裁决”。

脱敏审批变更归一化事件示例（M7 留存原始摘要，M6 重读完整快照后判定阻断范围）：

```json
{"schema":1,"kind":"ReviewChanged","provider":"github","repository":"demo-service","change":"PR-42","delivery":"evt-7","head":"c3a1f0","base":"9b2e10","action":"dismissed"}
```

## 放行与降级规则

1. **三账分离与即时冻结**：方案批准、交付验收与仓库原生审批独立记账，以无绕过权限的身份核对审批、必需检查与组合结果。一旦观测到审批撤销、规则变更、检查重跑或基线漂移，立即冻结放行意图并重读快照。
2. **D8 两档合入策略（均属合法交付闭环）**：针对 GitHub 等平台 REST 合入接口仅校验 `head.sha` 而无 `base.sha`/`merge_tree_sha` 参数的现实，按 `capabilities` 实测分两档执行：
   - **档位 A — 受保护自动合入（`protected_auto_merge`）**：实测确认仓库已开启可阻断目标漂移与未过检合入的严格保护——如 GitHub 开启 Branch Protection / Rulesets 的 **`Require branches to be up to date before merging` + required status checks + required approvals**，或启用 **Merge Queue**（`merge_group` 组合强制重跑必需检查）——允许 M6 核对快照后条件合入/入队，完成后仍须 `lookup` 校验最终提交与合入树摘要。若队列允许静默换组合而不阻断合入，则禁自动入队。
   - **档位 B — 受控人工合入 + 事后树核对（`guided_manual_merge`）**：目标仓未开上述严格保护、套餐/权限不支持强制门禁、接口仅做单头校验，或处于 `solo_mode` 默认生产分支保护时，禁止发送自动合入请求，自动切为只读引导模式并列明能力缺口与原生合入链接；维护者在原生受保护界面完成人工合入后，M6 通过 `lookup` 拉取凭据与实际合入树，与控制面必算 `local_merge_tree_sha` 精确比对——一致则合法结单，存在树偏差或夹带提交则标异常阻断。
3. **变更失效传播**：基线、队列组合或保护规则变动使旧包失效，触发重建候选、全量复审重验与重新接受；必需检查排队或原生批准数量不足时保留验收，轮询重读核对后恢复。明确失败、撤销批准或等待期间保护降级时阻断并记录异常。远端未知态先对账，禁止假定取消成功。
4. **不越权原则**：任何降级或例外处置绝不代签、不降级检查、不绕过分支保护、不自动换平台。
5. **幂等意图与崩溃对账**：发出 `publishCandidate` 或 `enqueue` 前同事务落盘意图与唯一键，发出后记录远端句柄。遇断电、`202` 超时或回调乱序一律先 `lookup`：已执行仅回填一次，确认未执行才同键重试，仍未知则锁止告警，绝不盲重发。

## 共同验收计划

第 0 环境（`LocalBareGitAdapter`）在每次变更的 L1 回归中实跑全表。四外部托管环境在首版均以合成契约夹具覆盖 `C01–C06` 并验证预期拒绝；GitHub 于 `S2` 在隔离测试仓实跑真实账号闭环，分别留存**档位 A（`T10a`）**与**档位 B（`T10b`）**两组真实证据。GitLab、Bitbucket Cloud、Bitbucket DC 于 [S5](delivery.md#分阶段实施) 补齐真实环境实测，实测前标“契约覆盖”。所有报告记录实例版本、规则快照、凭据范围、输入、请求与最终引用，状态严格区分：`未测 / 本地 Bare 通过 / 契约桩通过 / 真实通过 / 能力不足 / 失败`。

| 编号 | 输入与故障注入 | 预期结果 | 追踪 |
| --- | --- | --- | --- |
| C01 | 轮询与四平台事件格式；重复、逆序、漏送、无效签名与限流 ETag | 拒伪造，ETag 条件请求控限流，主动重读补漏，审批统计与远端一致 | R14 / T14 |
| C02 | 预读后抢先更新源头、推进目标分支或重建队列组合 | 旧包不可放行，触发重建候选、全量复验并重新验收 | R10 / T10a |
| C03 | 源头不变，撤销批准、更换必需检查来源或令检查重新排队 | 旧授权即刻撤销，恢复前重读原生规则并核对证据 | R10 / T10a |
| C04 | 未开 up-to-date、仅提醒检查、权限缺失、能力未知或 Solo 生产分支 | 自动降级档位 B（受控人工引导），不发自动合入不换平台；人工合入后核对树一致 | R10 / T10b，R14 / T14 |
| C05 | 发出 `publishCandidate` 或 `enqueue` 后断电、`202` 超时、重复成功回调 | 按持久化意图键 `lookup` 对账，唯一凭据，未知保持阻断不重发 | R12 / T12 |
| C06 | 正常 `publishCandidate`、原生批准、完整检查、验收、按档合入、回填与 `publishSummary` | 核对最终合入树与凭据；严格仓证自动合入，一般仓证人工合入+树核对闭环 | R10 / T10a / T10b，R14 / T14 |
