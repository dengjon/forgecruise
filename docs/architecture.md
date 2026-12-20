# 技术架构 · 0.5

[返回索引](../README.md) · [产品需求](product.md) · [兼容方案](platforms.md) · [追踪与实施](delivery.md)

## 0.5 实现约定

[无人值守执行](unattended.md)列出跨重启恢复、预算预占与停滞判定的实现细节。

- 每个状态目录只管理一个项目。CLI 的日常命令与 Web 共用守护进程。初始化、停机维护和独立靶场不共享活跃写连接。
- 入口选项为 `--adapter local-bare|github|gitlab|bitbucket-cloud|bitbucket-dc|simulation` 和 `--provider offline|codex|antigravity`。纯仿真仅供演示。Docker 隔离从 S1 开始。真实代理环境参见[执行说明](execution.md)。
- 所有写请求需提供个人 Bearer、`Idempotency-Key` 和 `If-Match`。创建时版本值为 `*`，草稿及冻结用方案 ETag，批准用版本摘要，裁决用证据包摘要，运行控制用运行版本，缺少必需头返回 428。SSE 使用 `follow=true` 持续订阅，默认有限批量回放。
- 发布与合入先提交意图，再发请求，再事务性核对回执。发布恢复通过 `lookup_publication` 查询候选分支和变更记录。模型、Git 和网络调用不能持有 SQLite 写事务。签名使用 Ed25519，验收还须核对本实例信任的签发公钥。旧版未经签发的仿真证据不得放行。
- 详细测试入口和真实验收缺口见[验收矩阵](acceptance.md)。

## 架构选型与本地单机拓扑

