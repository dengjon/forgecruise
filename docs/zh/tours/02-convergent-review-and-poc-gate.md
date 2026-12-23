---
id: tour-02-review-poc
order: 2
title: 三层收敛审查体系与“无复现，不阻塞”临时沙箱 PoC 门控
subtitle: 从认识论防火墙、只读快照断言、大 Diff 分片与 Skeptic 反驳，到临时沙箱 PoC 验证与单调收敛守卫
category: review
estimated_minutes: 14
entry_trigger: forgecruise review FIX-001 --worktree .forgecruise/state/worktrees/FIX-001
related_trace_id: trace-review-convergence-poc
graph:
  nodes:
    - id: node-ports-firewall
      label: AgentRunner.run_review
      module: forgecruise/ports.py
      group: domain-surface
      badge: 签名级零经验
    - id: node-snapshot
      label: snapshot_worktree_state
      module: forgecruise/workspace.py
      group: domain-sandbox-adapters
      badge: 只读断言
    - id: node-sharding
      label: Sharded Round 0 Review
      module: forgecruise/review.py
      group: domain-review-isolation
      badge: 模块亲和分片
    - id: node-skeptic
      label: Skeptic Verifier
      module: forgecruise/review.py
      group: domain-review-isolation
      badge: 对抗式证伪
    - id: node-poc-gate
      label: Ephemeral PoC Gate
      module: forgecruise/review.py
      group: domain-review-isolation
      badge: 无复现不阻塞
    - id: node-convergence
      label: Frozen-Delta & Convergence
      module: forgecruise/review.py
      group: domain-review-isolation
      badge: 单调收敛
    - id: node-autofix
      label: Bounded Auto-Fix
      module: forgecruise/runners/codex.py
      group: domain-sandbox-adapters
      badge: 注入红灯复现
  edges:
    - id: edge-firewall-snapshot
      from: node-ports-firewall
      to: node-snapshot
      label: 审查前采集工作区指纹
      kind: isolation
    - id: edge-snapshot-shard
      from: node-snapshot
      to: node-sharding
      label: Round 0 切分与去重
      kind: flow
    - id: edge-shard-skeptic
      from: node-sharding
      to: node-skeptic
      label: 核验阻塞发现事实依据
      kind: guard
    - id: edge-skeptic-poc
      from: node-skeptic
      to: node-poc-gate
      label: 对剩余阻塞项执行 PoC 验证
      kind: guard
    - id: edge-poc-convergence
      from: node-poc-gate
      to: node-convergence
      label: 冻结增量范围与单调收敛裁决
      kind: guard
    - id: edge-convergence-autofix
      from: node-convergence
      to: node-autofix
      label: 携带已确认 PoC 摘录触发修复
      kind: retry
