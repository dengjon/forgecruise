# 架构与源码地图：模块职责、状态跃迁与扩展点索引

ForgeCruise 采用与 FastAPI、Pydantic 一致的**顶层扁平化包结构**：Python 核心代码直接位于仓库根目录 [`forgecruise/`](../../forgecruise/)，前端只读工程控制台位于 [`web/`](../../web/)，无多余的嵌套包装层。

---

## 一、全仓目录与模块职责速查

### 1. Python 控制面内核（`forgecruise/`）

| 模块路径 | 核心类 / 函数 | 职责边界与关键不变量 |
| --- | --- | --- |
| [`forgecruise/config/`](../../forgecruise/config/) | `ProjectConfig`, `WorkspaceConfig`, `OrcaConfig`, `SandboxKind`, `WorkspaceContext`, `resolve_workspace` | 统一解析单仓 `.forgecruise/config.yaml` 与多项目控制面 `.forgecruise/workspace.yaml`、`local.yaml`（含 `sandbox`、`review_runner`、`orca` 与环境变量 `FORGECRUISE_SANDBOX` / `FORGECRUISE_REVIEW_RUNNER` 覆盖），支持 `FORGECRUISE_WORKSPACE` + `git remote origin` 自动反查。 |
| [`forgecruise/repos.py`](../../forgecruise/repos.py) | `RepoManager`, `RepoSyncResult` | 管理多项目模式下的隔离托管克隆（`.forgecruise/state/repos/<id>`）、远端同步与语言无关的 `setup_cmd` 初始化。 |
| [`forgecruise/workspace_daemon.py`](../../forgecruise/workspace_daemon.py) | `WorkspaceDaemon`, `WorkspaceTickResult`, `build_project_engine` | 多项目工作区守护进程：按周期单次同步控制面 `main` 与 `fc/state`，以隔离 `RuntimeStore`/worktree 驱动全工作区项目，统一执行全局与单项目并发上限、错误隔离，并暴露无副作用的 `inspect_pending_work(...)`。 |
| [`forgecruise/handoff.py`](../../forgecruise/handoff.py) | `GitStateChannel`, `ControlPlaneSyncer` | 基于孤儿分支 `fc/state` 的跨平台交接通道与控制面同步器，通过 `git push` 乐观并发锁实现原子认领，并向共享控制台上报远端本机 Dispatch 状态与失败摘录。 |
| [`forgecruise/models/`](../../forgecruise/models/) | `SpecContract`, `HandoffEnvelope`, `ProjectSummary`, `RunRecord`, `TimelineStep`, `ReviewFinding`, `EvidenceBrief`, `ArchitectureSnapshot`, `StructuralDiff`, `Lesson` | 全系统唯一的 Pydantic 领域模型与状态枚举包（拆分为 `enums`、`core`、`architecture`），前后端通过 OpenAPI 自动共享。 |
| [`forgecruise/ports.py`](../../forgecruise/ports.py) | `SpecStore`, `WorkspaceSandbox`, `AgentRunner`, `GitHostAdapter` | 四大结构化扩展协议（`Protocol`）；从接口签名层面固化 `run_review` 零经验参数约束，并预留 `session_ref` 与 `report_worktree_status` 等面向可选外部 ADE 的扩展钩子。 |
| [`forgecruise/specs.py`](../../forgecruise/specs.py) | `FilesystemSpecStore` | 解析与回写 Markdown + YAML 契约，支持 `retarget_specs` 与 `create_promotion_spec`、三色 DFS 依赖环检测，管理 `active/` 到 `archive/` 的归档迁移。 |
| [`forgecruise/workspace.py`](../../forgecruise/workspace.py) | `GitWorktreeSandbox`, `evaluate_path_boundaries`, `build_sanitized_env`, `validate_poc_rel_test_path` | 创建隔离工作区、强制注入 `-c core.hooksPath=/dev/null`、剥离敏感环境变量凭据、确定性校验路径边界与 `verify_cmd`，并提供 `run_ephemeral_poc_test` 在 `<state_dir>/poc-scratch/<uuid>` 独立临时工作树中执行 PoC 复现测试并无条件清理。 |
| [`forgecruise/review/`](../../forgecruise/review/) | `ReviewOrchestrator`, `enforce_frozen_delta_scope`, `evaluate_convergence_progress`, `partition_diff_shards`, `apply_skeptic_verdicts`, `select_poc_eligible_findings`, `classify_poc_execution`, `apply_poc_outcome` | 三层零经验收敛审查编排器：冻结增量范围与单调收敛守卫、Round 0 大 Diff 分片与去重、独立 Skeptic Verifier 误报过滤，以及临时沙箱 PoC 复现验证门控（“无复现，不阻塞”）与只读工作区断言。 |
| [`forgecruise/store/`](../../forgecruise/store/) | `RuntimeStore` | 单写者 SQLite（WAL 模式）运行时存储包（拆分为 `schema`、`runs_mixin`、`specs_mixin`、`events_mixin`、`local_pr_mixin`），维护 `specs_index`、`runs`、`timeline_steps`、`review_findings`、`events`、`local_prs` 与 `local_commit_statuses` 表及异步 SSE 广播队列。 |
| [`forgecruise/engine/`](../../forgecruise/engine/) | `WorkflowEngine` | Dispatch 内循环与 Converge 外循环双状态机、并行波次 `tick()` 与按目标分支串行化的 Merge Queue（`path_overlap_policy` 路径重叠避让、`merge_freshness_policy` 试合并复验、信号量限流）、进展感知超时续跑（`coding_timeout_sec`/`review_timeout_sec`/`max_coding_continuations`）、Promotion Spec 集成流转、启动期中断任务对账恢复与契约防篡改守卫。 |
| [`forgecruise/scheduler.py`](../../forgecruise/scheduler.py) | `ConcurrentScheduler`, `ProcessFileLock`, `OrchestratorLockError`, `SchedulerSummary` | 事件驱动持久化线程池调度器（基于 `wakeup_event` 完成回调即时补位与解锁下游依赖，消除队头阻塞、事件去重 `scheduler.deferred`、工作线程崩溃自动降级至 `needs_human` 与两阶段优雅停机）及基于 `fcntl.flock(LOCK_EX \| LOCK_NB)` 的单写者进程文件锁（释放时不删除 inode）。 |
| [`forgecruise/runners/`](../../forgecruise/runners/) | `MockRunner`, `CodexRunner`, `AntigravityRunner` | 零算力离线确定性剧本执行器（`mock.py`）、`codex exec --json` 适配器（`codex.py`）与 Antigravity CLI 适配器（`antigravity.py`）。 |
| [`forgecruise/ade/orca.py`](../../forgecruise/ade/orca.py) | `resolve_orca_cli_bin`, `OrcaCLIClient`, `OrcaWorktreeSandbox`, `OrcaAgentRunner` | 可选 Orca ADE 集成后端：Linux 安全二进制解析（规避 `/usr/bin/orca`）、零焦点抢占后台 worktree 与 `--unread` 状态投影、跨平台 PR/MR 链接挂载，以及支持对话续跑与独立隔离审查会话的 `AgentRunner`。 |
| [`forgecruise/hosts/`](../../forgecruise/hosts/) | `LocalGitAdapter`, `GitHubCLIAdapter`, `GitLabAdapter`, `BitbucketAdapter` | 离线本地双树合并器（`local.py`）、GitHub `gh pr` + GitHub App 适配器（`github.py`）、GitLab REST 适配器（`gitlab.py`）与 Bitbucket Cloud/Server 适配器（`bitbucket.py`）。 |
| [`forgecruise/harness/`](../../forgecruise/harness/) | `compute_telemetry`, `build_harness_snapshot`, `build_evidence_brief`, `build_architecture_snapshot`, `compute_structural_diff`, `FilesystemLessonStore`, `LessonInjector` | 耗时与质量遥测聚合、失败聚类、只读改进建议、人审决策简报（`evidence.py`）、AST 活架构快照（`architecture.py`）、2 跳爆炸半径结构 Diff（`structural_diff.py`），以及仅向编码阶段注入激活经验的筛选器。 |
| [`forgecruise/api/`](../../forgecruise/api/) | `create_app`, `create_workspace_app`, `create_demo_workspace` | 统一单/多项目路由的严格只读 `/api/*` REST 接口（拆分为 `events`、`workspace_loader`、`routes`、`demo`、`app`，含 `GET /api/projects`、`GET /api/architecture` 与 `?project=`/`?owner=` 筛选）、跨项目聚合 WAL + `fc/state` 的 `/api/events` SSE 实时流、`web/dist` 静态托管与一键演示工作区工厂。 |
| [`forgecruise/cli/`](../../forgecruise/cli/) | `app`, `main` | 基于 `Typer` + `Rich` 的模块化命令行入口（拆分为 `runtime`、`workspace_cmds`、`bot_cmds`、`spec_cmds`、`run_cmds`、`primitives_cmds`、`harness_cmds`、`doctor_cmd` 与轻量装配门面 `main.py`，新增 `harness arch`），所有子命令均支持 `--json` 输出与确定性退出码。 |

