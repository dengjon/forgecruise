---
id: tour-05-promotion-stacks
order: 5
title: 集成分支栈、多 Spec 协同交付与 Promotion 整体提升闭环
subtitle: 从共享 feat/* 集成分支自动供给与原子改道，到 Promotion Spec 排空门控、目标漂移复验、整体审查与前端 DAG 拓扑渲染
category: stacks
estimated_minutes: 11
entry_trigger: forgecruise spec promote feat/interactive-explorer --into master --merge-strategy merge
related_trace_id: null
graph:
  nodes:
    - id: node-spec-retarget
      label: spec new / retarget
      module: forgecruise/specs.py
      group: domain-surface
      badge: base_branch 供给
    - id: node-child-delivery
      label: 子 Spec 独立交付
      module: forgecruise/engine.py
      group: domain-control-plane
      badge: 合入 feat/*
    - id: node-promote-cli
      label: spec promote
      module: forgecruise/specs.py
      group: domain-surface
      badge: PROMOTE-* 契约
    - id: node-drain-sync
      label: 排空门控 & 漂移校验
      module: forgecruise/engine.py
      group: domain-control-plane
      badge: base_sync_strategy
    - id: node-integ-review
      label: 整体集成审查
      module: forgecruise/engine.py
      group: domain-review-isolation
      badge: 0 经验整体审查
    - id: node-promote-merge
      label: Promotion 合入主干
      module: forgecruise/engine.py
      group: domain-control-plane
      badge: merge / squash / rebase
    - id: node-stacks-ui
      label: StacksDagView & SpecsView
      module: web/src/components/StacksDagView.tsx
      group: domain-observability-harness
      badge: 拓扑栈与三分区
  edges:
    - id: edge-retarget-child
      from: node-spec-retarget
      to: node-child-delivery
      label: 声明共享集成分支与依赖
      kind: flow
    - id: edge-child-promote
      from: node-child-delivery
      to: node-promote-cli
      label: 汇总子 Spec 变更栈
      kind: flow
    - id: edge-promote-drain
      from: node-promote-cli
      to: node-drain-sync
      label: 等待子 Spec 全部排空
      kind: guard
    - id: edge-drain-review
      from: node-drain-sync
      to: node-integ-review
      label: 聚合路径审计与漂移复验
      kind: guard
    - id: edge-review-merge
      from: node-integ-review
      to: node-promote-merge
      label: 人工审批后提升至主干
      kind: merge
    - id: edge-merge-ui
      from: node-promote-merge
      to: node-stacks-ui
      label: 投射 Pending Promotion 与拓扑 DAG
      kind: projection
steps:
  - id: step-01-integration-branch-authoring
    title: "声明共享集成分支（`base_branch` 自动供给与 `spec retarget`）"
    summary: "面向大型多阶段特性，工程师让多个子 Spec 共用 `target_branch: feat/<topic>` 并指定 `base_branch: master`；引擎在首次执行时调用 `ensure_branch` 幂等创建远端集成分支，也支持随时用 `spec retarget` 批量原子改道。"
    why: "无需引入重型多级规划树，直接用原生 Git 集成分支 + `depends_on` 组合出清晰可控的多 Spec 变更栈。"
    active_nodes:
      - node-spec-retarget
    active_edges:
      - edge-retarget-child
    boundary_tags:
      - integration-branch
      - atomic-retarget
    code_refs:
      - file: forgecruise/specs.py
        symbol: FilesystemSpecStore.retarget_specs
        label: 批量原子修改 Spec 的 target_branch 与 base_branch
        context_lines: 2
      - file: forgecruise/cli/main.py
        symbol: cmd_spec_retarget
        label: CLI 改道命令与活跃运行防冲突保护
        context_lines: 2
      - file: forgecruise/hosts/local.py
        symbol: LocalGitAdapter.ensure_branch
        label: 幂等供给缺失的集成分支
        context_lines: 2
    test_refs:
      - file: tests/integration/test_cli.py
        symbol: test_cli_integration_branch_retarget_promote_list_and_show
        label: 验证 CLI retarget 与 promote 全流程
    deep_dives: []

  - id: step-02-child-spec-delivery
    title: 子 Spec 独立零打扰交付至非受保护集成分支
    summary: "每个子 Spec 仍遵守 `1 Spec = 1 Worktree = 1 PR`，走完编码、边界守卫、独立审查与验证后自动合入 `feat/*`（默认非受保护分支，免去逐个主干人工点击），并在 `SpecView` 上标记为尚未落地默认主干。"
    why: 将细粒度子任务的高频交付与最终主干的谨慎合入解耦，大幅降低工程师在长特性开发中的上下文切换成本。
    active_nodes:
      - node-child-delivery
    active_edges:
      - edge-retarget-child
      - edge-child-promote
    boundary_tags:
      - zero-touch-integration
      - one-spec-one-pr
    code_refs:
      - file: forgecruise/engine.py
        symbol: WorkflowEngine.execute_spec
        label: 驱动子 Spec 走完编码、审查、验证并合入集成分支
        context_lines: 2
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._resolve_branch_parent
        label: 解析集成分支对应的基础主干以按需供给
        context_lines: 2
    test_refs:
      - file: tests/integration/test_integration_branch_promotion.py
        symbol: test_full_integration_branch_and_promotion_lifecycle_with_autofix_and_merge_commit
        label: 端到端验证多子 Spec 合入集成分支并提升主干
    deep_dives: []

  - id: step-03-create-promotion-spec
    title: "通过 `spec promote` 声明 Promotion Spec 提升契约"
    summary: "`forgecruise spec promote <branch> --into master` 创建一份带有 `promote_from: <branch>`、`merge_strategy`（`merge` / `squash` / `rebase`）、`wait_for_branch_specs` 与 `base_sync_strategy` 的正式 Promotion Spec。"
    why: 把“集成分支提升主干”本身也建模为一份版本化的 Spec 契约，复用同一套只读控制台、审批门控与审计事件流。
    active_nodes:
      - node-promote-cli
    active_edges:
      - edge-child-promote
      - edge-promote-drain
    boundary_tags:
      - promotion-spec
      - declarative-release
    code_refs:
      - file: forgecruise/specs.py
        symbol: FilesystemSpecStore.create_promotion_spec
        label: 生成带 promote_from 与提升策略的 Promotion Spec
        context_lines: 2
      - file: forgecruise/cli/main.py
        symbol: cmd_spec_promote
        label: CLI 创建 Promotion Spec 入口
        context_lines: 2
      - file: forgecruise/models.py
        symbol: SpecFrontmatter.is_promotion
        label: 判断契约是否为 Promotion 类型
        context_lines: 2
    test_refs:
      - file: tests/integration/test_integration_branch_promotion.py
        symbol: test_promotion_rebase_strategy_and_merge_base_sync
        label: 验证 rebase 提升策略与 merge_base 同步模式
    deep_dives: []

  - id: step-04-drain-gate-and-drift-sync
    title: 子 Spec 排空门控、聚合路径审计与主干漂移验证
    summary: "`execute_promotion` 先由 `_is_promotion_drained` 确认该集成分支下所有未关闭子 Spec 已合入完毕，再对整条集成分支累计改动执行聚合路径审计，并按 `base_sync_strategy` 检查主干前进引发的冲突或语义漂移。"
    why: 避免集成分支尚未收齐子任务就提前发起提升，同时拦截绕过子 Spec 私自推到集成分支上的越界修改与主干隐性回归。
    active_nodes:
      - node-drain-sync
    active_edges:
      - edge-promote-drain
      - edge-drain-review
    boundary_tags:
      - wait-for-branch-specs
      - aggregate-path-audit
    code_refs:
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._is_promotion_drained
        label: 检查同集成分支下是否仍有未完结子 Spec
        context_lines: 2
      - file: forgecruise/engine.py
        symbol: WorkflowEngine.execute_promotion
        label: Promotion 聚合路径审计、漂移验证与整体闭环
        context_lines: 2
    test_refs:
      - file: tests/integration/test_integration_branch_promotion.py
        symbol: test_promotion_aggregate_path_audit_blocks_out_of_band_edits_before_pr
        label: 聚合路径审计在建 PR 前拦停带外越界提交
      - file: tests/integration/test_integration_branch_promotion.py
        symbol: test_promotion_trial_merge_catches_main_drift_and_restores_worktree_cleanly
        label: trial_merge 捕获主干漂移且无污染还原工作树
    deep_dives:
      - id: dive-base-sync-and-promotion-exclusivity
        title: "`base_sync_strategy` 三种漂移验证语义与 Promotion 双向排他调度"
        explanation: |
          Promotion 契约支持三种 `base_sync_strategy`：`trial_merge`（默认，利用 `run_verify_with_trial_merge` 在不改写集成分支历史的前提下模拟合入最新主干并运行 `verify_cmd`，捕获语义漂移后恢复干净工作树）、`merge_base`（真正把主干并入集成分支工作树并校验冲突）以及 `none`（仅在当前分支头验证）。在并发调度器中，`has_branch_promotion_conflict` 确保同一集成分支的 Promotion 与任意子 Spec 永远不会并发运行，防止边合子任务边提升导致审计快照失真。
        extra_nodes:
          - id: node-promo-wt
            label: prepare_promotion_worktree
            module: forgecruise/workspace.py
            group: domain-sandbox-adapters
            badge: 检出集成分支
          - id: node-trial-merge
            label: run_verify_with_trial_merge
            module: forgecruise/workspace.py
            group: domain-sandbox-adapters
            badge: 试合并漂移检测
        extra_edges:
          - id: edge-drain-promo-wt
            from: node-drain-sync
            to: node-promo-wt
            label: 准备只读/同步工作树
            kind: flow
          - id: edge-promo-wt-trial
            from: node-promo-wt
            to: node-trial-merge
            label: trial_merge 验证主干漂移
            kind: guard
        code_refs:
          - file: forgecruise/workspace.py
            symbol: GitWorktreeSandbox.prepare_promotion_worktree
            label: 检出集成分支头并计算相对目标分支的 merge-base
          - file: forgecruise/workspace.py
            symbol: GitWorktreeSandbox.run_verify_with_trial_merge
            label: 临时试合并最新主干执行验证并还原工作树
          - file: forgecruise/engine.py
            symbol: WorkflowEngine.has_branch_promotion_conflict
            label: 并发波次中强制 Promotion 与子 Spec 双向排他
        test_refs:
          - file: tests/integration/test_integration_branch_promotion.py
            symbol: test_promotion_merge_conflict_pauses_at_circuit_breaker_with_file_list
            label: 真实主干冲突列出冲突文件并熔断
          - file: tests/integration/test_concurrent_execution.py
            symbol: test_bidirectional_promotion_branch_exclusivity
            label: 验证 Promotion 与子 Spec 双向排他调度

  - id: step-05-holistic-integration-review
    title: "零经验注入的整体集成审查（`integration_review`）"
    summary: "开启 `integration_review: true` 后，控制面对整条集成分支相对目标主干的完整聚合 Diff 发起零经验三层收敛审查；若发现跨子 Spec 衔接漏洞，可在同一集成分支上执行有界 Auto-Fix 并以冻结增量范围复审收敛。"
    why: 每个子 Spec 单独审查都可能合理，但组合在一起可能暴露跨模块契约不一致；整体审查在不破坏认识论隔离的前提下守住最终架构完整性。
    active_nodes:
      - node-integ-review
    active_edges:
      - edge-drain-review
      - edge-review-merge
    boundary_tags:
      - holistic-review
      - epistemic-isolation
    code_refs:
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._run_convergent_review
        label: 以零经验注入与冻结增量策略执行整体集成审查
        context_lines: 2
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._render_promotion_pr_body
        label: 汇总各子 Spec 清单生成 Promotion PR 说明
        context_lines: 2
    test_refs:
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_promotion_review_uses_frozen_delta_scope_and_converges
        label: 验证 Promotion 整体审查遵循冻结增量收敛
    deep_dives: []

  - id: step-06-promotion-merge-and-dag-ui
    title: "Promotion 合入主干与 `StacksDagView` 拓扑可视化"
    summary: "通过整体审查、验证与受保护分支人工审批后，Promotion PR 按配置策略合入 `master` 并归档；只读控制台的 `StacksDagView` 按集成分支栈与拓扑深度自动绘制上下游依赖链，悬停节点无抖动高亮完整影响路径。"
    why: 让工程师一眼看清每条集成分支上子 Spec 的合入进度、等待提升状态与跨任务阻塞关系。
    active_nodes:
      - node-promote-merge
      - node-stacks-ui
    active_edges:
      - edge-review-merge
      - edge-merge-ui
    boundary_tags:
      - topology-dag
      - pending-promotion
    code_refs:
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._complete_merge
        label: 按 merge_strategy 串行合入主干并归档 Promotion Spec
        context_lines: 2
      - file: web/src/components/StacksDagView.tsx
        symbol: StacksDagView
        label: 按集成分支栈与拓扑深度渲染 Spec DAG
        context_lines: 2
    test_refs:
      - file: tests/integration/test_api_and_sse.py
        symbol: test_api_target_branch_filter_and_promotion_spec_views
        label: 验证 API 目标分支筛选与 Promotion 视图字段
    deep_dives:
      - id: dive-three-partitions-and-pending-promotion
        title: "`SpecsView` 三分区生命周期隔离与 `Pending Promotion` 状态推导"
        explanation: |
          前端运维台将所有 Spec 严格划分进互不重叠的三个分区：`Active Pipeline`（活跃流转）、`Draft Pool`（未就绪草稿）与 `Archive`（已落地主干或已关闭）。当子 Spec 合入 `feat/*` 集成分支但尚未经 Promotion 落地默认主干时，后端投影设置 `landed_on_default_branch: false`，前端 `isPendingPromotion` 据此将其留在 `Active Pipeline` 中而非提前归档，直到最终提升合入主干才转入 `Archive`，彻底避免“已合入分支但忘了上主干”的交付黑洞。
        extra_nodes:
          - id: node-spec-partitions
            label: specPartitions.ts
            module: web/src/utils/specPartitions.ts
            group: domain-observability-harness
            badge: 三分区纯函数
          - id: node-specs-view
            label: SpecsView
            module: web/src/views/SpecsView.tsx
            group: domain-observability-harness
            badge: Live-Ops 工作台
        extra_edges:
          - id: edge-ui-to-partitions
            from: node-stacks-ui
            to: node-spec-partitions
            label: 判定 Pending Promotion 与三分区归属
            kind: projection
          - id: edge-partitions-to-view
            from: node-spec-partitions
            to: node-specs-view
            label: 驱动漏斗与分区切换
            kind: projection
        code_refs:
          - file: web/src/utils/specPartitions.ts
            symbol: isPendingPromotion
            label: 判定已合入集成分支但尚未落地默认主干的子 Spec
          - file: web/src/utils/specPartitions.ts
            symbol: getSpecPartition
            label: 严格划分 active / draft / archive 三分区
          - file: web/src/views/SpecsView.tsx
            symbol: SpecsView
            label: Live-Ops 漏斗、Needs You 横幅与三分区渲染
        test_refs:
          - file: tests/integration/test_api_and_sse.py
            symbol: test_batched_spec_views_lightweight_projections_run_filters_and_resolved_harness
            label: 验证后端轻量级 SpecView 投影字段完整性
---

# 导览 05：集成分支栈、多 Spec 协同交付与 Promotion 整体提升闭环

本导览展示如何用轻量的 `target_branch`、`base_branch`、`depends_on` 与 `spec promote` 组织大型多阶段特性，而无需引入复杂的多层任务树或火车分支状态机。

- **宏观主干（6 步）**：从声明共享 `feat/*` 集成分支与原子 `retarget`，到子 Spec 独立零打扰合入、创建 `PROMOTE-*` 契约、子任务排空门控与主干漂移检查、零经验整体集成审查，直至最终提升合入主干并在 `StacksDagView` 中呈现完整拓扑栈。
- **微观下钻分支（2 组）**：深入对比 `base_sync_strategy`（`trial_merge` / `merge_base` / `none`）的漂移验证语义与双向排他调度，以及前端 `SpecsView` 三分区生命周期隔离与 `Pending Promotion`（`!landed_on_default_branch`）精确归类逻辑。