以下选型落实 [D1–D8](delivery.md#决策记录) 全部锁定结论；真实外部适配按 [S2 / S5](delivery.md#分阶段实施) 实测留证。

| 领域 | 0.5 锁定选型 | 取舍与扩展边界 |
| --- | --- | --- |
| 控制面与双入口 | Python 核心模块化单体（FastAPI + Pydantic）+ CLI 一等入口 + 轻量 TypeScript 严格三视图 Web UI，HTTP + SSE | 单进程单写者事务维护批准、调度与对账，零分布式协调开销；CLI 与 Web 共用 `127.0.0.1` 控制面，杜绝双写。 |
| 持久化与方案源 | 默认 **SQLite（WAL 模式 + 单写者事务与租约代数校验）+ 本地内容寻址对象库**；方案采用 **Git-native（YAML/Markdown）双向导入导出 + DB 状态索引**（D6、D7） | 零外置数据库门槛，原生支撑离线 L0/L1 自测与单机自举；仓储接口抽象保留 PostgreSQL 团队部署扩展路径。 |
| 执行面与隔离 | 本地 Git Worktree 与 Linux Docker，支持 Codex CLI、Antigravity CLI 和离线替身 | 开发、验证、审查分别运行，缺失隔离能力时阻断。L0 采用内存仿真。 |
| 交付面与托管适配 | 内置第 0 环境 **`LocalBareGitAdapter`**；真实托管 **GitHub 首发**，与 GitLab、Bitbucket Cloud、Bitbucket DC 共用 M6 契约；本地默认 **Polling-first（ETag 条件请求）**，公网部署可选 Webhook（D1、D8） | 无公网回调即可本地闭环；按实测能力分档执行受保护自动合入或受控人工合入+事后树核对，绝不绕过仓库门禁。 |

### 本地单机运行时拓扑

CLI 与轻量 TypeScript 三视图 Web UI 统一通过本机 `127.0.0.1` 访问同一个 Python FastAPI 守护进程（`forgecruise daemon`），由进程内单写者状态机独占 SQLite 写事务与对象库写入；离线自测与真实交付仅通过切换 M3 / M6 适配器实现，核心领域逻辑零改动。

```mermaid
flowchart LR
  CLI["CLI 一等入口"] --> API["Python FastAPI 控制面 (127.0.0.1)"]
  WEB["轻量 TS 三视图 Web UI"] --> API
  API --> DB["SQLite WAL + 本地内容寻址对象库"]
  API --> WT["本地 Git Worktree 隔离区 (Docker)"]
  WT --> AG["Agent 适配层 (Codex CLI / SimAgent)"]
  API --> GIT["托管适配层 (LocalBareGit / 外部托管适配器)"]
```

## 模块职责与接口（M1–M8）

```mermaid
flowchart LR
  U["工程师 (CLI / 三视图)"] --> M1["M1 方案与授权"]
  U --> M5["M5 证据与验收"]
  M1 --> M2["M2 调度与预算"]
  M2 --> M3["M3 隔离执行 (Codex / SimAgent)"]
  M3 --> M4["M4 独立审查与验证"]
  M4 --> M5
  M4 -->|修复| M2
  M5 -->|退回| M2
  M5 --> M6["M6 合入网关 (LocalBare / 托管平台)"]
  M6 --> G["Git 托管平台 (本地 Bare / 外部平台)"]
  M2 --> M7["M7 持久化与对账"]
  M6 --> M7
  M7 --> M8["M8 Harness (L1 靶场 + L2 观察)"]
  M8 -->|提案| M1
```

全部模块经 M7 写状态与审计；M2 为调度状态的唯一写者；M3 与 M6 各自内置一等离线替身（`SimAgent`、`LocalBareGitAdapter`）及真实适配器；M4 的只读审查会话与控制面直跑测试运行器完全隔离。

| 模块 | 名称 | 核心职责 | 接口契约 | 输出与限制 |
| --- | --- | --- | --- | --- |
| M1 | 方案与授权 | 版本差异、条款结构、冲突检测、Git-native 同步与审批 | `saveDraft`、`importGitPlan`、`exportGitPlan`、`approve`、`resolve` | 冻结条款、受保护路径、必测清单与多维预算；默认禁自批，Solo 强制审计标记 |
| M2 | 调度与预算 | 任务图验图、越权写集拦截、单写者租约、多维配额与失效传播 | `schedule`、`reserve`、`cancel` | 限权任务票据与单调 `lease_epoch`，不授远端写权 |
| M3 | 隔离执行 | 管理本地 Worktree（Docker），调用 `CodexCLIAdapter` / `AntigravityCLIAdapter` / `SimAgent` | `plan`、`start`、`inspect`、`stop` | 任务图、控制面 `git diff` 提纯补丁与用量；模型输出视作不可信输入 |
| M4 | 独立审查与验证 | 新建干净验证 Worktree 直跑必测项，并启全新只读审查会话 | `review`、`verify` | 绑定基线、本地合入树与纯净补丁的签名结果及反例 |
| M5 | 证据与验收 | 汇总条款证据、生成不可变证据包、处理按条款退回或整项接受 | `assemble`、`decide` | 不可变证据包、退回记录或单次合入授权 |
| M6 | 合入网关 | 能力探测、推送候选分支/建更新 PR、回写摘要、条件合入与对账 | `capabilities`、`publishCandidate`、`publishSummary`、`normalize`、`readSnapshot`、`enqueue`、`lookup`、`cancel` | 独占远端写凭据；按 D8 分档执行自动合入或人工合入引导+事后树核对 |
| M7 | 持久化与对账 | SQLite (WAL) 默认/PG 可选仓储、事务发件箱、对象清单、留存 GC 与迁移 | `append`、`reconcile`、`gc`、`export`、`restore` | 有序事实与校验清单，严禁导出密钥 |
| M8 | Harness | 事件聚合、L1 离线靶场 A/B 对照、L2 持续观察与退化回滚建议 | `measure`、`evalL1`、`propose`、`evaluate` | 脱敏报告与待批提案，无权限、预算上限或门禁写权 |

## 实体与核心不变量

| 实体关系 | 键与约束 |
| --- | --- |
| `Project 1→N Plan 1→N Revision 1→N Clause` | 项目绑定单仓与同步目录；版本键为方案+递增序号，条款持稳定 ID 与内容摘要；Revision 同步冻结 `protected_paths`、`verify_commands` 与 `solo_mode`。 |
| `Revision N↔N Revision` | `Dependency` 记录上下游版本、依赖类型与契约摘要；按项目单写者串行变更依赖图，严禁自依赖与回路。 |
| `Revision 1→N Approval`，`1→0..1 Run` | 签字强绑定正文、条款、受保护路径、依赖、多维预算与策略摘要（Solo 记录 `solo_mode=true`）；唯一启动键为批准版本，重试沿用同一 `Run`。 |
| `Run 1→N Node 1→N Attempt` | 节点 DAG 无环，与条款多对多且显式声明 `read_paths`/`write_paths`；尝试键含节点、序号与单调 `lease_epoch`；预算账以 `attempt_id + seq` 幂等去重。 |
| `Run 1→N Candidate 1→N Evidence` | 候选固定 `head_sha`、`base_sha` 与控制面必算的 `local_merge_tree_sha`（远端 `remote_merge_tree_sha` 按能力可选）；审查与测试独立签名，证据按 SHA-256 寻址。 |
| `Candidate 1→N Bundle 1→N Decision` | 包内逐条引用证据与运行时指纹；每包最多一条有效终局裁决，接受对应至多一条 `MergeIntent`。 |
| `Run 1→N Exception`，`Project 1→N Experiment` | 活跃例外按根因与影响范围唯一，收归流水线态势展示；实验绑定提案版本、审批、L1 基线对照、L2 样本集与回滚版本。 |

所有冻结对象按固定字段顺序、UTF-8 与显式空值规范计算摘要。已提交快照只追加；草稿基于 `ETag`/行版本乐观锁并发控制，过期写入返回 `412`；批准在单写者事务内复验权限、依赖与摘要，新草稿不改写已批准快照。

## 执行状态机与原子守卫

```mermaid
stateDiagram-v2
  [*] --> Queued
  Queued --> Running
  Running --> Checking
  Checking --> Ready
  Checking --> Repair
  Ready --> Repair
  Repair --> Running
  Ready --> Accepted
  Accepted --> Merged
  Accepted --> Checking
  Running --> Blocked
  Blocked --> Queued
  Blocked --> Closed
  Merged --> [*]
  Closed --> [*]
```

草稿与待批属于版本态；批准后创建 `Queued`。合入优先依赖在启动前等待，契约依赖在开发完成后等待上游合入；候选发布、只读审查、干净验证与打包属 `Checking`。全局守卫优先于普通转移边。

| 状态转移 | 原子守卫与动作 |
| --- | --- |
| `Queued → Running` | 版本有效、阶段依赖满足、多维配额可预占。首次派发规划，任务图通过条款映射与防篡改写集验图后再派开发票据。 |
| `Running → Checking → Ready` | 汇合允许路径补丁且上游已真实合入；M4 干净验证 Worktree 全绿、全新只读审查无阻断、逐条款证据齐全并签名，按需经 M6 `publishCandidate` 后发包。 |
| `Checking / Ready → Repair → Running` | 可修缺陷或指定人按条款退回：原子扣减 1 轮修复额度并核验时长/Token/金额余量，关联反例与新尝试，作废旧放行；任一维度触顶转 `Blocked`。 |
| `Ready → Accepted → Merged` | 指定人按包摘要接受，M6 按 D8 档位执行受保护自动合入或人工合入后经 `lookup` 核对树摘要与凭据一致方终结。接受本身不等于合入。 |
| `Ready / Accepted → Checking` | 目标分支漂移、队列组合重建或验证输入变动，立即撤销有效放行，重建候选并全量复审重验生成新包。 |
| `任意非终态 → Blocked` | 依赖失效、授权或任一维度预算触顶、防篡改拦截、语义冲突或远端结果未知：冻结票据并写入根因聚合例外与恢复条件。 |
| `Blocked → Queued / Closed` | 完成对账、版本有效且授权人处置例外后重排；撤回或被替代则关闭，改绑须另立新版本。 |

撤回先阻断再关闭。一旦发出 `publishCandidate` 或 `enqueue` 远端请求即锁定意图，撤回、替代或策略变更显示“等待远端裁决”，严禁提前宣告撤销；确认已合入按 `Merged` 结单，确认未生效或已取消后才提交失效事务。

## 调度、并发与 Worktree 防篡改契约

### 单写者调度与租约代数

SQLite 开启 `WAL` 模式，控制面唯一调度循环在串行写事务中执行状态跃迁、预算预占与任务领取，每份票据签发单调递增的 `lease_epoch`。所有执行回写与推进必须满足 `WHERE attempt_id = ? AND lease_epoch = ?`，过期或撤回后的迟到写回一律拒收。PostgreSQL 扩展实现沿用同一条件更新语义。

节点就绪条件：全部前驱成功、跨方案阶段依赖满足、多维配额可预占且写集与运行中节点无交集。按等待时长公平轮转，首版默认全局 2 个并行执行槽位，节点写集按规范相对路径排序加锁。

### 本地 Worktree 防篡改 4 条硬契约（D2）

默认本地 Git Worktree 模式下，通过以下 4 条不可绕过的硬契约闭合防篡改边界（Docker 只读根文件系统，独立工作区挂载）：

1. **契约 1 — M1 冻结受保护路径与不可变必测清单**：批准快照显式冻结 `protected_paths`（默认锁定 `tests/`、验收脚本、CI/规则配置与 `.forgecruise/` 策略文件）与 `verify_commands`。未经批准条款明示授权，开发节点禁止修改任何受保护路径。
2. **契约 2 — M2 任务图越权写集硬拒绝**：任务图须为每节点声明 `read_paths`、`write_paths` 与条款映射；M2 验图检测到 `write_paths` 与 `protected_paths` 相交且未获得独立精确路径批准、含 `..` 路径穿越、绝对路径或指向 `.git/` 时直接硬拒绝，不发票据并落盘安全审计事件。
3. **契约 3 — `.git`/hooks、凭据与运行时隔离**：每次 Attempt 运行于独立本地工作区，所有 Git 调用强制附加 `-c core.hooksPath=/dev/null` 封堵钩子投毒；执行进程置于 Codex sandbox 中并采用环境变量白名单，**彻底剥离 Git 远端 push 凭据、托管 API Token 与管理密钥**；同时分配独立 `TMPDIR`、工具缓存目录与动态端口区间，阻断并发串扰。
4. **契约 4 — M4 干净验证 Worktree + 控制面直跑测试 + 全新只读独立审查**：M4 严禁复用 M3 开发目录。验证时控制面从批准基线新建**全新干净验证 Worktree**，仅打入通过路径/符号链接/子模块越界校验的允许路径 `git diff` 补丁；核对未授权路径与基线一致，已批准的精确路径改动须额外恢复并运行原冻结测试，再以 `-c core.hooksPath=/dev/null` 由 **Python 控制面直接运行 `verify_commands`** 采集真实退出码与日志（绝不采信 LLM 自述通过）。独立审查另启**全新只读 Codex CLI 会话**（零 M3 历史上下文、强制只读沙箱、仅注入冻结条款与纯净 diff，支持配置独立审查模型）。

## Codex CLI 执行协议与多维预算计量

`CodexCLIAdapter` 与内置离线 `SimAgent` 实现同一 Agent 端口协议：

- **非交互启动与进程组托管**：以独立进程组（`start_new_session=True`）非交互启动（开发期 `codex exec --json --sandbox workspace-write`，审查期 `codex exec --json --sandbox read-only`），锁定工作目录至隔离 Worktree，关闭 stdin，指令与模型参数由适配器集中拼装。
- **JSON 事件流与双看门狗**：逐行解析 stdout 结构化事件写入对象日志并推送 SSE；同步运行**单次墙钟超时**与**无输出静音看门狗**。触顶或取消时对整进程组发 `SIGTERM`，宽限 5 秒后仍存活则 `SIGKILL` 清场，防止孤儿进程残留。
- **控制面 `git diff` 提纯补丁**：不信任模型直接输出的文本补丁。尝试结束后由控制面在 Worktree 执行 `git status --porcelain` 与 `git diff --binary`，执行 4 项硬检：① 变更路径为节点 `write_paths` 子集且不触及 `protected_paths`；② 禁止新增指向工作区外的符号链接；③ 禁止未声明的二进制大文件或子模块指针篡改；④ 通过后生成规范补丁并按 SHA-256 存入对象库。
- **五维预算硬熔断（D3）**：从事件流提取 Token 与墙钟毫秒，按 `attempt_id + seq` 幂等记账，监控 **5 个硬维度**：① 修复轮次（默认 ≤2 轮，含人工退回）；② 基础设施重试（默认 ≤1 次）；③ 单次/总墙钟时长；④ 累计 Token 上限；⑤ 可选法币金额上限（仅配置锁定单价时生效，缺单价记 `cost_unit=unknown` 并由前四维刚性兜底）。任一维度触顶即刻熔断并生成唯一例外。

## 证据包摘要与合入竞态

```mermaid
sequenceDiagram
  participant E as 工程师
  participant B as M5 证据与验收
  participant Q as M6 合入网关
  participant G as 托管平台适配器
  E->>B: 按包摘要接受
  B->>Q: 持久化单次合入意图
  Q->>G: 重读快照并核对能力档位
  alt 档位 A (严格保护规则或合入队列)
    loop 必需检查或原生批准尚未完成
      Q->>G: 保留同一意图，轮询快照
    end
    Q->>Q: 复核授权、证据和保护条件
    Q->>G: 发送条件合入或入队请求
    alt 任一条件失效
      G-->>Q: 拒绝且未更新
      Q-->>B: 撤销放行并转 Checking 重验
      B-->>E: 生成新包重新验收
    else 远端确认合入
      G-->>Q: 合入凭据与最终提交
      Q->>G: lookup 核对最终树摘要
      Q-->>B: 对账并回填 Merged
      B-->>E: 闭环完成
    end
  else 档位 B (一般仓或 Solo 生产分支)
    Q-->>B: 转受控人工合入引导并列明缺口
    B-->>E: 原生受保护界面人工合入
    Q->>G: 轮询或事件触发 lookup 核对树与凭据
    Q-->>B: 树一致回填 Merged (偏差则阻断告警)
  end
```

不可变证据包摘要覆盖：仓库与目标引用、方案与上游契约摘要、冻结 `protected_paths` 与 `verify_commands`、任务图、候选 `head_sha`、目标 `base_sha`、**控制面必算 `local_merge_tree_sha`**（可选 `remote_merge_tree_sha`）、依赖锁、运行时与工具链指纹（Python/Git/Codex 版本及沙箱或可选镜像摘要）、策略版本、只读审查身份与结论、控制面直跑测试产物清单。缺项、验签失败或对象损坏一律拒收；验收签字强绑定当前包摘要，不可跨包平移。

M6 对同一目标分支串行派发；审批撤销、规则变动、检查重跑或基线漂移均按[放行与降级规则](platforms.md#放行与降级规则)冻结放行或作废旧包；超时进入未知态一律先 `lookup` 对账，禁止盲重发。

## HTTP/SSE 契约与本地认证

### 本地认证与服务端防自批

- 控制面仅监听 `127.0.0.1`。初始化时签发管理员个人凭据，后续由管理员为每名成员绑定 Git 身份、授权、轮换或撤销。目录权限为 `0700`，令牌文件为 `0600`。
- 认证后由服务端解析个人身份与角色。客户端提交的身份和角色不能提升权限。团队互批互验，Solo 逐项目授权并逐版本记录。

### `/v1` 核心 HTTP 与 SSE 接口

所有写操作强制携带 `Idempotency-Key` 与 `If-Match`：按项目、主体、操作与键记录请求摘要与首次响应，同键异体返回 `409`；版本过期返回 `412`；越权返回 `403`；依赖环、缺条款或越权写集等语义错返回 `422`；长异步任务返回 `202` 与任务 ID。

| 方法与路径 | 请求重点 | 返回重点 |
| --- | --- | --- |
| `GET /v1/plans`，`POST /v1/plans`，`PATCH /v1/plans/{id}/draft` | 筛选列表；起草条款、受保护路径、依赖与基版 | 方案列表；`draftId`、`etag`、版本差异（冲突返回 `412` 与差异） |
| `POST /v1/plans/{id}/sync` | 同步方向（`import` / `export`）与 Git-native 路径 | 版本摘要、差异文件清单与乐观锁 `etag` |
| `POST /v1/plans/{id}/revisions`，`POST /v1/revisions/{id}/approve` | 提交冻结快照；批准摘要、可选替代对象与 `Actor` | `revisionId`、`runId`、受影响下游链与 `solo_mode` 标记 |
| `GET /v1/runs`，`GET /v1/runs/{id}`，`GET /v1/runs/{id}/logs` | 流水线列表、单次运行详情、按节点/尝试分页或流式日志 | DAG 节点态、Worktree 进度、五维预算余量、日志片段与可执行动作 |
| `POST /v1/runs/{id}/cancel` | 撤回理由与 `If-Match` | 实际状态（已发远端请求时标“等待远端裁决”） |
| `GET /v1/bundles`，`GET /v1/bundles/{id}`，`POST /v1/bundles/{id}/decisions` | 验收包详情与逐条款证据；接受或按条款退回（含实际/预期与理由） | 包摘要、双栏门禁状态、合入档位、`decisionId` 与下一状态 |
| `GET /v1/exceptions`，`POST /v1/exceptions/{id}/resolve` | 按根因聚合的阻塞异常筛选；授权人处置与增量预算理由 | 异常列表与受影响方案；审计 ID 与恢复后状态 |
| `GET /v1/projects/{id}/capabilities` | 探测或读取当前托管平台实测能力 | 三态能力矩阵、合入档位（`protected_auto_merge` / `guided_manual_merge`）与探测时间 |
| `GET /v1/events` | SSE 订阅：支持 `Last-Event-ID` 断点续传与 `project`/`runId` 过滤 | 首包下发快照与当前 `seq`，后续按 `seq` 增量推送；缺口客户端补读对齐 |
| `POST /v1/experiments`，`GET /v1/experiments/{id}/report` | Harness 提案与基线；查询 L1 靶场 A/B 与 L2 观察报告 | 待批提案 ID、脱敏指标对比与退化状态 |

按条款退回示例（`POST /v1/bundles/bnd-02/decisions`，`If-Match` 为当前版本，`Idempotency-Key: decision-17`）：

```json
{"digest":"sha256:bnd02","action":"return","clauses":["C2"],"actual":"timeout=0","expected":"timeout=3000","reason":"配置空值未触发默认超时回退"}
```

事务响应与发件箱事件：

```json
{"decisionId":"dec-17","runId":"run-042","state":"Repair","remainingRepairs":0}
```

```json
{"schema":1,"id":"ev-17","type":"BundleReturned","project":"core-service","aggregate":"run-042","seq":17,"at":"2026-01-08T08:00:00Z","actor":"reviewer-a","cause":"dec-17","data":{"bundle":"bnd-02","clause":"C2","round":2}}
```

## CLI 命令面与 Git-native 同步

CLI 与三视图共用本地 FastAPI 控制面，全命令支持 `--json` 及**确定性退出码**：`0` 成功、`2` 参数/格式校验错、`3` 乐观锁或幂等冲突（`412`/`409`）、`4` 权限/防自批/门禁阻断、`5` 远端托管或基础设施故障、`6` 多维预算熔断。

### Git-native 方案同步契约（D7）

方案正文存放在目标仓库 `.forgecruise/plans/<plan-id>.yaml`（或带 YAML frontmatter 的 `.md`），包含稳定条款 ID、验收样例、依赖声明、冻结 `protected_paths` 与 `verify_commands`。`plan import` 校验结构与摘要后按乐观锁写入 DB 索引，冲突返回退出码 `3` 并打印差异；`plan export` 按规范字段序回写文件，保持 Git diff 干净可读，兼顾本地编辑器/PR 审阅与控制面事务一致性。

### 完整 CLI 命令面

| 命令 | 核心子命令与职责 | 典型场景与契约要点 |
| --- | --- | --- |
| `forgecruise init` | 初始化项目配置、SQLite 存储、对象库与 `.forgecruise/` 模板，选定适配器（`local-bare` / `github`） | `--json` 输出项目 ID 与初始化摘要 |
| `forgecruise doctor` | 体检 Python/Git/Codex CLI 版本、Worktree hooks 隔离、托管凭据与能力档位 | 异常项返回非零退出码并给出修复建议 |
| `forgecruise plan` | `new` / `import` / `export` / `diff` / `show`：Git-native 方案管理与草稿对比 | 终端完成起草、导入导出与差异审查 |
| `forgecruise review` | `comment` / `resolve-comment` / `list`：锚定条款版本的评论与阻断标记 | 终端轻量评审与阻断清理 |
| `forgecruise approve` | 校验摘要并批准版本（支持 `--supersede <rev>`、双签或显式 Solo 标记） | 原子冻结快照并创建唯一 Run |
| `forgecruise run` | `list` / `show` / `logs` / `cancel` / `retry`：观测与控制执行生命周期 | `logs --follow` 消费 SSE 实时日志流 |
| `forgecruise status` | 汇总 DAG 态势、Worktree 槽位、五维预算余量与阻塞摘要 | `--watch` 实时刷新，等价流水线态势视图 |
| `forgecruise accept` | 展示整项证据摘要、按包摘要签字接受并触发 M6 合入或人工引导 | 强绑定 `--digest`，防误签旧包 |
| `forgecruise return` | 指定 `--clause`、`--actual`、`--expected`、`--reason` 按条款退回 | 原子扣减修复轮次并派发新尝试 |
| `forgecruise exception` | `list` / `show` / `resolve`：按根因查看并由授权人处置阻塞例外 | 支持增量预算授权与审计落盘 |
| `forgecruise harness` | `metrics` / `eval-l1` / `propose` / `report` / `rollback`：指标复算与双层验效 | 首版完整承载 Harness 报告与对照操作 |
| `forgecruise sim` | `run` / `replay`：调度 `SimAgent` + `LocalBareGitAdapter` 离线回归与故障注入 | 支持 `--seed` 复现与 L1 CI 门禁 |

## 适配、恢复与本地运维

- **一等适配解耦**：Agent 端口（`CodexCLIAdapter`、`SimAgent`）与 Git 端口（`LocalBareGitAdapter`、`GitHubAdapter` 及后续多平台适配器）均为可配置一等实现，供应商私有字段仅落扩展区，不侵入核心状态机。
- **Polling-first 与事务发件箱**：本地默认以 ETag 条件轮询同步远端 PR/审批/检查并按配额水位退避；公网部署可选 Webhook（校验签名与防重放，验签失败自动降级轮询）。发件箱与状态、预算账同事务提交，至少一次投递，消费端按 `consumer + event_id` 去重、按 `seq` 补读。
- **崩溃与未知态恢复**：外发请求前同事务落盘意图键，重启先 `lookup` 句柄与目标历史：确认已执行仅回填一次，确认未执行方同键重试，仍未知保持阻断并告警。预占配额在结算或确认取消后释放。
- **留存、凭据与迁移（D4、D6）**：产物先暂存、校验 SHA-256 再落盘；默认留存 90 天或最近 N 次运行（支持手动 Pin），无引用对象经 **7 天 GC 宽限**清理并保留摘要与缺失标记（禁放行）。密钥严禁入库或入包，优先环境变量/Keyring/短期安装 Token，内置 90 天轮换提醒。迁移前先停派发、排空运行并固定 SQLite 快照与对象清单；空实例导入先只读核验摘要与零密钥，再重配凭据并核对远端后启用。
- **可观测与锁止**：结构化日志携带 `project_id / run_id / attempt_id / lease_epoch / intent_id`；重点监控最老排队时长、租约过期、未知意图、防篡改拦截、多维预算异常与 ETag 限流余量。发现未知合入、受保护路径校验不符或签名错误立即锁定对应目标并告警。