### 2. 三视图只读 Web 工程控制台（`web/`）

| 模块路径 | 职责说明 |
| --- | --- |
| [`web/scripts/export_openapi.py`](../../web/scripts/export_openapi.py) | 从 `forgecruise.api.app` 导出确定性 OpenAPI JSON，供 `openapi-typescript` 生成 [`schema.d.ts`](../../web/src/api/schema.d.ts)。 |
| [`web/src/api/client.ts`](../../web/src/api/client.ts) | 纯 `GET` 类型化请求封装（含 `listProjects()`、`getArchitecture()` 与多维筛选参数）及按事件作用域分发的 `EventSource("/api/events")` 实时自动刷新 Hook。 |
| [`web/src/App.tsx`](../../web/src/App.tsx) | 顶部命令栏集成 `Specs`/`Runs`/`Harness` 三视图导航、**Project 切换器（`All Projects` 或单项目）**、**Owner 筛选器（`All` / `Mine` 持久化至 `localStorage` / 团队成员）**、全量 URL 查询参数双向同步、防抖分作用域 SSE 刷新及明暗主题切换。 |
| [`web/src/views/SpecsView.tsx`](../../web/src/views/SpecsView.tsx) | Live-Ops 分区 Specs 工作台：顶部 Live Ops 漏斗统计与运行中任务直跳胶囊、高对比度 `Needs You` 横幅（无待处理门控时零占位）、严格三分区（`Active Pipeline` / `Draft Pool` / `Archive`）与多维组合筛选/分组栏。 |
| [`web/src/components/SpecTable.tsx`](../../web/src/components/SpecTable.tsx) | 默认高密度单行 Specs 表格视图：区分 `Runnable`/`Blocked` 就绪态、集成分支与 Promotion 进度条、阻塞上游跳转、PR/Run 快捷跳转与可折叠分组。 |
| [`web/src/components/StacksDagView.tsx`](../../web/src/components/StacksDagView.tsx) | `Active Pipeline` 专属集成分支栈与左至右拓扑深度 DAG 视图：展示 Promotion 栈合并进度条，悬停节点无抖动高亮上游阻塞项与下游依赖项。 |
| [`web/src/utils/convergence.ts`](../../web/src/utils/convergence.ts) | 纯函数轮次归组与收敛差分工具：按 `round_num` 归组执行步骤与审查发现、区分主步骤与轻量校验微步骤（`path_check`/`pr_sync`）、计算跨轮收敛标签（`fixed`/`recurred`/`escalated`/`new`/`open`）与阶段延迟瀑布流分段。 |
| [`web/src/views/RunsView.tsx`](../../web/src/views/RunsView.tsx) | 实时执行监控与决策简报视图（拆出 `EvidenceBriefCard`、`ChangedFilesPanel`、`FindingRow`、`RunSidebar`、`RunRoundCard`）：顶部首屏展示确定性 **Evidence Brief** 与不掩盖降级风险的 **Risk & Downgrade Audit**；`Changed Files` 集成 2 跳爆炸半径 SVG 拓扑、符号/签名变更表与按层 `+N / -M` 文件树；时间线保留轮次收敛卡片与头尾智能摘录日志。 |
| [`web/src/views/HarnessView.tsx`](../../web/src/views/HarnessView.tsx) | 高信噪比 Harness 诊断与活架构视图：顶部支持 `Diagnostics & Lessons` 与 `Architecture Map`（[`ArchitectureMapPanel.tsx`](../../web/src/components/ArchitectureMapPanel.tsx)）双分区切换——前者聚焦未解决风险、四态 KPI、四阶段延迟、失败聚类与 `specs/lessons/` 经验目录；后者由 `GET /api/architecture` 实时驱动，支持宏观分层泳道浏览与微观模块上下游依赖钻取。 |
| [`web/src/components/SpecDrawer.tsx`](../../web/src/components/SpecDrawer.tsx) | 侧滑契约抽屉：按需懒加载 `GET /api/specs/{id}` 全量契约并提供安全 Markdown `Rendered`/`Raw` 切换，展示 Owner/Reviewers/Dispatch Mode、远端 Dispatch 错误摘录、完整 Run 历史、外链 PR、Promotion 成员互跳、上下游依赖状态导航与一键复制 CLI 命令。 |
| [`tests/hygiene/test_architecture_guard.py`](../../tests/hygiene/test_architecture_guard.py) | 零外部依赖的确定性 CI AST 架构防腐蚀守卫：强制验证 L0–L4 分层依赖方向、包级无环、`hosts/` 与 `runners/` 横向零耦合、Python/TS 文件规模棘轮上限以及独立审查器认识论隔离静态签名。 |

