# 架构与源码地图：模块职责、状态跃迁与扩展点索引

ForgeCruise 采用与 FastAPI、Pydantic 一致的**顶层扁平化包结构**：Python 核心代码直接位于仓库根目录 [`forgecruise/`](../../forgecruise/)，前端只读工程控制台位于 [`web/`](../../web/)，无多余的嵌套包装层。

---

## 一、全仓目录与模块职责速查

> 如需按具体变更域直接定位入口符号（`path::Symbol`）与首选回归测试，请按需查阅英文架构文档中的 CI 校验路由表：[Task-to-Symbol Routing](../architecture.md#task-to-symbol-routing)。

### 1. Python 控制面内核（`forgecruise/`）

| 模块路径 | 核心类 / 函数 | 职责边界与关键不变量 |
| --- | --- | --- |
| [`forgecruise/detect.py`](../../forgecruise/detect.py) | `probe_runner_capabilities`, `detect_solo_environment`, `check_python_import_shadowing`, `build_probe_env` | L0 Solo 严格只读探测层：带缓存有界 CLI 能力探测（将 Codex 编码参数——`0.178+` 使用 `--approve-for-me`、旧版 `0.105–0.177` 使用 `--full-auto`——与只读审查 `--sandbox read-only` 及探测到的可选参数分离，并适配 `agy 1.6.x` 显式授权）、禁用 Hook 的 Git 前置校验、静态验证命令发现、宿主机工具链环境变量剥离及 Python `.venv` 可编辑安装遮蔽检测。 |
| [`forgecruise/solo_store.py`](../../forgecruise/solo_store.py) | `SoloStore`, `SoloTaskRecord`, `SoloTrustRecord`, `resolve_solo_state_dir` | L0 仓外版本化状态存储（`schema_version: 1`，`0o700`/`0o600` 原子写入）、基于 `sha256(git_common_dir)[:16]` 的跨 worktree 锁域协调（同步按规范顺序持有 `repo.lock` 与既有 L1 `orchestrator.lock`）、单任务活性 `flock` 与基于 Git 祖先事实的崩溃对账器（`reconcile_tasks`）。 |
| [`forgecruise/solo.py`](../../forgecruise/solo.py) | `SoloTaskRunner`, `SoloLander`, `SoloRunOptions`, `evaluate_test_tamper_guard` | L0 冻结提交六步质量闭环（Coding → Commit → PathGuard → 操作感知测试/验证控制防篡改守卫 → 0-Lessons 独立审查 → 独立缓存冻结验证）与 fail-closed 零漂移 `ff-only` 落地器（两阶段 `MERGING → MERGED` 恢复、只读 `diff` 与安全 `drop`）。 |
| [`forgecruise/cli/solo.py`](../../forgecruise/cli/solo.py) | `register_solo_commands`, `cmd_do`, `cmd_tasks`, `cmd_diff`, `cmd_merge`, `cmd_drop` | L0 极简零配置 CLI 入口：渐进式 `--help` 分组、显式 `--file` 与位置 `GOAL` 互斥、TTY/非 TTY 显式 Trust Gate、独立 `stderr` 后台定时心跳（永不污染 `--json` 单对象 `stdout`）及 `SIGINT`/`SIGTERM` 信号清理。 |
| [`forgecruise/_safe_files.py`](../../forgecruise/_safe_files.py) | `read_checked`, `replace_checked` | 基于目录 fd 与 `O_NOFOLLOW` 的检出区安全常规文件读写与原子替换原语（支撑 Spec 防篡改与 `fc/state` 落盘，封堵符号链接与目录穿越）。 |
| [`forgecruise/_supervise.py`](../../forgecruise/_supervise.py) | `main` | Linux 专用 `PR_SET_CHILD_SUBREAPER` 子进程监管入口，配合 `run_subprocess_bounded` 在超时或 `SIGINT` 取消时无遗漏清剿脱离会话且持有 stdout 管道的后台孙进程。 |
| [`forgecruise/config/`](../../forgecruise/config/)（[`__init__.py`](../../forgecruise/config/__init__.py)、[`enums.py`](../../forgecruise/config/enums.py)、[`policies.py`](../../forgecruise/config/policies.py)、[`verify.py`](../../forgecruise/config/verify.py)、[`loader.py`](../../forgecruise/config/loader.py)） | `ConfigError`, `SandboxKind`, `BoundaryPolicyConfig`, `ResearchPolicyConfig`, `VerifyExecutorConfig`, `ProjectConfig`, `WorkspaceConfig`, `WorkspaceContext`, `resolve_workspace`, `resolve_research_docs_paths` | 严格无环分层的配置包（`enums` → `{policies, verify}` → `loader` → `__init__` 兼容门面）：`enums.py` 定义配置枚举、环境变量常量与底层路径/YAML 校验原语；`policies.py` 定义边界/审批/控制/审查/通知与研究策略模型；`verify.py` 独立承载 `VerifyExecutorConfig` 与容器挂载 Schema（零反向依赖 `loader`）；`loader.py` 负责顶层 `ProjectConfig`/`WorkspaceConfig`/`LocalOverridesConfig`、多层合并与 `local.yaml` 隔离校验、环境变量覆盖、工作区发现及研究文档外置路径解析。 |
| [`forgecruise/factory.py`](../../forgecruise/factory.py) | `EngineFactory`, `build_engine` | 统一组装 `WorkflowEngine`、`AgentRunner`、`GitHostAdapter`、`WorkspaceSandbox`（透传 `boundary_policy`）与 `WorktreeObserver`，消除 CLI、守护进程与测试之间的重复装配逻辑。 |
| [`forgecruise/projections.py`](../../forgecruise/projections.py) | `build_spec_views`, `_build_boundary_pause_summary`, `query_spec_research_detail`, `redact_research_text`, `query_project_harness_snapshot` | 纯只读投影与脱敏层：计算规范化的 `SpecView`（含 `needs_you`、`is_live`、`project_default_branch`、有界 fail-closed 的 `boundary_pause` 与 `research_summary` 摘要）、按 `(project_id, spec_id, run_id, attempt_id)` 作用域投影 `ResearchDetailResponse`、统一 HTTP/SSE/CLI 密钥与宿主机路径脱敏，以及隔离研究运行的 Harness 交付遥测与 `ResearchPortfolioSummary` 汇总（对 `mode=ro` pre-v9 数据库优雅降级）。 |
| [`forgecruise/repos.py`](../../forgecruise/repos.py) | `RepoManager`, `RepoSyncResult` | 管理多项目模式下的隔离托管克隆（`.forgecruise/state/repos/<id>`）、远端同步与语言无关的 `setup_cmd` 初始化。 |
| [`forgecruise/workspace_daemon.py`](../../forgecruise/workspace_daemon.py) | `WorkspaceDaemon`, `WorkspaceTickResult`, `build_project_engine` | 多项目工作区守护进程：按周期单次同步控制面分支与 `fc/state`，依托统一 `ConcurrentScheduler` 与 `ProcessFileLock` 驱动全工作区隔离项目，并暴露无副作用的 `inspect_pending_work(...)`。 |
| [`forgecruise/handoff.py`](../../forgecruise/handoff.py) | `GitStateChannel`, `ControlPlaneSyncer` | 基于孤儿分支 `fc/state` 的跨平台交接通道与控制面同步器：全路径加 OS 级 `fcntl.flock`（`.forgecruise/state/handoff.lock`）+ 乐观 Git CAS 认领，并在独立临时 detached worktree 中执行远端 Spec 归档推送（零 `--autostash`），同步向控制台暴露本机 Dispatch 状态与失败摘录。 |
| [`forgecruise/models.py`](../../forgecruise/models.py) | `SpecContract`, `BoundaryPauseSummary`, `PathBoundaryCheck`, `BoundaryApprovalGrant`, `BoundaryNonWaivableReason`, `DiffBudgetStats`, `HandoffEnvelope`, `ProjectSummary`, `RunRecord`, `TimelineStep`, `ReviewFinding`, `Lesson` | 全系统唯一的 Pydantic 领域模型与状态枚举定义源（含解耦边界检查与内容寻址豁免模型、`ReviewFinding.delta` / `previous_severity`、Promotion Spec、统一 `(model, effort)` 覆盖及只读 ADE 元数据字段），前后端通过 OpenAPI 自动共享。 |
| [`forgecruise/ports.py`](../../forgecruise/ports.py) | `SpecStore`, `WorkspaceSandbox`, `WorktreeObserver`, `AgentRunner`, `GitHostAdapter` | 五大结构化扩展协议（`Protocol`）；从接口签名层面固化 `run_review` 零经验参数约束，并将非阻塞 ADE 状态投影解耦至 `WorktreeObserver`。 |
| [`forgecruise/specs.py`](../../forgecruise/specs.py) | `FilesystemSpecStore` | 带锁保护的 Markdown + YAML 契约存储，支持 `retarget_specs` 与 `create_promotion_spec`、三色 DFS 依赖环检测，管理 `active/` 到 `archive/` 的归档迁移。 |
| [`forgecruise/workspace/`](../../forgecruise/workspace/)（[`__init__.py`](../../forgecruise/workspace/__init__.py)、[`processes.py`](../../forgecruise/workspace/processes.py)、[`boundaries.py`](../../forgecruise/workspace/boundaries.py)、[`submodules.py`](../../forgecruise/workspace/submodules.py)、[`conflict_merge.py`](../../forgecruise/workspace/conflict_merge.py)、[`verify.py`](../../forgecruise/workspace/verify.py)、[`sandbox.py`](../../forgecruise/workspace/sandbox.py)） | `GitWorktreeSandbox`, `run_subprocess_bounded`, `build_sanitized_env`, `evaluate_path_boundaries`, `analyze_review_boundary_anchor_conflicts`, `begin_conflict_merge`, `_CheckoutGitSnapshot` | 严格无环分层、以普通模块函数组合的隔离工作区沙箱包（`processes` → `boundaries` → `{submodules, conflict_merge, verify}` → `sandbox` → `__init__` 零破坏门面）：`processes.py` 承载进程组有界执行、`-c core.hooksPath=/dev/null` 加固 Git 调用、环境变量剥离与两级仓库锁；`boundaries.py` 负责路径规范化、解耦四层语义边界、内容寻址字面 blob 级 `BoundaryApprovalGrant`、符号链接封闭与 `FIX-041` 锚点冲突诊断；`submodules.py` 负责只读 gitlink 固定子模块发现、本地镜像校验与安全 tar 导出；`conflict_merge.py` 承载 `merge-tree` 探测与受控两父冲突合并全生命周期；`verify.py` 承载检出区 `.git` 快照（含 `FIX-049` 合法 `info/refs` 校验）、变更清单生成（`FORGECRUISE_CHANGED_FILES_FILE`）、槽位分配与试合并验证；`sandbox.py` 聚焦 `GitWorktreeSandbox` 工作树生命周期、本地 FF 落地与直接委托。 |
| [`forgecruise/review.py`](../../forgecruise/review.py) | `ReviewOrchestrator`, `enforce_frozen_delta_scope`, `apply_skeptic_verdicts` | 零经验只读统一发现审查编排器：支持冻结增量 Auto-Fix 复审范围、可选独立 `SKEPTIC_VERIFY` 误报证伪，并与 [`forgecruise/council.py`](../../forgecruise/council.py) 协作在受保护分支与 Promotion PR 上运行多席盲审 Council，全程强制只读工作区快照断言。 |
| [`forgecruise/store.py`](../../forgecruise/store.py) | `RuntimeStore` | 事务加固的 SQLite（WAL 模式）运行时存储（支持只读 `mode=ro` 连接），维护 `specs_index`、`runs`、`timeline_steps`、`review_findings`、`events`、`control_intents`、`local_prs` 与 `local_commit_statuses` 表。 |
| [`forgecruise/engine/`](../../forgecruise/engine/) | `workflow.py` (`WorkflowEngine`), `planner.py`, `convergence.py`, `merge_queue.py`, `promotion.py`, `reconciler.py`, [`_pr_guard.py`](../../forgecruise/engine/_pr_guard.py) | 拆解为高内聚核心模块的编排内核：工作流协调、拓扑与路径重叠调度规划（`advisory` 模式下尽力而为的粗粒度并发控制，覆盖 `allowed_paths` 与 `authorized_protected_paths`）、有界收敛与后端 `ReviewFinding.delta` 计算、按目标分支串行化且通过 `MergeQueue.land()` 试合并复验兜底的统一 Merge Queue、Promotion Spec 独立边界重校验流转、启动期中断任务对账恢复，以及共享 PR 分支身份与已确认合入校验守卫（`_pr_guard.py`）。 |
| [`forgecruise/scheduler.py`](../../forgecruise/scheduler.py) | `ConcurrentScheduler`, `ProcessFileLock`, `OrchestratorLockError`, `SchedulerSummary` | 统一单项目与多项目的事件驱动线程池调度器：基于 `wakeup_event` 即时补位、`fcntl.flock(LOCK_EX \| LOCK_NB)` 跨进程单写者锁（不删 inode 且 fork 安全）、按 FIFO 排空 SQLite `control_intents` 队列、信号量限流及两阶段优雅停机。 |
| [`forgecruise/runners/`](../../forgecruise/runners/) | `_protocol.py`, `MockRunner`, `CodexRunner`, `AntigravityRunner` | 共享 stdin 提示协议与统一 `(model, effort)` 映射（`_protocol.py`），支撑零算力剧本执行器（`mock.py`）、`codex exec --json`（`codex.py`）与 Antigravity CLI（`antigravity.py`）。 |
| [`forgecruise/ade/orca.py`](../../forgecruise/ade/orca.py) | `resolve_orca_cli_bin`, `OrcaCLIClient`, `OrcaWorktreeSandbox`, `OrcaWorktreeObserver`, `OrcaAgentRunner` | 轻量级 **Coding 专用** Orca ADE 集成后端：Linux 安全二进制解析（规避 `/usr/bin/orca`）、零焦点抢占后台 worktree、非阻塞 `WorktreeObserver` 状态与 PR/MR 链接投影，以及仅负责 Coding/Auto-Fix 的连续会话 `OrcaAgentRunner`（独立审查始终走无头 `review_runner`）。 |
| [`forgecruise/hosts/`](../../forgecruise/hosts/) | `_common.py`, `LocalGitAdapter`, `GitHubCLIAdapter`, `GitLabAdapter`, `BitbucketAdapter` | 共享 HTTP 重试/鉴权/PR 元数据工具（`_common.py`），支撑离线双树合并器（`local.py`）、GitHub `gh pr` + GitHub App（`github.py`）、GitLab REST（`gitlab.py`）与 Bitbucket Cloud/Server（`bitbucket.py` / `bitbucket_cloud.py` / `bitbucket_server.py`）。 |
| [`forgecruise/harness/`](../../forgecruise/harness/) | `filter_delivery_runs`, `compute_telemetry`, `build_harness_snapshot`, `FilesystemLessonStore`, `LessonInjector` | 耗时与质量遥测聚合（通过持久化 `(project_id, run_id)` 成员关系将各阶段研究运行排除在普通交付 KPI 与失败聚类之外，并独立输出 `ResearchPortfolioSummary`）、诚实口径失败聚类、只读改进建议生成，以及仅向编码阶段注入激活经验的筛选器。 |
| [`forgecruise/api/app.py`](../../forgecruise/api/app.py) | `create_app`, `create_workspace_app` | 真正只读的 `/api/*` REST 接口（SQLite `mode=ro` 连接池、`GET /api/projects`、`GET /api/specs/{spec_id}/research`、`OverviewResponse` 聚合策略与 `?project=`/`?owner=` 筛选）与单轮询器异步 `/api/events` SSE 广播器（支持 `run.boundary_approved`、控制面事件与 `research.trial_recorded`/`research.audited`/`research.decided`、`since_id`/`epoch`/`Last-Event-ID` 游标与 `event: reset` 重置恢复）及 `web/dist` 静态托管。 |
| [`forgecruise/cli/main.py`](../../forgecruise/cli/main.py) | `app`, `main`, `cmd_init`, `cmd_doctor`, `cmd_serve`, `cmd_workspace_init`, `cmd_project_*`, `cmd_bot_*`, `cmd_db_backup` | 轻量级 `Typer` + `Rich` 根装配入口：按确定性帮助分组与注册顺序挂载 L0 Solo 与各领域子命令模块，并托管顶层工具命令（`init`、`doctor`、`serve`、`workspace`、`project`、`bot`、`db`）。 |
| [`forgecruise/cli/_common.py`](../../forgecruise/cli/_common.py) | `_load_workspace`, `_resource_lock`, `_emit_json`, `_fail`, `_resolve_owner_option`, `_build_optional_skeptic_runner` | 共享 CLI 参数别名、JSON/Rich 输出与错误格式化、工作区/owner 解析、单写者 `flock` 与控制意图等待辅助（不反向导入根 `app`）。 |
| [`forgecruise/cli/spec.py`](../../forgecruise/cli/spec.py) | `register_spec_commands`, `cmd_spec_*`, `cmd_check_paths`, `cmd_verify`, `cmd_review`, `cmd_pr_approve`, `cmd_pr_handoff` | `spec` 生命周期治理子命令（`list`/`show`/`new`/`retarget`/`promote`/`check`/`ready`/`approve`/`convert`/`backports`/`claim`）与原子治理原语（`check paths`/`verify`/`review`/`pr approve`/`pr handoff`）。 |
| [`forgecruise/cli/run.py`](../../forgecruise/cli/run.py) | `register_run_commands`, `_dispatch_control_intent_command`, `_daemon_signal_scope`, `cmd_run_*` | `run` 编排执行与守护进程命令组（`precheck`/`once`/`daemon`/`daemon-status`/`drain`/`status`/`retry`/`approve-boundary`/`hold`/`unhold`/`set-verify-profile`/`abort`）及共享控制意图与信号处理原语。 |
| [`forgecruise/cli/harness.py`](../../forgecruise/cli/harness.py) | `register_harness_commands`, `cmd_harness_*`, `cmd_lesson_*`, `_run_git_stdout_bounded`, `_extract_local_commit_change_context` | `harness`（`report`/`diagnose`/`eval`）与 `lesson`（`list`/`stats`/`audit`/`distill`/`activate`/`archive`/`deprecate`/`validate`/`promote`/`supersede`）命令组。 |
| [`forgecruise/cli/research.py`](../../forgecruise/cli/research.py) | `register_research_commands`, `cmd_research_policy_sha`, `cmd_research_show`, `cmd_research_preview`, `cmd_research_cancel`, `cmd_research_decide` | 可选探索性研究 SPIKE 治理命令组（`policy-sha`/`show`/`preview`/`cancel`/`decide`），复用 `_common._resource_lock` 支持守护进程排队与直连控制、幂等重放与行为鉴权。 |

### 2. 三视图只读 Web 工程控制台（`web/`）

| 模块路径 | 职责说明 |
| --- | --- |
| [`web/scripts/export_openapi.py`](../../web/scripts/export_openapi.py) | 从 `forgecruise.api.app` 导出确定性 OpenAPI JSON，供 `openapi-typescript` 生成 [`schema.d.ts`](../../web/src/api/schema.d.ts)。 |
| [`web/src/api/client.ts`](../../web/src/api/client.ts) | 纯 `GET` 类型化请求封装（含 `fetchSpecResearch`）及对齐后端游标/重置契约的 `useLiveEvents` Hook：以初始 `overview.latest_event_id` 与 `event_epoch` 启动一次 `/api/events` 连接（后续 `overview` 刷新绝不重连），注册全部后端 SSE 事件（含 `FEAT-081` 控制事件及 `research.trial_recorded`/`research.audited`/`research.decided`）并在收到 `reset` 时触发全量快照重载与新水位续传。 |
| [`web/src/App.tsx`](../../web/src/App.tsx) | 顶部命令栏集成 `Specs`/`Runs`/`Harness` 三视图、Project/Owner 切换、URL 双向同步、过滤代际 + 按资源独立请求序号、合并高频 `research.trial_recorded` SSE 风暴而不触发重连、向 `HarnessView` 透传 `overview` 边界策略模式，以及切项目时清理待执行定时器与重置 `discoveredOwners`。 |
| [`web/src/components/ResearchSignals.tsx`](../../web/src/components/ResearchSignals.tsx) | 100% 只读研究生命周期与门控展示组件：`ResearchSummaryCard`、`ResearchSignalsPanel`（自然语言 $H_0/H_1$、内联 SVG 试验轨迹曲线、预算消耗条、声称分数 vs 独立回放对比、确定性一票否决与 0-Lessons Auditor/Skeptic 结论、不可变决策历史、禁用原始 HTML 与远程图片的脱敏 Markdown 摘录，以及可复制的 `preview`/`decide` CLI 命令）与 `ResearchPortfolioPanel`。 |
| [`web/src/components/BoundarySignals.tsx`](../../web/src/components/BoundarySignals.tsx) | 共享边界与完整性只读展示组件：`BoundaryPausePanel`（越界路径与 `+N more`、本地可豁免 vs 远端宿主归属、不可豁免原因徽章）、`BoundaryIntegrityTelemetry`（区分 Detected 与 Audited by 0-Lesson Review、Current Active Grant 与 Historical Approval 及 Diff 预算警告）、`BoundaryPolicyBadges` 与 `FindingCategoryBadge`（突出样式化 `test_integrity` / `scope_drift`）。 |
| [`web/src/views/SpecsView.tsx`](../../web/src/views/SpecsView.tsx) | Live-Ops 分区 Specs 工作台：直接消费后端权威 `spec.needs_you`、`spec.is_live` 与 `spec.boundary_pause` 字段、共享 Stage/ADE 徽章组件（[`StageBadges.tsx`](../../web/src/components/StageBadges.tsx)）、高对比度 `Needs You` 横幅与三分区筛选。 |
| [`web/src/components/SpecTable.tsx`](../../web/src/components/SpecTable.tsx) | 高密度 Specs 表格视图：复用共享 [`CopyCommand.tsx`](../../web/src/components/CopyCommand.tsx) / [`clipboard.ts`](../../web/src/utils/clipboard.ts)（剥离控制字符、支持非 localhost HTTP 回退与诚实失败提示）及共享 Stage/ADE 徽章。 |
| [`web/src/components/StacksDagView.tsx`](../../web/src/components/StacksDagView.tsx) | 多项目感知的集成分支栈与 DAG 视图：按每条 Spec 的 `project_default_branch` 与真实 Promotion 成员 ID 分组（不与 `"multi"` 比较），并通过 Kahn 拓扑排序显式检出并标注自环（`Self-Loop Cycle`）、多节点环（`Dependency Cycle`）与受环阻塞节点（`Blocked by Cycle`），彻底消除空 Stage 1 幽灵列。 |
| [`web/src/utils/timeline.ts`](../../web/src/utils/timeline.ts) | 精简纯函数时间线与瀑布流展示工具：按 `round_num` 归组步骤与后端标注的 `ReviewFinding`、区分主步骤与微步骤（`path_check`/`pr_sync`），并确保并行/零耗时瀑布流分段严格有限且总宽不超过 100%（彻底删除手写启发式发现匹配器）。 |
| [`web/src/utils/markdown.tsx`](../../web/src/utils/markdown.tsx) | 基于 `react-markdown` + `remark-gfm` 的 memo 化安全 Markdown 渲染器：禁用原始 HTML、对链接与图片分别执行严格 `http:`/`https:` 协议白名单并阻止远程图片自动拉取，完整支持 GFM 表格、嵌套列表、清单、`C#` 标题与 `snake_case` 标识符。 |
| [`web/src/views/RunsView.tsx`](../../web/src/views/RunsView.tsx) | 实时执行监控与轮次调试器：按 `(project_id, activeRunId, detailRevision)` 精准拉取详情、渲染 `Boundary & Integrity Telemetry`（区分已检出与零经验已审计信号、当前生效授权与历史审批、并在恢复后清除陈旧 Gate #2 提示）、突出展示 `test_integrity` / `scope_drift` 发现徽章与后端 `ReviewFinding.delta`。 |
| [`web/src/views/HarnessView.tsx`](../../web/src/views/HarnessView.tsx) | 高信噪比 Harness 诊断视图：展示 `OverviewResponse` 聚合策略徽章（`allowed_paths_mode`: `hard`/`advisory`/`mixed`、`test_integrity_mode`: `audit`/`hard`/`off`/`mixed`）、带安全 Shell 引用 CLI 命令的 `test_integrity` / `scope_drift` 诊断簇、跨项目经验激活命令与带项目作用域的跳转。 |
| [`web/src/components/SpecDrawer.tsx`](../../web/src/components/SpecDrawer.tsx) | 侧滑契约抽屉：严格按 `(project_id, spec.id)` 隔离跨项目同名 Spec，展示有界 `boundary_pause` 详情（越界路径与 `+N more`、宿主归属、不可豁免原因与精确 `approve-boundary`/`run retry` 建议命令），叠加实时元数据而不覆盖 `body_markdown`。 |

---

## 二、执行状态机与关键防线数据流

```mermaid
flowchart TD
    Start["ConcurrentScheduler / WorkflowEngine.tick()"] --> Recover["reconciler.py 启动对账恢复"]
    Recover --> Intents["排空 SQLite control_intents 事务队列"]
    Intents --> Claim["planner.py 按 depends_on 与路径重叠策略认领 ready Spec"]
    Claim --> Prepare["GitWorktreeSandbox.prepare_worktree() (可选 OrcaWorktreeObserver 投影)"]
    Prepare --> Inject["LessonInjector.select_for_coding() (仅匹配 active 经验)"]
    Inject --> Code["AgentRunner.run_coding(request, active_lessons)"]
    Code --> Guard["check_path_boundaries() (符号链接封堵) + Spec 防篡改校验"]
    Guard -->|"越界"| Pause2["暂停: path_boundary_violation"]
    Guard -->|"通过"| SyncPR["commit_all(禁用 hooks) + host.ensure_pull_request()"]
    SyncPR --> Review["ReviewOrchestrator 统一发现审查 (零经验注入 + 只读断言 + Skeptic/Council)"]
    Review -->|"确认 Blocker/Major 且未超限"| AutoFix["run_coding(is_autofix=True, active_lessons)"]
    AutoFix --> Guard
    Review -->|"超出 max_autofix_rounds"| Pause3["暂停: circuit_breaker_tripped"]
    Review -->|"0 Blocker & 0 Major"| Verify["run_verify(清洗环境变量) + 检查托管 CI"]
    Verify -->|"失败且未超限"| AutoFix
    Verify -->|"失败且超限"| Pause3
    Verify -->|"全部通过"| BranchGate{"目标分支受保护且未获 PR 审批?"}
    BranchGate -->|"是"| Pause4["暂停: awaiting_pr_approval"]
    BranchGate -->|"否"| Merge["merge_queue.py 试合并复验 + host.merge_pull_request() + 临时 worktree 归档"]
```

---

## 三、两个值得重点关注的工程实现细节

1. **为什么 `LocalGitAdapter.merge_pull_request` 使用 `git merge-tree --write-tree` + `commit-tree` + `read-tree -u -m`，而远端控制面归档采用临时 detached worktree？**
   在本地单仓开发时，工程师的主工作区通常正检出在 `main` 分支且可能包含未提交草稿。双树底层管道命令可在不污染工作区的前提下完成冲突检测与 Squash 合并；同样，多项目控制面归档在临时 detached worktree 中基于 `origin/<branch>` 提交并推送（零 `--autostash`），彻底避免破坏工程师本地未提交修改。
2. **为什么跨进程 CLI 操作也能通过单轮询器异步 SSE 零风暴同步到浏览器？**
   CLI 写操作写入 SQLite WAL 的 `events` 自增账本（或在守护进程持锁时写入 `control_intents` 由 `ConcurrentScheduler` 执行）。`forgecruise serve` 进程以严格 `mode=ro` 打开 SQLite，由单个后台轮询器聚合 WAL 事件与只读 `fc/state` 快照并按 `(event_epoch, latest_event_id)` 游标向所有客户端扇出；前端首次从 `overview` 水位订阅且不因后续刷新重连，仅在收到显式 `reset` 时执行全量快照重置并续传。

想深入了解遥测诊断与经验闭环机制，请继续阅读 [Harness 自演进详解](harness-evolution.md)。
