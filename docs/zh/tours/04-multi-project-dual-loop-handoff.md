---
id: tour-04-multi-project-handoff
order: 4
title: 多项目控制面、双循环分阶段协作与跨平台 Git 交接通道
subtitle: 从工作区自动解析与托管克隆，到 WorkspaceDaemon 配额隔离、fc/state 孤儿分支交接与 GitHub/GitLab/Bitbucket 托管适配
category: multi-project
estimated_minutes: 13
entry_trigger: forgecruise run daemon --all-projects --role dispatch --owner me
related_trace_id: trace-human-gates
graph:
  nodes:
    - id: node-resolve-ws
      label: resolve_workspace
      module: forgecruise/config.py
      group: domain-surface
      badge: 5 层配置覆盖
    - id: node-repo-mgr
      label: RepoManager
      module: forgecruise/repos.py
      group: domain-control-plane
      badge: 托管克隆 & setup
    - id: node-ws-daemon
      label: WorkspaceDaemon
      module: forgecruise/workspace_daemon.py
      group: domain-control-plane
      badge: 全局配额与隔离
    - id: node-dispatch
      label: Dispatch 内循环
      module: forgecruise/engine.py
      group: domain-control-plane
      badge: --role dispatch
    - id: node-fc-state
      label: GitStateChannel (fc/state)
      module: forgecruise/handoff.py
      group: domain-control-plane
      badge: 孤儿分支 CAS
    - id: node-converge
      label: Converge 外循环
      module: forgecruise/engine.py
      group: domain-control-plane
      badge: --role converge
    - id: node-hosts
      label: GitHub / GitLab / Bitbucket
      module: forgecruise/hosts/github.py
      group: domain-sandbox-adapters
      badge: 多平台适配器
  edges:
    - id: edge-ws-repo
      from: node-resolve-ws
      to: node-repo-mgr
      label: 解析项目与目标仓库
      kind: flow
    - id: edge-repo-daemon
      from: node-repo-mgr
      to: node-ws-daemon
      label: 就绪克隆供工作区调度
      kind: flow
    - id: edge-daemon-dispatch
      from: node-ws-daemon
      to: node-dispatch
      label: 本机按 owner 派发编码
      kind: flow
    - id: edge-dispatch-state
      from: node-dispatch
      to: node-fc-state
      label: 推送分支与交接信封
      kind: handoff
    - id: edge-state-converge
      from: node-fc-state
      to: node-converge
      label: 共享主机拉取并认领收敛
      kind: handoff
    - id: edge-converge-hosts
      from: node-converge
      to: node-hosts
      label: 跨平台 PR/MR 审查检查与合入
      kind: merge