---

## 二、执行状态机与关键防线数据流

```mermaid
flowchart TD
    Start["WorkflowEngine.tick()"] --> Recover["reconcile_interrupted_runs() 启动对账恢复"]
    Recover --> ResumeApproved["检查已获人工批准的 awaiting_pr_approval 任务并合入"]
    ResumeApproved --> Claim["按 depends_on 已合入 + 并发槽位认领 ready Spec"]
    Claim --> Prepare["GitWorktreeSandbox.prepare_worktree()"]
    Prepare --> Inject["LessonInjector.select_for_coding() (仅匹配 active 经验)"]
    Inject --> Code["AgentRunner.run_coding(request, active_lessons)"]
    Code --> Guard["check_path_boundaries() + Spec 防篡改校验"]
    Guard -->|"越界"| Pause2["暂停: path_boundary_violation"]
    Guard -->|"通过"| SyncPR["commit_all(禁用 hooks) + host.ensure_pull_request()"]
    SyncPR --> Review["ReviewOrchestrator 三层收敛审查 (零经验注入 + 只读断言 + 可选 PoC 沙箱门控)"]
    Review -->|"确认 Blocker/Major (附 PoC 失败摘录) 且未超限"| AutoFix["run_coding(is_autofix=True, active_lessons)"]
    AutoFix --> Guard
    Review -->|"超出 max_autofix_rounds"| Pause3["暂停: circuit_breaker_tripped"]
    Review -->|"0 Blocker & 0 Major"| Verify["run_verify(清洗环境变量) + 检查托管 CI"]
    Verify -->|"失败且未超限"| AutoFix
    Verify -->|"失败且超限"| Pause3
    Verify -->|"全部通过"| BranchGate{"目标分支受保护且未获 PR 审批?"}
    BranchGate -->|"是"| Pause4["暂停: awaiting_pr_approval"]
    BranchGate -->|"否"| Merge["host.merge_pull_request() + archive_spec()"]
```

