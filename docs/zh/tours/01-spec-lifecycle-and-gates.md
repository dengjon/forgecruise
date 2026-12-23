---
id: tour-01-lifecycle
order: 1
title: Spec 契约到合入归档的完整自主闭环与四道人工门控
subtitle: 从 YAML 契约解析、隔离工作树、进展感知编码与路径边界守卫，到独立审查、无污染合入与归档
category: lifecycle
estimated_minutes: 12
entry_trigger: forgecruise run once --spec FIX-001
related_trace_id: trace-zero-touch-lifecycle
graph:
  nodes:
    - id: node-spec-store
      label: FilesystemSpecStore
      module: forgecruise/specs.py
      group: domain-surface
      badge: DAG 契约
    - id: node-engine
      label: WorkflowEngine
      module: forgecruise/engine.py
      group: domain-control-plane
      badge: 编排内核
    - id: node-store
      label: RuntimeStore (WAL)
      module: forgecruise/store.py
      group: domain-control-plane
      badge: 单写者真相源
    - id: node-sandbox
      label: GitWorktreeSandbox
      module: forgecruise/workspace.py
      group: domain-sandbox-adapters
      badge: Hook 禁用
    - id: node-lessons
      label: LessonInjector
      module: forgecruise/harness/lessons.py
      group: domain-review-isolation
      badge: 单向注入
    - id: node-runner
      label: AgentRunner
      module: forgecruise/ports.py
      group: domain-sandbox-adapters
      badge: Coding / Review
    - id: node-review
      label: ReviewOrchestrator
      module: forgecruise/review.py
      group: domain-review-isolation
      badge: 零经验隔离
    - id: node-host
      label: GitHostAdapter / LocalGitAdapter
      module: forgecruise/hosts/local.py
      group: domain-sandbox-adapters
      badge: 无污染合入
  edges:
    - id: edge-spec-engine
      from: node-spec-store
      to: node-engine
      label: 解析与无环校验
      kind: flow
    - id: edge-engine-store
      from: node-engine
      to: node-store
      label: 原子认领与状态落库
      kind: flow
    - id: edge-engine-sandbox
      from: node-engine
      to: node-sandbox
      label: 创建隔离工作树
      kind: flow
    - id: edge-lessons-runner
      from: node-lessons
      to: node-runner
      label: 仅注入 active 经验
      kind: isolation
    - id: edge-engine-runner
      from: node-engine
      to: node-runner
      label: 进展感知编码
      kind: flow
    - id: edge-sandbox-guard
      from: node-sandbox
      to: node-engine
      label: 路径边界与防篡改校验
      kind: guard
    - id: edge-engine-host-pr
      from: node-engine
      to: node-host
      label: 提交并同步 PR
      kind: flow
    - id: edge-engine-review
      from: node-engine
      to: node-review
      label: 独立审查与校验
      kind: guard
    - id: edge-review-host-merge
      from: node-review
      to: node-host
      label: 门控放行与合入归档
      kind: merge
