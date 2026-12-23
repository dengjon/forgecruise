---
id: tour-03-concurrency
order: 3
title: 事件驱动并发调度器、排他规则与按分支串行化 Merge Queue
subtitle: 从 ProcessFileLock 单写者互斥、无队头阻塞线程池与 SQLite 原子认领，到资源信号量与试合并新鲜度守卫
category: concurrency
estimated_minutes: 14
entry_trigger: forgecruise run once --drain
related_trace_id: trace-concurrent-merge-queue
graph:
  nodes:
    - id: node-cli-run
      label: CLI run daemon / once --drain
      module: forgecruise/cli/main.py
      group: domain-surface
      badge: 调度入口
    - id: node-flock
      label: ProcessFileLock
      module: forgecruise/scheduler.py
      group: domain-control-plane
      badge: OS flock
    - id: node-scheduler
      label: ConcurrentScheduler
      module: forgecruise/scheduler.py
      group: domain-control-plane
      badge: 持久化线程池
    - id: node-sqlite-claim
      label: claim_and_create_run
      module: forgecruise/store.py
      group: domain-control-plane
      badge: BEGIN IMMEDIATE
    - id: node-exclusivity
      label: WorkflowEngine 排他调度
      module: forgecruise/engine.py
      group: domain-control-plane
      badge: Promotion + 路径重叠
    - id: node-semaphores
      label: verify / agent 信号量
      module: forgecruise/workspace.py
      group: domain-sandbox-adapters
      badge: 并发限流
    - id: node-merge-queue
      label: Merge Queue & 试合并复验
      module: forgecruise/engine.py
      group: domain-control-plane
      badge: 按分支串行
  edges:
    - id: edge-cli-flock
      from: node-cli-run
      to: node-flock
      label: 抢占单项目互斥锁
      kind: guard
    - id: edge-flock-sched
      from: node-flock
      to: node-scheduler
      label: 启动事件驱动主循环
      kind: flow
    - id: edge-sched-claim
      from: node-scheduler
      to: node-sqlite-claim
      label: 原子排重认领槽位
      kind: guard
    - id: edge-claim-excl
      from: node-sqlite-claim
      to: node-exclusivity
      label: 校验 Promotion 与路径重叠
      kind: guard
    - id: edge-excl-sem
      from: node-exclusivity
      to: node-semaphores
      label: 受限并行编码/审查/验证
      kind: flow
    - id: edge-sem-merge
      from: node-semaphores
      to: node-merge-queue
      label: 串行合入与试合并复验
      kind: merge
    - id: edge-merge-wakeup
      from: node-merge-queue
      to: node-scheduler
      label: 完成后唤醒补位与解锁下游
      kind: projection