---

## 三、两个值得重点关注的工程实现细节

1. **为什么 `LocalGitAdapter.merge_pull_request` 使用 `git merge-tree --write-tree` + `commit-tree` + `read-tree -u -m`？**
   在本地单仓开发时，工程师的主工作区通常正检出在 `main` 分支，且工作区里可能存有尚未提交的 `specs/` 草稿文件。传统 `git checkout` + `git merge --squash` 很容易受未提交文件干扰甚至误把草稿卷入合并提交。采用 Git 底层双树管道命令可在完全不污染未触碰工作区文件的前提下完成冲突检测、Squash 提交构建与安全快进更新。
2. **为什么跨进程 CLI 操作也能实时触发浏览器 SSE 刷新？**
   当工程师在另一个终端窗口执行 `forgecruise spec approve` 或 `forgecruise pr approve` 时，该进程直接写入 SQLite WAL 的 `events` 自增账本。`forgecruise serve` 进程中的 `/api/events` 生成器一方面监听进程内 `asyncio.Queue` 实时推送，另一方面在空闲心跳周期按游标增量轮询 `events` 表，从而零消息中间件实现跨进程毫秒级至秒级浏览器同步。

想深入了解遥测诊断与经验闭环机制，请继续阅读 [Harness 自演进详解](harness-evolution.md)。