steps:
  - id: step-01-epistemic-firewall
    title: 认识论防火墙：协议与模型层物理阻断经验注入
    summary: "`AgentRunner.run_review(request)` 与 `ReviewRequest` 数据模型从签名与字段定义上就不包含任何 `lessons` 字段，确保独立审查、Skeptic 与 PoC 生成三个环节全程零经验污染。"
    why: 若编码器与审查器共享同一套人工经验提示词，错误先验会导致二者达成盲区共识，破坏独立审查的客观性。
    active_nodes:
      - node-ports-firewall
    active_edges:
      - edge-firewall-snapshot
    boundary_tags:
      - epistemic-isolation
      - zero-lessons
    code_refs:
      - file: forgecruise/ports.py
        symbol: AgentRunner.run_review
        label: 协议签名不接收 lessons 参数
        context_lines: 2
      - file: forgecruise/models.py
        symbol: ReviewRequest
        label: 模型结构不包含 lessons 字段
        context_lines: 2
      - file: forgecruise/runners/codex.py
        symbol: build_review_prompt
        label: 独立构造无经验审查/Skeptic/PoC 提示词
        context_lines: 2
    test_refs:
      - file: tests/unit/test_specs_and_config.py
        symbol: test_reviewer_epistemic_isolation_protocol_signature
        label: 静态断言 run_review 签名零经验参数
      - file: tests/adapters/test_codex_runner.py
        symbol: test_codex_runner_coding_injects_lessons_while_review_is_epistemically_isolated
        label: 验证审查提示词不含经验内容
    deep_dives: []

  - id: step-02-readonly-worktree-snapshot
    title: 审查前后工作区只读快照断言
    summary: "`ReviewOrchestrator.execute_review` 在每次审查、Skeptic 与 PoC 生成前后调用 `snapshot_worktree_state` 计算工作树文件哈希指纹；一旦发现任何写入即抛出 `ReadOnlyReviewViolationError`。"
    why: 独立审查器只应产出结构化评判，严禁偷偷修改源码或留下未跟踪临时文件污染主功能工作树。
    active_nodes:
      - node-snapshot
    active_edges:
      - edge-firewall-snapshot
    boundary_tags:
      - readonly-review
      - tamper-guard
    code_refs:
      - file: forgecruise/workspace.py
        symbol: GitWorktreeSandbox.snapshot_worktree_state
        label: 计算工作树确定性只读指纹
        context_lines: 2
      - file: forgecruise/review.py
        symbol: ReviewOrchestrator.execute_review
        label: 全流程包裹只读快照前后比对
        context_lines: 2
    test_refs:
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_readonly_snapshot_guard_trips_circuit_breaker_on_mutating_reviewer
        label: 篡改工作树的审查器立即触发熔断
      - file: tests/unit/test_review_convergence.py
        symbol: test_sandbox_diff_between_and_worktree_snapshot_immutability
        label: 验证工作树快照不可变检测
    deep_dives: []

  - id: step-03-round0-diff-sharding
    title: Round 0 大 Diff 模块亲和确定性分片与去重合并
    summary: "当首轮 Diff 超过 `shard_diff_threshold_bytes`（默认 48 KiB）时，引擎按文件路径拆分 Diff 并按模块亲和性聚合为至多 `max_review_shards` 片并行审查，最后由 `merge_and_dedupe_shard_findings` 保留最高严重度与最丰富证据链。"
    why: 超大上下文截断会让后半段文件的缺陷漏审；确定性分片保证每个模块都能获得高质量审查覆盖且合并结果无重复噪声。
    active_nodes:
      - node-sharding
    active_edges:
      - edge-snapshot-shard
    boundary_tags:
      - deterministic-sharding
      - bounded-concurrency
    code_refs:
      - file: forgecruise/review.py
        symbol: split_unified_diff_by_file
        label: 按文件精准拆分统一 Diff（含重命名与二进制）
        context_lines: 2
      - file: forgecruise/review.py
        symbol: partition_diff_shards
        label: 按模块目录亲和性确定性分片
        context_lines: 2
      - file: forgecruise/review.py
        symbol: merge_and_dedupe_shard_findings
        label: 跨分片指纹去重并保留最强证据
        context_lines: 2
    test_refs:
      - file: tests/unit/test_review_sharding_and_verifier.py
        symbol: test_partition_diff_shards_clusters_by_module_handles_oversized_and_caps_shards
        label: 验证分片聚类与上限控制
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_sharded_round0_surfaces_early_and_late_defects_then_converges
        label: 端到端验证前后段缺陷均被检出并收敛
    deep_dives: []

  - id: step-04-skeptic-verifier
    title: 独立 Skeptic Verifier 对抗式误报证伪
    summary: "针对阻塞级发现，编排器可调度独立 Skeptic 验证器（支持切换异构模型）逐条反查代码事实依据；被证伪项降级为 `minor`（`refuted_by_verifier`），且严禁反向升级或新增发现。"
    why: 廉价地以对抗视角过滤掉“看错行号、误读前置校验”的静态幻觉，把自动修复算力留给真正存在的缺陷。
    active_nodes:
      - node-skeptic
    active_edges:
      - edge-shard-skeptic
    boundary_tags:
      - skeptic-verifier
      - no-escalation
    code_refs:
      - file: forgecruise/review.py
        symbol: ReviewOrchestrator._select_skeptic_candidates
        label: 根据策略挑选待核验阻塞发现
        context_lines: 2
      - file: forgecruise/review.py
        symbol: apply_skeptic_verdicts
        label: 确定性应用反驳降级并禁止严重度升级
        context_lines: 2
    test_refs:
      - file: tests/unit/test_review_sharding_and_verifier.py
        symbol: test_apply_skeptic_verdicts_refutes_downgrades_prevents_escalation_and_fails_safe
        label: 验证 Skeptic 降级、防升级与异常保守放行
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_skeptic_verifier_refutes_false_positive_merges_cleanly_and_records_telemetry
        label: 端到端验证误报被证伪并计入遥测
    deep_dives: []

  - id: step-05-ephemeral-poc-gate
    title: 临时沙箱 PoC 复现门控（“无复现，不阻塞”）
    summary: "开启 `poc_gate_mode` 后，控制面对命中路径与类别规则的阻塞项调用零经验 `ReviewMode.POC_GENERATION` 生成最小复现测试，并在独立分离临时工作树中执行，以真实退出码裁决真伪。"
    why: 静态推理再强也存在误判边界；只有真正在未修复代码上跑出红灯断言的缺陷才配阻塞合入，彻底终结“幻觉评审拉锯战”。
    active_nodes:
      - node-poc-gate
    active_edges:
      - edge-skeptic-poc
    boundary_tags:
      - ephemeral-poc-sandbox
      - no-repro-no-block
    code_refs:
      - file: forgecruise/review.py
        symbol: select_poc_eligible_findings
        label: 按模式、路径规则、类别与每轮上限筛选 PoC 目标
        context_lines: 2
      - file: forgecruise/review.py
        symbol: resolve_poc_test_command
        label: 确定性解析安全测试执行模板
        context_lines: 2
    test_refs:
      - file: tests/unit/test_poc_verification_gate.py
        symbol: test_select_poc_eligible_findings_respects_mode_globs_categories_and_cap
        label: 验证 PoC 筛选策略与上限
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_poc_gate_refuted_finding_downgrades_and_merges_without_autofix
        label: PoC 证伪后零修复直接合入
    deep_dives:
      - id: dive-ephemeral-poc-sandbox
        title: 临时 PoC 沙箱路径防御、符号链接逃逸拦截与无条件清理
        explanation: |
          `validate_poc_rel_test_path` 拒绝绝对路径、空字节、反斜杠、`..` 路径穿越、盘符前缀及任何触碰 `.git` 的路径。`run_ephemeral_poc_test` 在 `<state_dir>/poc-scratch/<uuid>` 下以 `--detach` 创建临时工作树，写入测试文件前逐级解析并断言无符号链接逃逸出沙箱根，在脱敏环境与禁用 Git Hook 下施加硬超时运行，并在 `finally` 块中无条件移除临时工作树与目录。
        extra_nodes:
          - id: node-poc-path-guard
            label: validate_poc_rel_test_path
            module: forgecruise/workspace.py
            group: domain-sandbox-adapters
            badge: 路径越界拦截
          - id: node-poc-scratch
            label: run_ephemeral_poc_test
            module: forgecruise/workspace.py
            group: domain-sandbox-adapters
            badge: poc-scratch/<uuid>
        extra_edges:
          - id: edge-poc-validate-path
            from: node-poc-gate
            to: node-poc-path-guard
            label: 校验相对路径与禁止 .git
            kind: guard
          - id: edge-poc-run-scratch
            from: node-poc-path-guard
            to: node-poc-scratch
            label: 隔离执行并 finally 清理
            kind: flow
        code_refs:
          - file: forgecruise/workspace.py
            symbol: validate_poc_rel_test_path
            label: 路径穿越、绝对路径与 .git 拦截
          - file: forgecruise/workspace.py
            symbol: GitWorktreeSandbox.run_ephemeral_poc_test
            label: 临时分离工作树执行、符号链接检查与无条件销毁
        test_refs:
          - file: tests/unit/test_poc_verification_gate.py
            symbol: test_validate_poc_rel_test_path_rejects_traversal_git_and_absolute
            label: 验证非法 PoC 路径全部被拒
          - file: tests/unit/test_poc_verification_gate.py
            symbol: test_run_ephemeral_poc_test_blocks_symlink_escape_and_cleans_up
            label: 验证符号链接逃逸拦截与目录回收
      - id: dive-poc-exit-matrix
        title: PoC 退出码裁决矩阵（0 / 1 / 2..5 / 124 / 127 × inconclusive 策略）
        explanation: |
          `classify_poc_execution` 严格区分真实业务失败与测试脚本自身缺陷：退出码 `0` 意味着未修复代码上测试居然绿了，确定性判为 `refuted`；退出码 `1` 且不含收集/语法/导入错误才判为 `confirmed`；退出码 `2`/`3`/`4`/`5`（pytest 收集或用法错误）、`124`（超时）与 `127`（命令缺失）统一判为 `inconclusive`。随后 `apply_poc_outcome` 结合 `poc_inconclusive_policy`（默认 `keep_blocking` 保守拦截，或 `downgrade` 严格模式降级）更新 `disposition` 与 `poc_status`。
        extra_nodes:
          - id: node-poc-classify
            label: classify_poc_execution
            module: forgecruise/review.py
            group: domain-review-isolation
            badge: 退出码矩阵
          - id: node-poc-apply
            label: apply_poc_outcome
            module: forgecruise/review.py
            group: domain-review-isolation
            badge: inconclusive 策略
        extra_edges:
          - id: edge-poc-to-classify
            from: node-poc-gate
            to: node-poc-classify
            label: 区分 0 / 1 / 2..5 / 124 / 127
            kind: guard
          - id: edge-classify-to-apply
            from: node-poc-classify
            to: node-poc-apply
            label: 映射 disposition 与严重度
            kind: flow
        code_refs:
          - file: forgecruise/review.py
            symbol: classify_poc_execution
            label: 确定性退出码与输出错误分类器
          - file: forgecruise/review.py
            symbol: apply_poc_outcome
            label: 按 poc_inconclusive_policy 落地最终处置
        test_refs:
          - file: tests/unit/test_poc_verification_gate.py
            symbol: test_classify_poc_execution_covers_refuted_confirmed_and_inconclusive
            label: 覆盖全部退出码分类矩阵
          - file: tests/unit/test_poc_verification_gate.py
            symbol: test_apply_poc_outcome_handles_all_dispositions_and_inconclusive_policies
            label: 验证 keep_blocking 与 downgrade 策略

  - id: step-06-frozen-delta-and-convergence
    title: 冻结增量复审范围与单调收敛停滞熔断
    summary: "从 Auto-Fix 第 1 轮起，`enforce_frozen_delta_scope` 仅允许阻塞结论指向 Round 0 冻结账本未解决项或本轮新增改动文件，将越界挑刺降级为 `minor`；`evaluate_convergence_progress` 则拦截停滞与乒乓震荡。"
    why: 消除“修完一个问题又在未改动老代码上提出新吹毛求疵”的无限发散循环，保障有限轮次内单调收敛或及早止损。
    active_nodes:
      - node-convergence
    active_edges:
      - edge-poc-convergence
    boundary_tags:
      - frozen-delta
      - monotonic-convergence
    code_refs:
      - file: forgecruise/review.py
        symbol: enforce_frozen_delta_scope
        label: 仅放行冻结账本项或本轮增量文件阻塞发现
        context_lines: 2
      - file: forgecruise/review.py
        symbol: evaluate_convergence_progress
        label: 监测阻塞数停滞与“修好又复现”乒乓震荡
        context_lines: 2
    test_refs:
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_frozen_delta_downgrades_out_of_scope_finding_and_converges_cleanly
        label: 越界旧文件挑刺被降级并顺利收敛
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_stagnant_or_oscillating_findings_trip_circuit_breaker_early
        label: 停滞或震荡提前触发熔断
    deep_dives:
      - id: dive-ledger-fingerprint-pingpong
        title: Issue Ledger 指纹归一化与乒乓震荡提前熔断算法
        explanation: |
          `normalize_finding_fingerprint` 综合文件路径（保留点文件前缀）、类别与归一化标题生成跨轮稳定指纹，`build_issue_ledger` 在 Round 0 结束后冻结所有初始阻塞项。后续每轮由 `enforce_frozen_delta_scope` 核对 `origin_finding_id`、指纹命中或 `delta_changed_files` 回归；同时 `evaluate_convergence_progress` 跟踪历史已解决指纹集合，一旦阻塞数连续 `max_stagnant_rounds` 轮不下降或已修项重新冒头，立刻终止徒劳重试。
        extra_nodes:
          - id: node-fingerprint
            label: normalize_finding_fingerprint
            module: forgecruise/review.py
            group: domain-review-isolation
            badge: 稳定指纹
          - id: node-ledger
            label: build_issue_ledger
            module: forgecruise/review.py
            group: domain-review-isolation
            badge: Round 0 账本
        extra_edges:
          - id: edge-conv-fp
            from: node-convergence
            to: node-fingerprint
            label: 跨轮归一化匹配
            kind: flow
          - id: edge-fp-ledger
            from: node-fingerprint
            to: node-ledger
            label: 冻结初始阻塞账本
            kind: guard
        code_refs:
          - file: forgecruise/review.py
            symbol: normalize_finding_fingerprint
            label: 跨轮稳定缺陷指纹算法
          - file: forgecruise/review.py
            symbol: build_issue_ledger
            label: 构建 Round 0 冻结缺陷账本
          - file: forgecruise/review.py
            symbol: enforce_evidence_requirement
            label: 校验阻塞发现的证据链完整性
        test_refs:
          - file: tests/unit/test_review_convergence.py
            symbol: test_normalize_finding_fingerprint_and_build_issue_ledger
            label: 验证指纹归一化与账本构建
          - file: tests/unit/test_review_convergence.py
            symbol: test_evaluate_convergence_progress_stagnation_and_oscillation
            label: 验证停滞与乒乓震荡检测

  - id: step-07-autofix-with-confirmed-poc
    title: 将已确认红灯 PoC 复现器注入有界 Auto-Fix
    summary: "当发现经 PoC 证实为真实缺陷（`poc_status: confirmed`）时，`build_coding_prompt` 自动附加有界字节裁剪的 `Confirmed Failing PoC Reproducer` 段落，驱动编码 Agent 围绕真实失败用例精准修复。"
    why: 相比模糊的自然语言评审意见，一份已被证实失败的最小复现代码与报错摘录能极大提升单轮 Auto-Fix 一次修好的成功率。
    active_nodes:
      - node-autofix
    active_edges:
      - edge-convergence-autofix
    boundary_tags:
      - confirmed-poc-injection
      - bounded-prompt
    code_refs:
      - file: forgecruise/runners/codex.py
        symbol: build_coding_prompt
        label: 将已确认 PoC 复现摘录注入 Auto-Fix 提示词
        context_lines: 2
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._execute_autofix_round
        label: 携带确认阻塞发现执行有界修复
        context_lines: 2
    test_refs:
      - file: tests/unit/test_poc_verification_gate.py
        symbol: test_build_coding_prompt_injects_confirmed_poc_and_respects_budget_and_continuation
        label: 验证已确认 PoC 注入与字节预算裁剪
      - file: tests/integration/test_workflow_lifecycle.py
        symbol: test_poc_gate_confirmed_finding_injects_reproducer_into_autofix_and_converges
        label: 端到端验证红灯 PoC 驱动 Auto-Fix 收敛
    deep_dives: []
---

# 导览 02：三层收敛审查体系与“无复现，不阻塞”临时沙箱 PoC 门控

本导览拆解 ForgeCruise 如何在零经验注入的前提下，通过“认识论防火墙 → 只读快照断言 → 大 Diff 分片 → 对抗式 Skeptic → 临时沙箱 PoC 门控 → 冻结增量与单调收敛守卫 → 红灯 PoC 驱动 Auto-Fix”七大环节，既拦截真实缺陷又消灭幻觉误报导致的审查发散。

- **宏观主干（7 步）**：贯穿 `forgecruise/ports.py`、`forgecruise/workspace.py`、`forgecruise/review.py` 与 `forgecruise/runners/codex.py`。
- **微观下钻分支（3 组）**：深入剖析 `enforce_frozen_delta_scope` 指纹账本与乒乓震荡熔断、`validate_poc_rel_test_path` + `run_ephemeral_poc_test` 临时沙箱路径与符号链接防御，以及 `classify_poc_execution` + `apply_poc_outcome` 退出码裁决矩阵。
- **关联实录轨迹**：`trace-review-convergence-poc`。