steps:
  - id: step-01-resolve-workspace
    title: "`resolve_workspace` 统一解析单仓与独立多项目控制面"
    summary: "控制面按优先级依次检测当前目录 `.forgecruise/config.yaml`、`workspace.yaml`、`FORGECRUISE_WORKSPACE` 环境变量及用户默认工作区提示；若身处纯净目标代码仓中，则通过 `git remote origin` 归一化匹配对应项目。"
    why: "让目标业务仓保持 100% 纯净（零 `specs/` 与部署配置污染），同时工程师在任意目录敲 `forgecruise` 都能免手动传参命中正确上下文。"
    active_nodes:
      - node-resolve-ws
    active_edges:
      - edge-ws-repo
    boundary_tags:
      - out-of-repo-control-plane
      - config-precedence
    code_refs:
      - file: forgecruise/config.py
        symbol: resolve_workspace
        label: 单仓与外部控制面工作区统一解析入口
        context_lines: 2
      - file: forgecruise/config.py
        symbol: load_workspace_project_context
        label: 合并 workspace -> project -> local -> env 配置层
        context_lines: 2
      - file: forgecruise/config.py
        symbol: normalize_git_url
        label: 归一化 SSH/HTTPS 远端地址用于自动项目匹配
        context_lines: 2
    test_refs:
      - file: tests/integration/test_multi_project_workspace.py
        symbol: test_multi_project_config_layering_and_workspace_discovery
        label: 验证多层配置优先级与 origin 反查项目
      - file: tests/integration/test_multi_project_workspace.py
        symbol: test_external_control_plane_workflow_engine_does_not_require_spec_in_target_repo
        label: 验证外部控制面模式下目标仓零 specs/ 污染
    deep_dives: []

  - id: step-02-repo-manager-clones
    title: "`RepoManager` 隔离托管克隆与语言无关 `setup_cmd`"
    summary: "在多项目控制面模式下，`RepoManager.ensure_ready` 在 `.forgecruise/state/repos/<project-id>` 下维护托管克隆、校验 `origin` 一致性，并以禁用 Hook、脱敏凭据的方式执行同步与项目级 `setup_cmd`。"
    why: 统一管理多仓库代码副本与依赖初始化，让每个注册项目共享一致的隔离沙箱底座而不污染控制面仓。
    active_nodes:
      - node-repo-mgr
    active_edges:
      - edge-ws-repo
      - edge-repo-daemon
    boundary_tags:
      - managed-clones
      - credential-isolation
    code_refs:
      - file: forgecruise/repos.py
        symbol: RepoManager.ensure_ready
        label: 校验远端一致性、克隆/抓取并按需执行 setup_cmd
        context_lines: 2
      - file: forgecruise/repos.py
        symbol: RepoManager.run_setup
        label: 在清洗后的环境下执行语言无关初始化命令
        context_lines: 2
    test_refs:
      - file: tests/integration/test_multi_project_workspace.py
        symbol: test_managed_clone_setup_verify_isolation_and_clean_control_plane
        label: 验证托管克隆、setup 隔离与控制面洁净度
      - file: tests/integration/test_multi_project_workspace.py
        symbol: test_repo_manager_detects_origin_mismatch
        label: 检测托管目录 origin 漂移并快速报错
    deep_dives: []

  - id: step-03-workspace-daemon
    title: "`WorkspaceDaemon` 多项目轮询、全局配额与故障隔离"
    summary: "`WorkspaceDaemon.tick` 每个周期先执行一次控制面与 `fc/state` 同步，再在全局并发上限与单项目配额约束下驱动全部注册项目；单个项目的异常仅写入其事件账本，绝不连累其他项目。"
    why: "让一台共享主机稳定承载十余个仓库的自治闭环，同时提供零副作用 `inspect_pending_work` 供外部定时自动化做零 Token 预检。"
    active_nodes:
      - node-ws-daemon
    active_edges:
      - edge-repo-daemon
      - edge-daemon-dispatch
    boundary_tags:
      - multi-project-quotas
      - fault-isolation
    code_refs:
      - file: forgecruise/workspace_daemon.py
        symbol: WorkspaceDaemon.tick
        label: 统筹全局并发上限、单项目执行与错误隔离
        context_lines: 2
      - file: forgecruise/workspace_daemon.py
        symbol: WorkspaceDaemon.sync_control_plane
        label: 每周期同步控制面 specs 分支与 fc/state 状态
        context_lines: 2
      - file: forgecruise/workspace_daemon.py
        symbol: WorkspaceDaemon.inspect_pending_work
        label: 无副作用扫描全工作区可执行待办
        context_lines: 2
    test_refs:
      - file: tests/integration/test_multi_project_workspace.py
        symbol: test_workspace_daemon_orchestration_concurrency_error_isolation_and_precheck
        label: 验证多项目编排、错误隔离与 precheck
      - file: tests/integration/test_multi_project_workspace.py
        symbol: test_workspace_daemon_respects_global_cap_when_project_already_has_active_runs
        label: 验证存在活跃 Run 时严格遵守全局并发配额
    deep_dives: []

  - id: step-04-dispatch-inner-loop
    title: "混合分阶段 Dispatch 内循环（本机 `--role dispatch --owner me`）"
    summary: "工程师本机以 `worker_role: dispatch` 仅认领归属自己且允许本地派发的 Spec，完成快速编码、确定性路径守卫与本地验证后推送任务分支并发布 `ready_for_converge` 信封，不在本机阻塞等待漫长的独立审查与远端 CI。"
    why: 充分发挥本机开发环境与可选 ADE 的快速迭代优势，把重型审查、完整 CI 校验与主干合入卸载到共享主机外循环。
    active_nodes:
      - node-dispatch
    active_edges:
      - edge-daemon-dispatch
      - edge-dispatch-state
    boundary_tags:
      - split-stage-dispatch
      - owner-routing
    code_refs:
      - file: forgecruise/engine.py
        symbol: WorkflowEngine.dispatch_spec
        label: 执行本机编码、边界校验、快速验证与交接发布
        context_lines: 2
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._matches_dispatch_mode
        label: 按 worker_role、owner 与 dispatch_mode 路由任务
        context_lines: 2
    test_refs:
      - file: tests/integration/test_hybrid_dispatch_converge.py
        symbol: test_hybrid_two_host_end_to_end_dispatch_handoff_converge_approve_merge_archive
        label: 双机端到端验证 Dispatch -> fc/state -> Converge 闭环
      - file: tests/integration/test_hybrid_dispatch_converge.py
        symbol: test_role_owner_dispatch_mode_promotion_routing_and_reusable_stage_primitives
        label: 验证角色、负责人与 dispatch_mode 路由矩阵
    deep_dives: []

  - id: step-05-git-state-channel
    title: "`GitStateChannel` 孤儿分支 `fc/state` 乐观并发交接"
    summary: "`GitStateChannel` 在控制面仓库中维护独立孤儿分支 `fc/state`，以每个 Spec 一份 JSON 信封（`HandoffEnvelope`）记录认领归属、阶段状态、PR 信息与失败摘录，全程零外部数据库或消息队列依赖。"
    why: 任何支持 Git 的团队（GitHub、GitLab、Bitbucket 或自建 Git 服务器）开箱即得跨机协作通道，且绝不向主分支历史注入噪声提交。
    active_nodes:
      - node-fc-state
    active_edges:
      - edge-dispatch-state
      - edge-state-converge
    boundary_tags:
      - orphan-git-branch
      - zero-broker
    code_refs:
      - file: forgecruise/handoff.py
        symbol: GitStateChannel.claim_spec
        label: 基于远端推送原子 CAS 认领 Spec 并检测过期租约
        context_lines: 2
      - file: forgecruise/handoff.py
        symbol: GitStateChannel.publish_envelope
        label: 校验归属并原子发布阶段流转或失败信封
        context_lines: 2
      - file: forgecruise/handoff.py
        symbol: ControlPlaneSyncer.commit_and_push_archive
        label: 合入后同步归档目录至远端控制面仓
        context_lines: 2
    test_refs:
      - file: tests/unit/test_handoff_channel.py
        symbol: test_orphan_branch_creation_never_touches_main_and_supports_local_only
        label: 孤儿分支初始化绝不触碰主干
      - file: tests/unit/test_handoff_channel.py
        symbol: test_concurrent_non_conflicting_spec_pushes_succeed_via_rebase
        label: 互不冲突的 Spec 并发推送经自动 rebase 成功合流
    deep_dives:
      - id: dive-fc-state-cas-and-remote-failure
        title: "`fc/state` 乐观并发锁、租约 TTL 回收与远端 Dispatch 失败可见性"
        explanation: |
          多机竞争同一 Spec 时，`claim_spec` 在独立工作树写入信封并尝试 `git push`；若远端先行推进，控制面自动重新评估该信封路径是否已被他人改写，若存在未过期的其他主机有效认领则立即回滚工作树并抛出 `ClaimConflictError`，防止静默抢锁与混合 JSON 合并。即使本机 Dispatch 在建 PR 前就因路径越界或验证失败触发熔断，`publish_envelope` 仍会把 `executor_host`、`gate`、`reason` 与 `error_excerpt` 同步至 `fc/state`，共享只读 Web 控制台通过 `build_spec_views` 即可直接向全团队展示失败详情与恢复命令。
        extra_nodes:
          - id: node-cas-resolve
            label: _resolve_claim_remote_change
            module: forgecruise/handoff.py
            group: domain-control-plane
            badge: CAS 冲突重评
          - id: node-remote-projection
            label: build_spec_views 远端投影
            module: forgecruise/store.py
            group: domain-control-plane
            badge: 共享台只读呈现
        extra_edges:
          - id: edge-state-cas
            from: node-fc-state
            to: node-cas-resolve
            label: 同秒竞争防静默抢锁
            kind: guard
          - id: edge-state-projection
            from: node-fc-state
            to: node-remote-projection
            label: 投射远端失败摘录与门控
            kind: projection
        code_refs:
          - file: forgecruise/handoff.py
            symbol: GitStateChannel._resolve_claim_remote_change
            label: 推送竞争后重评远端信封合法性与 TTL 过期
          - file: forgecruise/handoff.py
            symbol: GitStateChannel._resolve_publish_remote_change
            label: 校验归属并杜绝跨主机混合 JSON 合并
          - file: forgecruise/store.py
            symbol: RuntimeStore.build_spec_views
            label: 将远端 fc/state 信封融合为只读 SpecView
        test_refs:
          - file: tests/unit/test_handoff_channel.py
            symbol: test_atomic_same_spec_claim_conflict_and_stale_reclaim
            label: 验证同 Spec 冲突拒绝与过期租约接管
          - file: tests/unit/test_handoff_channel.py
            symbol: test_same_second_claim_race_prevents_silent_claim_theft
            label: 同秒竞态严防静默窃取认领权
          - file: tests/integration/test_hybrid_dispatch_converge.py
            symbol: test_hybrid_dispatch_failures_push_zero_prs_and_share_failure_via_fc_state
            label: 建 PR 前失败不推脏 PR 且跨机同步失败原因

  - id: step-06-converge-and-multi-hosts
    title: Converge 外循环与 GitHub / GitLab / Bitbucket 平台对等适配
    summary: "共享主机运行 `converge_spec` 拉取任务分支、核验 `spec_sha` 防漂移，执行完整零经验独立审查、全量验证/CI 与有界 Auto-Fix，并通过统一的 `GitHostAdapter` 协议在 GitHub、GitLab 与 Bitbucket（Cloud/Server）完成审批检查与合入归档。"
    why: 一套内核同时驾驭三大主流代码托管平台，且严格隔离 Bot 凭据与人工审批凭据，满足企业级合规边界。
    active_nodes:
      - node-converge
      - node-hosts
    active_edges:
      - edge-state-converge
      - edge-converge-hosts
    boundary_tags:
      - split-stage-converge
      - multi-host-parity
    code_refs:
      - file: forgecruise/engine.py
        symbol: WorkflowEngine.converge_spec
        label: 共享主机拉取分支、审查验证、审批检查与合入
        context_lines: 2
      - file: forgecruise/ports.py
        symbol: GitHostAdapter
        label: 平台无关的代码托管扩展协议
        context_lines: 2
    test_refs:
      - file: tests/integration/test_hybrid_dispatch_converge.py
        symbol: test_converge_detects_spec_sha_drift_and_pauses_cleanly
        label: Converge 检测契约指纹漂移并安全暂停
      - file: tests/integration/test_cli.py
        symbol: test_cli_doctor_and_host_wiring_for_gitlab_and_bitbucket
        label: 验证 GitLab 与 Bitbucket 托管装配与健康诊断
    deep_dives:
      - id: dive-multi-host-adapter-parity
        title: "多平台 `GitHostAdapter` 对等实现：GitHub App 令牌隔离与瞬态合入重试 vs GitLab / Bitbucket"
        explanation: |
          `GitHubCLIAdapter` 薄封装 `gh pr` 并接入 `GitHubAppTokenProvider` 动态签发与缓存 Bot 安装令牌，PR 读写使用 Bot 令牌而人工 `approve_pull_request` 严格隔离回落人工凭据；合入时对远端瞬态错误自动重试，遇真实冲突快速失败。`GitLabAdapter` 与 `BitbucketAdapter`（自动识别 Cloud 与自托管 Server/Data Center 两套 REST 语义）均以纯 Python 标准库实现，零第三方 HTTP SDK 依赖，并在错误与日志输出中强制脱敏所有 Token。
        extra_nodes:
          - id: node-gh-adapter
            label: GitHubCLIAdapter & App Token
            module: forgecruise/hosts/github.py
            group: domain-sandbox-adapters
            badge: 瞬态重试 + App 隔离
          - id: node-gl-adapter
            label: GitLabAdapter
            module: forgecruise/hosts/gitlab.py
            group: domain-sandbox-adapters
            badge: 纯标准库 REST
          - id: node-bb-adapter
            label: BitbucketAdapter
            module: forgecruise/hosts/bitbucket.py
            group: domain-sandbox-adapters
            badge: Cloud / Server 双模
        extra_edges:
          - id: edge-hosts-gh
            from: node-hosts
            to: node-gh-adapter
            label: gh CLI + GitHub App
            kind: flow
          - id: edge-hosts-gl
            from: node-hosts
            to: node-gl-adapter
            label: MR / Pipeline / Approval
            kind: flow
          - id: edge-hosts-bb
            from: node-hosts
            to: node-bb-adapter
            label: PR / Build Status / Version Lock
            kind: flow
        code_refs:
          - file: forgecruise/hosts/github.py
            symbol: GitHubCLIAdapter.merge_pull_request
            label: GitHub 合入瞬态错误重试与冲突快速失败
          - file: forgecruise/hosts/github.py
            symbol: GitHubAppTokenProvider.get_token
            label: GitHub App 令牌缓存与自动续期
          - file: forgecruise/hosts/gitlab.py
            symbol: GitLabAdapter.merge_pull_request
            label: GitLab MR 多策略合入与 Rebase 等待
          - file: forgecruise/hosts/bitbucket.py
            symbol: BitbucketAdapter.merge_pull_request
            label: Bitbucket Cloud 与 Server 版本号并发控制合入
        test_refs:
          - file: tests/adapters/test_github_cli_adapter.py
            symbol: test_github_cli_adapter_merge_retries_transient_errors_and_fails_fast_on_conflict
            label: 验证 GitHub 瞬态合入重试与冲突快败
          - file: tests/adapters/test_gitlab_adapter.py
            symbol: test_gitlab_adapter_full_mr_lifecycle_approvals_checks_and_merge
            label: 验证 GitLab MR 全生命周期与审批隔离
          - file: tests/adapters/test_bitbucket_adapter.py
            symbol: test_bitbucket_server_lifecycle_version_concurrency_and_human_approval
            label: 验证 Bitbucket Server 版本并发与人工审批
---

# 导览 04：多项目控制面、双循环分阶段协作与跨平台 Git 交接通道

本导览拆解 ForgeCruise 从单人单仓演进为多仓库共享控制面与“本机 Dispatch + 共享主机 Converge”双循环团队拓扑的完整实现链路。

- **宏观主干（6 步）**：覆盖 `resolve_workspace` 五层配置解析、`RepoManager` 托管克隆、`WorkspaceDaemon` 全局并发配额与故障隔离、本机 Dispatch 内循环、`GitStateChannel` 孤儿分支 `fc/state` 交接，以及 Converge 外循环与三大代码托管平台适配。
- **微观下钻分支（2 组）**：深入剖析 `fc/state` 乐观并发 CAS 认领锁、TTL 回收与远端失败摘录共享，以及 GitHub/GitLab/Bitbucket 多平台适配器对等性与凭据脱敏机制。
- **关联实录轨迹**：`trace-human-gates`。