steps:
  - id: step-01-cli-entry
    title: "CLI 入口统一收敛 `run daemon` 与 `run once --drain`"
    summary: "`cmd_run_daemon` 与 `cmd_run_once --drain`（未指定 `--spec` 时，并发槽位数由配置 `max_concurrent_runs` 驱动）共享同一套锁、共享 `GitRepoLocks`、资源信号量与事件驱动调度器，消除单次排空与守护模式的行为割裂。"
    why: "无论是 CI/脚本触发的一波流 `--drain`，还是长期驻留的 `daemon`，都应遵守一致的并发、信号停机与合并队列语义。"
    active_nodes:
      - node-cli-run
    active_edges:
      - edge-cli-flock
    boundary_tags:
      - cli-surface
      - unified-scheduler
    code_refs:
      - file: forgecruise/cli/main.py
        symbol: cmd_run_daemon
        label: 守护进程模式挂载信号处理与调度器
        context_lines: 2
      - file: forgecruise/cli/main.py
        symbol: cmd_run_once
        label: 单次与 --drain 排空模式入口
        context_lines: 2
    test_refs:
      - file: tests/integration/test_cli.py
        symbol: test_cli_run_once_drain_executes_multi_wave_parallel_and_dependent_dag
        label: 验证 --drain 多波次并行与依赖推进
      - file: tests/integration/test_cli.py
        symbol: test_cli_build_engine_wires_shared_locks_and_semaphores
        label: 验证 CLI 正确装配共享锁与信号量
    deep_dives: []

  - id: step-02-process-file-lock
    title: "`ProcessFileLock` 守护单项目单写者互斥"
    summary: "编排进程启动时先通过 `ProcessFileLock.acquire()` 非阻塞获取项目状态目录下的 OS 文件锁并写入 JSON 持有者元数据，阻止两个终端同时对同一项目运行 `run once` 或 `run daemon`。"
    why: "本地编排采用单写者设计；操作系统级 `flock` 在进程异常崩溃时由内核自动回收，比自研租约心跳更简单可靠。"
    active_nodes:
      - node-flock
    active_edges:
      - edge-cli-flock
      - edge-flock-sched
    boundary_tags:
      - single-writer
      - os-flock
    code_refs:
      - file: forgecruise/scheduler.py
        symbol: ProcessFileLock.acquire
        label: 非阻塞 LOCK_EX | LOCK_NB 抢锁并写入 PID 元数据
        context_lines: 2
      - file: forgecruise/scheduler.py
        symbol: ProcessFileLock.release
        label: 解锁并关闭 FD，刻意不删除 inode
        context_lines: 2
    test_refs:
      - file: tests/integration/test_cli.py
        symbol: test_cli_process_file_lock_blocks_concurrent_run_once_and_daemon
        label: 验证并发 CLI 进程被互斥拦截
    deep_dives:
      - id: dive-flock-no-unlink
        title: "为什么 `ProcessFileLock` 释放时绝不 `unlink` 锁文件？"
        explanation: |
          在 POSIX 语义下，`fcntl.flock` 绑定的是底层打开文件描述与 inode，而非目录项路径名。如果进程 A 释放锁前调用 `os.unlink(lock_path)`，正等待或刚打开旧 inode 的进程 B 会拿到旧 inode 的锁，而新启动的进程 C 会 `O_CREAT` 出全新 inode 并同时成功加锁，造成双写竞态。因此 `ProcessFileLock.release()` 只执行 `flock(LOCK_UN)` 与 `os.close(fd)`，永久保留锁文件 inode，彻底杜绝 unlink race。
        extra_nodes:
          - id: node-flock-holder
            label: _read_holder_details
            module: forgecruise/scheduler.py
            group: domain-control-plane
            badge: 冲突诊断元数据
        extra_edges:
          - id: edge-flock-meta
            from: node-flock
            to: node-flock-holder
            label: 冲突时读取持有者 PID/Mode
            kind: guard
        code_refs:
          - file: forgecruise/scheduler.py
            symbol: ProcessFileLock
            label: 不删除 inode 的单写者文件锁实现
          - file: forgecruise/scheduler.py
            symbol: ProcessFileLock._read_holder_details
            label: 抢锁失败时回读现有进程 PID 与启动时间
        test_refs:
          - file: tests/integration/test_concurrent_scheduler.py
            symbol: test_process_file_lock_enforces_exclusivity_and_preserves_inode
            label: 验证互斥性与释放前后 inode 编号不变

  - id: step-03-event-driven-pool
    title: "`ConcurrentScheduler` 事件驱动线程池与即时补位"
    summary: "`ConcurrentScheduler.run_forever` 维护常驻 `ThreadPoolExecutor` 与非阻塞 `_WakeupPipe`；任意工作线程完成任务后立即通过管道唤醒主循环收割结果并填充空闲槽位，彻底消灭波次队头阻塞。"
    why: "传统 `wait(ALL_COMPLETED)` 会让一个慢任务卡死所有已空闲槽位；事件驱动唤醒让快任务刚合入就能立刻解锁下游依赖并启动新 Spec。"
    active_nodes:
      - node-scheduler
    active_edges:
      - edge-flock-sched
      - edge-merge-wakeup
    boundary_tags:
      - zero-hol-blocking
      - async-signal-safe
    code_refs:
      - file: forgecruise/scheduler.py
        symbol: ConcurrentScheduler.run_forever
        label: 事件驱动主调度与即时补位循环
        context_lines: 2
      - file: forgecruise/scheduler.py
        symbol: _WakeupPipe
        label: 线程安全且信号安全的非阻塞唤醒管道
        context_lines: 2
      - file: forgecruise/scheduler.py
        symbol: ConcurrentScheduler._reap_completed
        label: 收割已完成 Future 并触发异常兜底
        context_lines: 2
    test_refs:
      - file: tests/integration/test_concurrent_scheduler.py
        symbol: test_concurrent_scheduler_eliminates_head_of_line_blocking
        label: 验证快任务完成立刻补位无队头阻塞
      - file: tests/integration/test_concurrent_scheduler.py
        symbol: test_concurrent_scheduler_deduplicates_deferred_events
        label: 验证路径重叠延迟事件去重
    deep_dives:
      - id: dive-graceful-shutdown-and-crash
        title: "两阶段优雅停机（`shutdown_grace_sec`）、协作停机点与工作线程崩溃兜底"
        explanation: |
          首次收到 `SIGINT`/`SIGTERM` 时，信号处理器以无锁方式写入 `_WakeupPipe.notify_from_signal()` 并置位软停机：调度器停止派发新任务，协作式 `stop_event` 在 Auto-Fix 与超时续跑前安全折返，同时 `_drain_gracefully` 给予在飞任务最多 `shutdown_grace_sec` 宽限时间收尾；二次信号触发硬停机。若任何工作线程抛出未捕获异常，`_handle_worker_crash` 会把对应 Run 降级为 `needs_human`（`circuit_breaker_tripped`）并释放并发槽位，绝不拖垮整个守护进程。
        extra_nodes:
          - id: node-drain-shutdown
            label: _drain_gracefully
            module: forgecruise/scheduler.py
            group: domain-control-plane
            badge: 两阶段优雅停机
          - id: node-crash-guard
            label: _handle_worker_crash
            module: forgecruise/scheduler.py
            group: domain-control-plane
            badge: 崩溃降级兜底
        extra_edges:
          - id: edge-sched-drain
            from: node-scheduler
            to: node-drain-shutdown
            label: 停新单并等待在飞收尾
            kind: guard
          - id: edge-sched-crash
            from: node-scheduler
            to: node-crash-guard
            label: 异常降级 needs_human 并释放槽位
            kind: guard
        code_refs:
          - file: forgecruise/scheduler.py
            symbol: ConcurrentScheduler._drain_gracefully
            label: 软停机宽限等待与未完结中断统计
          - file: forgecruise/scheduler.py
            symbol: ConcurrentScheduler._handle_worker_crash
            label: 工作线程异常降级为 needs_human
          - file: forgecruise/scheduler.py
            symbol: ConcurrentScheduler.request_stop
            label: 无锁软/硬两阶段停机触发
        test_refs:
          - file: tests/integration/test_concurrent_scheduler.py
            symbol: test_concurrent_scheduler_graceful_shutdown_finishes_in_flight_and_skips_queued
            label: 验证优雅停机完成在飞任务并跳过排队任务
          - file: tests/integration/test_concurrent_scheduler.py
            symbol: test_concurrent_scheduler_worker_crash_fails_safe_and_frees_slot
            label: 验证工作线程崩溃安全降级并释放槽位
          - file: tests/integration/test_concurrent_execution.py
            symbol: test_stop_event_halts_before_autofix_round_without_new_agent_turn
            label: 验证协作停机点阻止新一轮 Auto-Fix

  - id: step-04-atomic-sqlite-claim
    title: "SQLite `BEGIN IMMEDIATE` 原子认领防重复派发"
    summary: "`RuntimeStore.claim_and_create_run` 在 `BEGIN IMMEDIATE` 写事务内检查同一 `spec_id` 是否已存在活跃瞬态 Run，确认空闲后原子插入新 `runs` 记录并返回，否则返回 `None`。"
    why: 即使多个调度触发源并发竞争同一 Spec，数据库事务级排他锁也能保证至多只有一个 Run 成功占位。
    active_nodes:
      - node-sqlite-claim
    active_edges:
      - edge-sched-claim
    boundary_tags:
      - sqlite-wal
      - atomic-claim
    code_refs:
      - file: forgecruise/store.py
        symbol: RuntimeStore.claim_and_create_run
        label: BEGIN IMMEDIATE 原子检查并创建 Run
        context_lines: 2
      - file: forgecruise/engine.py
        symbol: WorkflowEngine.claim_spec_run
        label: 结合阶段解析与 SQLite 原子占位
        context_lines: 2
    test_refs:
      - file: tests/unit/test_concurrency_primitives.py
        symbol: test_claim_and_create_run_concurrent_barrier_contention
        label: 多线程 Barrier 压测下确保仅 1 线程成功认领
    deep_dives: []

  - id: step-05-exclusivity-scheduling
    title: "Promotion 双向排他与 `path_overlap_policy` 路径重叠保护"
    summary: "`select_dispatchable_specs` 在派发前检查两道排他约束：其一是针对同一集成分支的 Promotion 与子 Spec 双向互斥；其二是当 `path_overlap_policy: defer` 时，通过 `paths_may_overlap` 暂缓与在飞 Spec 路径规则相交的新任务并去重发出 `scheduler.deferred`。"
    why: 提前避开明显会互相踩踏同一目录的并行编码任务，大幅降低后续合入冲突与返工成本。
    active_nodes:
      - node-exclusivity
    active_edges:
      - edge-claim-excl
    boundary_tags:
      - path-overlap-defer
      - promotion-exclusivity
    code_refs:
      - file: forgecruise/engine.py
        symbol: WorkflowEngine.has_branch_promotion_conflict
        label: 集成分支子任务与 Promotion 双向排他校验
        context_lines: 2
      - file: forgecruise/engine.py
        symbol: WorkflowEngine.find_path_overlap_conflict
        label: 检索与在飞任务存在路径重叠的冲突项
        context_lines: 2
      - file: forgecruise/workspace.py
        symbol: paths_may_overlap
        label: 确定性判定两组 glob/前缀规则是否可能相交
        context_lines: 2
    test_refs:
      - file: tests/integration/test_concurrent_execution.py
        symbol: test_path_overlap_policy_defer_vs_allow_and_explicit_bypass
        label: 验证 defer/allow 路径重叠调度策略
      - file: tests/integration/test_concurrent_execution.py
        symbol: test_bidirectional_promotion_branch_exclusivity
        label: 验证 Promotion 与子 Spec 双向排他
      - file: tests/unit/test_concurrency_primitives.py
        symbol: test_paths_may_overlap_matrix
        label: 验证路径规则相交判定矩阵
    deep_dives: []

  - id: step-06-resource-semaphores
    title: "资源信号量限流（`verify_semaphore` 与 `agent_call_semaphore`）"
    summary: "并发执行期间，测试验证由 `verify_semaphore` 限制同时跑 `verify_cmd` 的槽位数，审查分片、Skeptic 与 PoC 等 Agent 调用由 `agent_call_semaphore` 统一限流。"
    why: 将“在飞 Spec 数”与“重型测试/LLM 并发度”解耦，防止并行工作树把本机 CPU、内存或上游模型速率打爆。
    active_nodes:
      - node-semaphores
    active_edges:
      - edge-excl-sem
    boundary_tags:
      - bounded-verify
      - bounded-agent-calls
    code_refs:
      - file: forgecruise/workspace.py
        symbol: GitWorktreeSandbox.run_verify
        label: 通过 verify_semaphore 限制测试并发度
        context_lines: 2
      - file: forgecruise/review.py
        symbol: ReviewOrchestrator._invoke_review
        label: 通过 agent_call_semaphore 限制审查/Skeptic/PoC 并发
        context_lines: 2
    test_refs:
      - file: tests/integration/test_concurrent_execution.py
        symbol: test_resource_semaphores_bound_verify_and_agent_concurrency
        label: 验证 verify 与 agent 并发严格不超过信号量上限
      - file: tests/unit/test_concurrency_primitives.py
        symbol: test_review_orchestrator_agent_call_semaphore_bounds_sharded_skeptic_and_poc
        label: 验证分片/Skeptic/PoC 全部受同一信号量约束
    deep_dives: []

  - id: step-07-merge-queue-and-freshness
    title: "按目标分支串行化 Merge Queue 与 `trial_merge_verify` 新鲜度守卫"
    summary: "多个指向同一目标分支的 Spec 并行通过编码与审查后，在合入前统一进入 `GitRepoLocks.merge_branch(target_branch)` 队列；若主干在编码期间已推进，`trial_merge_verify` 会在临时试合并树上重跑 `verify_cmd` 捕获跨 Spec 语义冲突。"
    why: 两个独立 Spec 各自测试全绿、甚至无文本冲突，合在一起仍可能破坏语义（如接口签名变动）；串行合入加试合并复验把语义回归拦在主干门外。
    active_nodes:
      - node-merge-queue
    active_edges:
      - edge-sem-merge
      - edge-merge-wakeup
    boundary_tags:
      - per-branch-merge-queue
      - trial-merge-verify
    code_refs:
      - file: forgecruise/workspace.py
        symbol: GitRepoLocks.merge_branch
        label: 按目标分支隔离的可重入合并队列锁
        context_lines: 2
      - file: forgecruise/workspace.py
        symbol: GitWorktreeSandbox.run_verify_with_trial_merge
        label: 无污染试合并最新目标分支并执行验证命令
        context_lines: 2
      - file: forgecruise/engine.py
        symbol: WorkflowEngine._complete_merge
        label: 合入前新鲜度检查、冲突降级与原子归档
        context_lines: 2
    test_refs:
      - file: tests/integration/test_concurrent_execution.py
        symbol: test_two_independent_specs_execute_concurrently_and_merge_same_branch
        label: 两独立 Spec 并行执行并串行安全合入同分支
      - file: tests/integration/test_concurrent_execution.py
        symbol: test_cross_spec_semantic_conflict_caught_by_trial_merge_verify_and_autofixed
        label: 试合并复验捕获跨 Spec 语义冲突并自动修复
    deep_dives:
      - id: dive-lock-ordering-and-atomic-spec-io
        title: "全局锁序、`-c gc.auto=0` 与 `FilesystemSpecStore` 原子写替换"
        explanation: |
          为了在多线程共享同一 `.git` 对象库与磁盘目录时彻底消除死锁与半写入，控制面强制四级全局锁序：`merge_branch(target_branch) -> git_admin() -> spec_store -> runtime_store`。所有 Git 命令注入 `-c gc.auto=0` 避免后台 `git gc` 与并发 `worktree add`/`update-ref` 争抢包锁；`FilesystemSpecStore` 内部以 `RLock` 串行化读写，并通过同目录临时文件 + `os.replace` 保证 `spec.md` 写入与归档对外部读进程永远原子可见。
        extra_nodes:
          - id: node-repo-locks
            label: GitRepoLocks
            module: forgecruise/workspace.py
            group: domain-sandbox-adapters
            badge: 全局锁序
          - id: node-spec-atomic-io
            label: FilesystemSpecStore.save_spec
            module: forgecruise/specs.py
            group: domain-surface
            badge: RLock + os.replace
        extra_edges:
          - id: edge-merge-to-locks
            from: node-merge-queue
            to: node-repo-locks
            label: merge_branch -> git_admin
            kind: guard
          - id: edge-locks-to-spec-io
            from: node-repo-locks
            to: node-spec-atomic-io
            label: -> spec_store 原子落盘
            kind: guard
        code_refs:
          - file: forgecruise/workspace.py
            symbol: GitRepoLocks
            label: 两级可重入锁注册表与全局锁序规范
          - file: forgecruise/specs.py
            symbol: FilesystemSpecStore.save_spec
            label: 持锁临时文件写入与 os.replace 原子替换
          - file: forgecruise/repos.py
            symbol: RepoManager._run_git
            label: 托管仓库同步同样强制 -c gc.auto=0 与禁用 Hooks
        test_refs:
          - file: tests/unit/test_concurrency_primitives.py
            symbol: test_git_repo_locks_isolation_serialization_and_reentrancy
            label: 验证不同分支并行、同分支串行与可重入性
          - file: tests/unit/test_concurrency_primitives.py
            symbol: test_filesystem_spec_store_concurrent_archive_list_sync_and_restore
            label: 并发归档/列举/恢复下零半写入损坏
          - file: tests/unit/test_concurrency_primitives.py
            symbol: test_repo_manager_uses_gc_auto_0_and_git_admin_lock
            label: 验证 RepoManager 遵循 gc.auto=0 与 git_admin 锁
---

# 导览 03：事件驱动并发调度器、排他规则与按分支串行化 Merge Queue

本导览完整展示 ForgeCruise 如何在单机多线程环境下实现高吞吐并行交付，同时守住单写者一致性、零死锁与主干语义新鲜度。

- **宏观主干（7 步）**：从 CLI 入口与 `ProcessFileLock` 互斥开始，穿过 `ConcurrentScheduler` 事件驱动线程池、`claim_and_create_run` 原子占位、Promotion 与路径重叠排他校验、双信号量资源限流，最终汇入按分支串行化的 Merge Queue 与 `trial_merge_verify` 试合并复验。
- **微观下钻分支（3 组）**：深入解释 `ProcessFileLock` 释放不 `unlink` 的 POSIX inode 原理、四级全局锁序 + `-c gc.auto=0` + `os.replace` 原子契约存储，以及两阶段优雅停机与工作线程崩溃自愈机制。
- **关联实录轨迹**：`trace-concurrent-merge-queue`。