steps:
  - id: step-01-spec-parse-dag
    title: Spec 契约解析与三色 DFS 无环依赖校验
    summary: "控制面读取 `specs/active/<ID>-<slug>/spec.md` 的 YAML Frontmatter 与正文，生成稳定 `compute_spec_sha` 指纹，并用三色 DFS 拒绝任何循环 `depends_on`。"
    why: 契约作为唯一静态真相源，必须在调度前保证依赖图严格为 DAG 且字段合法，杜绝运行期死锁与未定义路径。
    active_nodes:
      - node-spec-store
      - node-engine
    active_edges:
      - edge-spec-engine
    boundary_tags:
      - single-mutation-surface
      - dag-validation
    code_refs:
      - file: forgecruise/specs.py
        symbol: parse_spec_markdown
        label: 解析 YAML Frontmatter 与正文并计算 SHA
        context_lines: 2
      - file: forgecruise/specs.py
        symbol: FilesystemSpecStore.validate_dependency_graph
        label: 三色 DFS 检测 depends_on 依赖环
        context_lines: 2
      - file: forgecruise/models.py
        symbol: compute_spec_sha
        label: 规范化契约防篡改指纹
        context_lines: 2
    test_refs:
      - file: tests/unit/test_specs_and_config.py
        symbol: test_filesystem_spec_store_lifecycle_and_cycle_detection
        label: 验证契约生命周期与环检测
    deep_dives: []

  - id: step-02-runnable-claim-and-gates
    title: 前置审批分流、可运行认领与中断恢复对账
    summary: "编排引擎先执行启动期中断对账，再将需要前置审批的 `spec_review: true` 契约拦停于 `spec_review_required`，最后按依赖满足度原子认领就绪 Spec。"
    why: "高影响 `feat` 变更在消耗编码 Token 前先获得人工确认；异常退出的瞬态 Run 必须自动对账，避免僵尸任务永久锁死槽位。"
    active_nodes:
      - node-engine
      - node-store
    active_edges:
      - edge-engine-store
    boundary_tags:
      - gate-spec-review
      - crash-recovery
    code_refs:
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._transition_spec_review_gates
        label: 拦截未审批的 spec_review 契约
        context_lines: 2
      - file: forgecruise/engine.py
        symbol: WorkflowEngine.select_dispatchable_specs
        label: 按依赖与冲突规则筛选可执行候选集
        context_lines: 2
      - file: forgecruise/store.py
        symbol: RuntimeStore.claim_and_create_run
        label: SQLite BEGIN IMMEDIATE 原子认领
        context_lines: 2
    test_refs:
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_scenario_2_spec_review_pause_and_approval
        label: 端到端验证前置审批门控与放行
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_scenario_8_startup_recovery_of_interrupted_runs
        label: 端到端验证中断 Run 启动期恢复
    deep_dives:
      - id: dive-coding-continuation-recovery
        title: 进展感知编码续跑与启动期中断对账细节
        explanation: |
          长任务编码默认超时 1800s，若发生 `RunnerTimeoutError` 且工作区 `git diff` 确实产生新进展，控制面在 `max_coding_continuations`（默认 2 次）内自动携带已改动文件上下文续跑并累计 `coding_ms`；若零进展则立即熔断。进程崩溃重启时，`reconcile_interrupted_runs` 会扫描瞬态 Run，必要时清理尚未建 PR 的孤儿工作树并将状态安全收敛为 `needs_human`。
        extra_nodes:
          - id: node-reconcile-detail
            label: reconcile_interrupted_runs
            module: forgecruise/engine.py
            group: domain-control-plane
            badge: 启动对账
          - id: node-continuation-detail
            label: _run_coding_with_continuation
            module: forgecruise/engine.py
            group: domain-control-plane
            badge: 进展续跑
        extra_edges:
          - id: edge-engine-reconcile
            from: node-engine
            to: node-reconcile-detail
            label: 启动期扫描瞬态 Run
            kind: guard
          - id: edge-engine-continuation
            from: node-engine
            to: node-continuation-detail
            label: 超时且有新 Diff 续跑
            kind: retry
        code_refs:
          - file: forgecruise/engine.py
            symbol: WorkflowEngine.reconcile_interrupted_runs
            label: 启动期中断任务对账与孤儿工作树回收
          - file: forgecruise/engine.py
            symbol: WorkflowEngine._run_coding_with_continuation
            label: 进展感知超时续跑循环
          - file: forgecruise/engine.py
            symbol: WorkflowEngine._build_continuation_context
            label: 构建已改动文件续跑上下文
        test_refs:
          - file: tests/integration/test_workflow_lifecycle.py
            symbol: test_coding_timeout_with_progress_continues_accumulates_ms_and_merges
            label: 有进展超时续跑并成功合入
          - file: tests/integration/test_workflow_lifecycle.py
            symbol: test_coding_timeout_zero_progress_stalls_immediately_to_gate3
            label: 零进展超时立即熔断
          - file: tests/integration/test_concurrent_execution.py
            symbol: test_reconcile_interrupted_runs_cleans_orphaned_pre_pr_worktree_without_path
            label: 无记录路径时对账清理孤儿工作树

  - id: step-03-isolated-worktree
    title: 创建 1:1 隔离 Git Worktree 并强制沙箱卫生
    summary: "`GitWorktreeSandbox.prepare_worktree` 在 `.forgecruise/state/worktrees/<SPEC-ID>` 下检出独立分支工作树，并在全部 Git 子进程注入 `-c core.hooksPath=/dev/null` 与白名单脱敏环境。"
    why: 每个 Spec 拥有严格 1:1 隔离的物理工作目录，绝不干扰工程师当前签出分支，也防止恶意仓库 Hook 或敏感宿主机 Token 泄露给 Agent。
    active_nodes:
      - node-engine
      - node-sandbox
    active_edges:
      - edge-engine-sandbox
    boundary_tags:
      - hook-disabled
      - sanitized-env
    code_refs:
      - file: forgecruise/workspace.py
        symbol: GitWorktreeSandbox.prepare_worktree
        label: 在 git_admin 锁下准备隔离工作树
        context_lines: 2
      - file: forgecruise/workspace.py
        symbol: GitWorktreeSandbox._run_git
        label: 强制禁用 Git Hooks 与自动 GC
        context_lines: 2
    test_refs:
      - file: tests/unit/test_path_guards.py
        symbol: test_worktree_sandbox_disables_git_hooks_and_sanitizes_verify_env
        label: 验证 Hook 禁用与环境清洗
    deep_dives:
      - id: dive-sandbox-hygiene-and-dotfiles
        title: 沙箱 Hook 禁用、敏感凭据剥离与 Dotfile 路径规范化
        explanation: |
          `build_sanitized_env` 仅允许 `SAFE_ENV_WHITELIST` 内的最小环境变量透传，显式剥离 `GITHUB_TOKEN`、`OPENAI_API_KEY`、`SSH_AUTH_SOCK`、`GIT_DIR` 等敏感或可劫持 Git 行为的键。路径校验前由 `_normalize_repo_rel_path` 剥除前导 `./` 与 `/`，但刻意保留 `.github/workflows` 等点文件前导点，确保 `protected_paths` 不会因路径规范化失真而被绕过。
        extra_nodes:
          - id: node-env-sanitizer
            label: build_sanitized_env
            module: forgecruise/workspace.py
            group: domain-sandbox-adapters
            badge: 白名单环境
          - id: node-path-norm
            label: _normalize_repo_rel_path
            module: forgecruise/workspace.py
            group: domain-sandbox-adapters
            badge: Dotfile 保真
        extra_edges:
          - id: edge-sandbox-env
            from: node-sandbox
            to: node-env-sanitizer
            label: 剥离凭据与 SSH Socket
            kind: guard
          - id: edge-sandbox-norm
            from: node-sandbox
            to: node-path-norm
            label: 保留点文件前缀匹配
            kind: guard
        code_refs:
          - file: forgecruise/workspace.py
            symbol: build_sanitized_env
            label: 最小白名单环境与敏感键剥离
          - file: forgecruise/workspace.py
            symbol: _normalize_repo_rel_path
            label: 保留 dotfile/dotdir 的路径规范化
          - file: forgecruise/workspace.py
            symbol: evaluate_path_boundaries
            label: 确定性核对 protected_paths 与 allowed_paths
        test_refs:
          - file: tests/unit/test_path_guards.py
            symbol: test_build_sanitized_env_strips_tokens_and_ssh_sockets
            label: 验证凭据与 SSH Socket 剥离
          - file: tests/unit/test_path_guards.py
            symbol: test_evaluate_path_boundaries_preserves_leading_dot_paths
            label: 验证点文件边界规则保真

  - id: step-04-coding-with-lessons
    title: 单向注入激活态经验并驱动编码 Agent
    summary: "控制面调用 `LessonInjector.select_for_coding` 仅筛选 `status: active` 且匹配任务 `kind` 与 `path_globs` 的仓内经验，交由 `AgentRunner.run_coding` 在隔离工作树内完成编码。"
    why: 将历史复盘经验转化为可版本化、按路径精准命中的编码护栏，同时在结构上保持仅单向流入编码与 Auto-Fix 环节。
    active_nodes:
      - node-lessons
      - node-runner
      - node-engine
    active_edges:
      - edge-lessons-runner
      - edge-engine-runner
    boundary_tags:
      - active-lessons-only
      - coding-isolation
    code_refs:
      - file: forgecruise/harness/lessons.py
        symbol: LessonInjector.select_for_coding
        label: 按 active 状态、kind 与路径规则筛选经验
        context_lines: 2
      - file: forgecruise/ports.py
        symbol: AgentRunner.run_coding
        label: 显式接收 lessons 参数的编码协议
        context_lines: 2
    test_refs:
      - file: tests/unit/test_harness_and_lessons.py
        symbol: test_lesson_injector_filters_active_and_preserves_reviewer_isolation
        label: 验证仅激活态经验注入编码且隔离审查
    deep_dives: []

  - id: step-05-path-boundary-and-tamper-guard
    title: 确定性路径边界守卫与 Spec 防篡改断言
    summary: "编码结束后，Python 控制面在提交和创建 PR 前扫描全部改动与未跟踪文件，核对 `allowed_paths` 与 `protected_paths`，并验证 `spec.md` 指纹未被 Agent 篡改。"
    why: "永不信任 Agent 的口头汇报；任何触碰未授权测试文件、工作流或越界目录的修改必须在进入 Git 历史与远端 PR 前被拦截为 `path_boundary_violation`。"
    active_nodes:
      - node-sandbox
      - node-engine
    active_edges:
      - edge-sandbox-guard
    boundary_tags:
      - gate-path-boundary
      - spec-immutability
    code_refs:
      - file: forgecruise/workspace.py
        symbol: GitWorktreeSandbox.check_path_boundaries
        label: 采集工作区变更并执行路径边界校验
        context_lines: 2
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._enforce_spec_immutability
        label: 校验运行期 spec_sha 未被篡改
        context_lines: 2
    test_refs:
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_scenario_5_unauthorized_protected_path_edit_pauses_before_pr
        label: 端到端验证越界改动在建 PR 前拦停
    deep_dives: []

  - id: step-06-commit-and-pr-sync
    title: 原子提交与平台无关 Pull Request 同步
    summary: "通过边界校验后，工作树将改动提交至 `fc/<ID>-<slug>` 分支，并调用 `GitHostAdapter.ensure_pull_request` 幂等创建或更新 PR 与元数据评论。"
    why: "1 Spec = 1 Worktree = 1 PR 的结构将变更审计面收敛到原生 PR，支持离线 `LocalGitAdapter` 与 GitHub/GitLab/Bitbucket 无缝切换。"
    active_nodes:
      - node-engine
      - node-host
    active_edges:
      - edge-engine-host-pr
    boundary_tags:
      - one-spec-one-pr
    code_refs:
      - file: forgecruise/workspace.py
        symbol: GitWorktreeSandbox.commit_all
        label: 禁用 Hook 将变更提交至任务分支
        context_lines: 2
      - file: forgecruise/hosts/local.py
        symbol: LocalGitAdapter.ensure_pull_request
        label: 本地离线适配器的幂等 PR 同步
        context_lines: 2
    test_refs:
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_scenario_1_zero_touch_merge_on_non_protected_branch
        label: 端到端验证非受保护分支零人工全自动合入
    deep_dives: []

  - id: step-07-review-verify-and-autofix
    title: 独立审查、确定性验证命令与有界 Auto-Fix
    summary: "控制面依次执行零经验独立审查（`ReviewOrchestrator`）与脱敏环境下的 `verify_cmd`；若发现确认阻塞项或测试失败，在 `max_autofix_rounds` 预算内自动修复，否则熔断至 `circuit_breaker_tripped`。"
    why: 审查质量与确定性测试退出码构成双重客观真值，有界循环既能自动消化常规缺陷，又杜绝失控烧 Token。
    active_nodes:
      - node-engine
      - node-review
      - node-sandbox
    active_edges:
      - edge-engine-review
    boundary_tags:
      - epistemic-isolation
      - gate-circuit-breaker
    code_refs:
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._run_convergent_review
        label: 调用三层收敛审查并记录零经验时间线
        context_lines: 2
      - file: forgecruise/workspace.py
        symbol: GitWorktreeSandbox.run_verify
        label: 在白名单清洗环境下执行 verify_cmd
        context_lines: 2
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._execute_autofix_round
        label: 有界 Auto-Fix 迭代与二次边界校验
        context_lines: 2
    test_refs:
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_scenario_3_single_round_blocker_autofix_converges_and_merges
        label: 单轮阻塞发现经 Auto-Fix 收敛合入
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_scenario_4_two_round_exhaustion_trips_circuit_breaker
        label: 超出修复预算触发熔断门控
    deep_dives: []

  - id: step-08-protected-gate-merge-archive
    title: 受保护分支门控、无污染合入与契约归档
    summary: "校验全绿后，若目标分支命中 `protected_branches` 且尚无人工审批，则暂停于 `awaiting_pr_approval`；获批或非受保护分支立即执行合入，并将 `spec.md` 原子归档至 `specs/archive/`。"
    why: 把工程师注意力精准保留在最终主干合入决策上；合入后自动归档并清理工作树，保持仓库与运行态整洁。
    active_nodes:
      - node-review
      - node-host
      - node-spec-store
    active_edges:
      - edge-review-host-merge
    boundary_tags:
      - gate-pr-approval
      - zero-dirty-merge
    code_refs:
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._complete_merge
        label: 串行化合入 PR、归档 Spec 并清理工作树
        context_lines: 2
      - file: forgecruise/specs.py
        symbol: FilesystemSpecStore.archive_spec
        label: 将已合入契约迁移至 specs/archive/
        context_lines: 2
    test_refs:
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_scenario_6_protected_branch_pauses_for_pr_approval_then_merges_and_persists
        label: 受保护分支等待人工审批后合入归档
    deep_dives:
      - id: dive-local-git-merge-tree
        title: LocalGitAdapter 无污染底层合入管线（merge-tree + commit-tree + read-tree）
        explanation: |
          在离线本地模式下，直接 `git checkout main && git merge` 会破坏工程师当前工作目录的未提交草稿。`LocalGitAdapter.merge_pull_request` 在 `merge_branch -> git_admin` 锁保护下，使用 `git merge-tree --write-tree` 在对象库中纯内存计算合并树，再用 `git commit-tree` 生成 squash/merge/rebase 提交并 `update-ref` 推进目标分支；若主仓库恰好停在目标分支上且工作区干净，再以 `git read-tree -u -m` 同步工作区，全程零脏切换。
        extra_nodes:
          - id: node-local-merge-plumbing
            label: merge-tree / commit-tree
            module: forgecruise/hosts/local.py
            group: domain-sandbox-adapters
            badge: 对象库合入
        extra_edges:
          - id: edge-host-local-plumbing
            from: node-host
            to: node-local-merge-plumbing
            label: 无切分支合入目标 Ref
            kind: merge
        code_refs:
          - file: forgecruise/hosts/local.py
            symbol: LocalGitAdapter.merge_pull_request
            label: 使用 merge-tree/commit-tree/read-tree 无污染落地合入
          - file: forgecruise/hosts/local.py
            symbol: LocalGitAdapter._is_mergeable
            label: 基于 merge-tree 无副作用探测冲突
        test_refs:
          - file: tests/unit/test_concurrency_primitives.py
            symbol: test_sandbox_verify_semaphore_and_local_adapter_serialized_merge
            label: 验证 LocalGitAdapter 串行化无污染合入
---

# 导览 01：Spec 契约到合入归档的完整自主闭环与四道人工门控

本导览梳理 ForgeCruise 最核心的单任务端到端主链路：从静态契约解析与无环依赖校验，到隔离工作树创建、单向经验注入编码、确定性路径守卫、PR 同步、零经验独立审查、有界自动修复，直至受保护分支审批与无污染合入归档。

- **宏观主干（8 步）**：覆盖 `FilesystemSpecStore`、`WorkflowEngine`、`RuntimeStore`、`GitWorktreeSandbox`、`LessonInjector`、`ReviewOrchestrator` 与 `LocalGitAdapter` 之间的控制流与四道 `Needs You` 人工门控。
- **微观下钻分支（3 组）**：深入剖析 `LocalGitAdapter` 的 `merge-tree`/`commit-tree`/`read-tree` 无污染底层合入、`GitWorktreeSandbox` 的 Hook 禁用与点文件边界规范化，以及长任务进展感知续跑与启动期中断对账机制。
- **关联实录轨迹**：`trace-zero-touch-lifecycle`。
