---
id: tour-06-console-harness-orca
order: 6
title: 只读工程控制台、Harness 诊断自演进与可选 Orca ADE 集成
subtitle: 从跨进程 WAL/SSE 实时投影、OpenAPI 类型闭环与三视图只读台，到遥测聚类、经验隔离注入与 Orca 混合/原子原语集成
category: observability
estimated_minutes: 13
entry_trigger: forgecruise serve --demo-workspace
related_trace_id: trace-human-gates
graph:
  nodes:
    - id: node-wal-events
      label: SQLite WAL events
      module: forgecruise/store.py
      group: domain-control-plane
      badge: 单调事件账本
    - id: node-fastapi
      label: FastAPI 只读 API & SSE
      module: forgecruise/api/app.py
      group: domain-observability-harness
      badge: 100% GET + SSE
    - id: node-openapi
      label: OpenAPI -> schema.d.ts
      module: web/src/api/client.ts
      group: domain-observability-harness
      badge: 确定性类型契约
    - id: node-react-views
      label: Specs / Runs / Harness
      module: web/src/App.tsx
      group: domain-observability-harness
      badge: 三视图只读台
    - id: node-harness
      label: Telemetry & Diagnostics
      module: forgecruise/harness/diagnostics.py
      group: domain-observability-harness
      badge: 只读建议顾问
    - id: node-lessons-store
      label: Lessons Store & Injector
      module: forgecruise/harness/lessons.py
      group: domain-review-isolation
      badge: 三态单向注入
    - id: node-orca
      label: Orca ADE & 原子 CLI 原语
      module: forgecruise/ade/orca.py
      group: domain-sandbox-adapters
      badge: 可选扩展
  edges:
    - id: edge-wal-api
      from: node-wal-events
      to: node-fastapi
      label: 跨进程增量游标轮询与队列唤醒
      kind: projection
    - id: edge-api-openapi
      from: node-fastapi
      to: node-openapi
      label: 导出唯一类型化契约
      kind: projection
    - id: edge-openapi-views
      from: node-openapi
      to: node-react-views
      label: EventSource 实时刷新三视图
      kind: projection
    - id: edge-wal-harness
      from: node-wal-events
      to: node-harness
      label: 聚合分位数与失败聚类
      kind: projection
    - id: edge-harness-lessons
      from: node-harness
      to: node-lessons-store
      label: 人工策展提炼并激活经验
      kind: isolation
    - id: edge-orca-wal
      from: node-orca
      to: node-wal-events
      label: 后台 Worktree/Chat 与原子 --json 原语
      kind: flow
steps:
  - id: step-01-wal-event-ledger
    title: "跨进程 CLI 写操作落盘 SQLite WAL `events` 账本"
    summary: "所有 CLI 状态变更与编排状态跃迁均经 `RuntimeStore.append_event` 写入 SQLite WAL 的单调自增 `events` 表，并同时通知进程内订阅者，实现单一写入口与高并发只读观测的解耦。"
    why: "即使 `forgecruise run daemon` 与 `forgecruise serve` 运行在两个独立 OS 进程中，也不需要额外引入 Redis、RabbitMQ 等外部中间件。"
    active_nodes:
      - node-wal-events
    active_edges:
      - edge-wal-api
    boundary_tags:
      - single-mutation-surface
      - sqlite-wal
    code_refs:
      - file: forgecruise/store.py
        symbol: RuntimeStore.append_event
        label: 写入单调事件账本并唤醒进程内监听者
        context_lines: 2
      - file: forgecruise/store.py
        symbol: RuntimeStore.list_events
        label: 按 since_id 游标增量拉取新事件
        context_lines: 2
    test_refs:
      - file: tests/unit/test_specs_and_config.py
        symbol: test_sqlite_wal_store_persistence_and_sse_broker
        label: 验证 WAL 持久化与事件广播器
    deep_dives: []

  - id: step-02-readonly-fastapi-sse
    title: "100% 只读 FastAPI `/api/*` 与 `/api/events` SSE 增量推送"
    summary: "`create_app` 与 `create_workspace_app` 仅注册 `GET` 查询路由与 `/api/events` SSE 流端点，禁止暴露任何 `POST`/`PUT`/`PATCH`/`DELETE` 写接口，并结合多项目聚合与 `fc/state` 远端失败投影输出高信噪比视图。"
    why: 消除 Web 表单与本地 Git 契约之间的双写分叉，免去本地部署登录态与 CSRF 负担，所有人工决策统一通过复制精确 CLI 命令回到终端或原生 PR 执行。
    active_nodes:
      - node-fastapi
    active_edges:
      - edge-wal-api
      - edge-api-openapi
    boundary_tags:
      - readonly-api
      - sse-cursor
    code_refs:
      - file: forgecruise/api/app.py
        symbol: create_app
        label: 单仓只读 FastAPI 路由与 SSE 装配工厂
        context_lines: 2
      - file: forgecruise/api/app.py
        symbol: create_workspace_app
        label: 多项目聚合只读 API 与跨项目事件中心
        context_lines: 2
    test_refs:
      - file: tests/integration/test_api_and_sse.py
        symbol: test_openapi_schema_registers_zero_mutation_routes
        label: 断言 OpenAPI 注册零写操作路由
      - file: tests/integration/test_api_and_sse.py
        symbol: test_read_only_api_endpoints_sse_streaming_and_static_spa
        label: 验证只读端点、SSE 推送与静态 SPA 托管
    deep_dives:
      - id: dive-hybrid-sse-fanout
        title: "零外部消息队列的跨进程 WAL + `asyncio.Queue` 混合 SSE 扇出机制"
        explanation: |
          单仓模式下，`RuntimeStore.subscribe` 为同进程事件提供即时的异步队列唤醒，同时 `/api/events` 结合 `since_id` 游标周期性读取 SQLite WAL 中的新行以捕获独立 CLI 进程产生的变更。多项目模式下，`create_workspace_app` 内置事件聚合中心只读扫描各项目 WAL 账本与 `fc/state` 信封指纹变化，合并为统一单调事件流向前端推送，零外部 Broker 即可支持全团队实时观测。
        extra_nodes:
          - id: node-store-subscribe
            label: RuntimeStore.subscribe
            module: forgecruise/store.py
            group: domain-control-plane
            badge: asyncio.Queue 扇出
          - id: node-use-live-events
            label: useLiveEvents
            module: web/src/api/client.ts
            group: domain-observability-harness
            badge: 前端防抖订阅
        extra_edges:
          - id: edge-wal-sub
            from: node-wal-events
            to: node-store-subscribe
            label: 同进程实时推入队列
            kind: projection
          - id: edge-api-hook
            from: node-fastapi
            to: node-use-live-events
            label: EventSource 自动重连与作用域防抖
            kind: projection
        code_refs:
          - file: forgecruise/store.py
            symbol: RuntimeStore.subscribe
            label: 线程安全注册异步事件订阅者
          - file: web/src/api/client.ts
            symbol: useLiveEvents
            label: 浏览器端 EventSource 订阅与防抖刷新 Hook
        test_refs:
          - file: tests/integration/test_api_and_sse.py
            symbol: test_workspace_read_only_api_filters_remote_handoff_and_aggregated_sse
            label: 验证多项目聚合 SSE 与远端交接事件推送

  - id: step-03-openapi-type-sync
    title: "确定性 OpenAPI 契约导出与 `schema.d.ts` 零漂移校验"
    summary: "后端 Pydantic 模型经 FastAPI OpenAPI 确定性生成 `web/src/api/schema.d.ts`，`web/src/api/client.ts` 基于生成类型封装全部只读 `GET` 调用，并由 CI 卫生测试逐字节比对防止前后端字段漂移。"
    why: 以 Python 领域模型作为前后端接口唯一真源，杜绝手工维护双份 TypeScript 类型定义带来的静默错位。
    active_nodes:
      - node-openapi
    active_edges:
      - edge-api-openapi
      - edge-openapi-views
    boundary_tags:
      - openapi-codegen
      - zero-drift-ci
    code_refs:
      - file: web/src/api/client.ts
        symbol: apiClient
        label: 基于生成类型的纯只读 HTTP GET 客户端
        context_lines: 2
      - file: forgecruise/models.py
        symbol: OverviewResponse
        label: 后端顶层概览 Pydantic 响应模型
        context_lines: 2
    test_refs:
      - file: tests/hygiene/test_repo_hygiene.py
        symbol: test_openapi_schema_matches_generated_typescript_definitions
        label: CI 逐字节校验 OpenAPI 与 schema.d.ts 同步
    deep_dives: []

  - id: step-04-three-view-react-console
    title: "三视图精密只读 React 工程控制台（`Specs` / `Runs` / `Harness`）"
    summary: "`App.tsx` 协调顶层项目/Owner 筛选与 URL 状态双向同步，严格收敛于 `SpecsView`（三分区与 `Needs You` 恢复横幅）、`RunsView`（轮次收敛差分与阶段延迟瀑布流）与 `HarnessView`（遥测与经验目录）三大精密视图。"
    why: 拒绝臃肿的 CRUD 管理后台；每个像素都服务于观察自主闭环状态、定位收敛瓶颈与复制精确 CLI 恢复指令。
    active_nodes:
      - node-react-views
    active_edges:
      - edge-openapi-views
    boundary_tags:
      - three-view-console
      - url-shareable
    code_refs:
      - file: web/src/App.tsx
        symbol: App
        label: 三视图壳层、项目/负责人筛选与 SSE 刷新协调
        context_lines: 2
      - file: web/src/views/RunsView.tsx
        symbol: RunsView
        label: 实时运行监控、轮次收敛分组与延迟瀑布流视图
        context_lines: 2
      - file: web/src/utils/convergence.ts
        symbol: annotateFindingsConvergence
        label: 跨轮计算 fixed / recurred / escalated 收敛差分
        context_lines: 2
      - file: web/src/utils/urlState.ts
        symbol: parseUrlState
        label: 控制台筛选与视图状态 URL 无损编解码
        context_lines: 2
    test_refs:
      - file: tests/integration/test_api_and_sse.py
        symbol: test_api_overview_routing_fields_and_owner_query_filters
        label: 验证项目与 Owner 查询筛选接口
    deep_dives: []

  - id: step-05-harness-telemetry-advisor
    title: Harness 遥测分位数、失败聚类与只读改进建议顾问
    summary: "`compute_telemetry` 与 `cluster_failures` 纯只读聚合一次审查通过率、误报过滤率、阶段 P50/P95 延迟与高频失败簇，`generate_suggestions` 输出附带证据与可复制 CLI 命令的只读建议，绝不后台自动修改配置或发 PR。"
    why: 把长期运行的工程痛点量化为高信噪比只读诊断报告，既帮助团队持续提效，又避免自修改控制面引发反馈震荡。
    active_nodes:
      - node-harness
    active_edges:
      - edge-wal-harness
      - edge-harness-lessons
    boundary_tags:
      - readonly-advisor
      - telemetry-percentiles
    code_refs:
      - file: forgecruise/harness/telemetry.py
        symbol: compute_telemetry
        label: 聚合吞吐、一次通过率、误报过滤率与阶段 P50/P95
        context_lines: 2
      - file: forgecruise/harness/diagnostics.py
        symbol: cluster_failures
        label: 按门控类型与审查类别确定性聚类高频异常
        context_lines: 2
      - file: forgecruise/harness/diagnostics.py
        symbol: generate_suggestions
        label: 生成附带精确 CLI 指令的只读改进建议
        context_lines: 2
      - file: web/src/views/HarnessView.tsx
        symbol: HarnessView
        label: 前端 Harness 遥测仪表、建议卡片与经验目录
        context_lines: 2
    test_refs:
      - file: tests/unit/test_harness_and_lessons.py
        symbol: test_harness_telemetry_clustering_and_suggestions
        label: 验证遥测计算、聚类与只读建议生成
      - file: tests/unit/test_harness_and_lessons.py
        symbol: test_harness_telemetry_refuted_count_and_false_positive_filter_rate
        label: 验证误报证伪计数与过滤率口径
    deep_dives: []

  - id: step-06-lessons-lifecycle-and-isolation
    title: "Git 版本化 `specs/lessons/*.yaml` 三态生命周期与单向编码注入"
    summary: "工程师通过 `lesson distill` 从历史 Auto-Fix 提炼 `candidate` 草案，经人工审校后 `lesson activate` 转为 `active` 生效，过时后 `lesson archive` 退役；运行期仅激活经验单向注入 Coding/Auto-Fix，审查步骤恒记录 `lessons_injected: []`。"
    why: 让团队经验像代码一样接受 Git 版本管理与 Code Review，同时确保审查器保持独立认知盲区免疫。
    active_nodes:
      - node-lessons-store
    active_edges:
      - edge-harness-lessons
    boundary_tags:
      - git-versioned-lessons
      - epistemic-isolation
    code_refs:
      - file: forgecruise/harness/lessons.py
        symbol: FilesystemLessonStore.distill_from_run
        label: 从 Auto-Fix 运行记录提炼 candidate 经验草案
        context_lines: 2
      - file: forgecruise/harness/lessons.py
        symbol: FilesystemLessonStore.set_status
        label: 推进 candidate -> active -> archived 三态流转
        context_lines: 2
    test_refs:
      - file: tests/unit/test_harness_and_lessons.py
        symbol: test_lesson_injector_filters_active_and_preserves_reviewer_isolation
        label: 验证仅 active 经验注入编码且严禁流向审查
    deep_dives:
      - id: dive-lesson-matching-and-epistemic-assertion
        title: "`LessonInjector` 路径/类型匹配语义与审查零经验运行期断言"
        explanation: |
          `LessonInjector.select_for_coding(spec, lessons)` 仅扫描 `status == LessonStatus.ACTIVE` 的记录，要求 `spec.kind` 命中 `applies_to_kinds`；若经验声明了 `path_globs`，则与契约 `allowed_paths` 做规则相交匹配，避免将无关子系统教训塞入提示词噪声。在架构与集成测试层面，每次 `StepKind.REVIEW` 时间线步骤均显式持久化 `lessons_injected: []`，并在提取器的四条 Golden Traces 校验中作为硬性不变量持续守护。
        extra_nodes:
          - id: node-injector-match
            label: LessonInjector.select_for_coding
            module: forgecruise/harness/lessons.py
            group: domain-review-isolation
            badge: kind + path_globs
        extra_edges:
          - id: edge-lessons-injector
            from: node-lessons-store
            to: node-injector-match
            label: 仅向 run_coding 单向注入
            kind: isolation
        code_refs:
          - file: forgecruise/harness/lessons.py
            symbol: LessonInjector.select_for_coding
            label: 激活态过滤、任务类型与路径规则匹配逻辑
          - file: forgecruise/runners/mock.py
            symbol: MockRunner.run_review
            label: 零经验协议实现的离线审查参考实现
        test_refs:
          - file: tests/unit/test_specs_and_config.py
            symbol: test_reviewer_epistemic_isolation_protocol_signature
            label: 协议签名级断言 run_review 不接收任何经验参数
          - file: tests/adapters/test_antigravity_runner.py
            symbol: test_antigravity_runner_coding_and_epistemically_isolated_review
            label: 验证编码注入经验且独立审查零经验隔离

  - id: step-07-orca-ade-and-atomic-primitives
    title: "可选 Orca ADE 混合后端与 ADE 无关原子 `--json` CLI 原语"
    summary: "在保持零外部 ADE 硬依赖的同时，ForgeCruise 提供两套可选接入：方式 A 通过 `OrcaWorktreeSandbox` + `OrcaAgentRunner` 将编码工作树与对话无缝投影至 Orca（审查默认保持无头隔离）；方式 B 暴露 `spec claim`、`check paths`、`verify`、`review`、`pr handoff` 与 `run precheck` 原子 `--json` 原语供任意 ADE 调用。"
    why: 让习惯在交互式 ADE 中协作的工程师直接接管现场工作树与会话，同时绝不牺牲 Python 控制面的路径边界、环境清洗与独立审查纪律。
    active_nodes:
      - node-orca
    active_edges:
      - edge-orca-wal
    boundary_tags:
      - optional-ade
      - atomic-json-primitives
    code_refs:
      - file: forgecruise/ade/orca.py
        symbol: OrcaWorktreeSandbox.prepare_worktree
        label: 后台零抢焦点创建受 Orca 追踪的隔离工作树
        context_lines: 2
      - file: forgecruise/ade/orca.py
        symbol: OrcaAgentRunner.run_coding
        label: 在连续 Orca Chat 会话中执行编码与 Auto-Fix
        context_lines: 2
      - file: forgecruise/cli/main.py
        symbol: cmd_run_precheck
        label: 零 Token 无副作用就绪探测（0=有待办，1=空闲）
        context_lines: 2
    test_refs:
      - file: tests/adapters/test_orca_ade.py
        symbol: test_workflow_engine_hybrid_orca_coding_with_headless_review_runner
        label: 验证 Orca 编码 + 无头独立审查混合装配
      - file: tests/integration/test_cli.py
        symbol: test_cli_atomic_primitives_and_run_precheck_end_to_end
        label: 端到端验证全部原子 --json 原语与 run precheck
    deep_dives:
      - id: dive-orca-linux-guard-and-atomic-cli
        title: "Linux 安全二进制解析（规避 GNOME `/usr/bin/orca`）、`--unread` 投影与原子 CLI 原语"
        explanation: |
          在 Linux 桌面环境中 `/usr/bin/orca` 通常是 GNOME 屏幕阅读器而非 Orca IDE CLI。`resolve_orca_cli_bin` 优先解析 `orca-ide` 并按版本/帮助特征显式排除屏幕阅读器二进制；`OrcaWorktreeSandbox` 全程禁止调用会抢占窗口焦点的 `orca open`，仅在后台通过 `report_worktree_status` 同步状态并在触发 `Needs You` 时置位 `--unread` 侧边栏提示，通过 `attach_worktree_reference` 挂载跨平台 PR/MR 链接。对于任意第三方 ADE，直接组合调用 `check paths`、`verify`、`review` 与 `pr handoff` 即可获得与守护进程 100% 一致的确定性治理保障。
        extra_nodes:
          - id: node-orca-bin
            label: resolve_orca_cli_bin
            module: forgecruise/ade/orca.py
            group: domain-sandbox-adapters
            badge: 规避 GNOME orca
          - id: node-atomic-cli
            label: check / verify / review / handoff
            module: forgecruise/cli/main.py
            group: domain-surface
            badge: 原子 --json 原语
        extra_edges:
          - id: edge-orca-resolve-bin
            from: node-orca
            to: node-orca-bin
            label: 优先解析 orca-ide 安全二进制
            kind: guard
          - id: edge-orca-atomic
            from: node-orca
            to: node-atomic-cli
            label: 任意 ADE 直接调用确定性原语
            kind: flow
        code_refs:
          - file: forgecruise/ade/orca.py
            symbol: resolve_orca_cli_bin
            label: Linux 安全解析 orca-ide 并拦截 GNOME 屏幕阅读器
          - file: forgecruise/ade/orca.py
            symbol: OrcaWorktreeSandbox.report_worktree_status
            label: 后台同步卡片状态与 Needs You --unread 提醒
          - file: forgecruise/cli/main.py
            symbol: cmd_check_paths
            label: 原子路径边界检查 --json 原语
          - file: forgecruise/cli/main.py
            symbol: cmd_pr_handoff
            label: 原子提交守卫、PR 同步与 fc/state 交接原语
        test_refs:
          - file: tests/adapters/test_orca_ade.py
            symbol: test_resolve_orca_cli_bin_precedence_and_linux_gnome_guard
            label: 验证 Linux 下安全规避 /usr/bin/orca
          - file: tests/adapters/test_orca_ade.py
            symbol: test_orca_worktree_sandbox_lifecycle_status_references_and_cleanup
            label: 验证后台工作树状态、--unread 与 PR 链接挂载
---

# 导览 06：只读工程控制台、Harness 诊断自演进与可选 Orca ADE 集成

本导览覆盖 ForgeCruise 的可观测性层、自演进诊断闭环与可选 ADE 扩展机制，展示系统如何在坚持“单一写入口”与“认识论隔离”的前提下，为工程师提供高信噪比的实时观测台与顺滑的本地交互体验。

- **宏观主干（7 步）**：从跨进程 SQLite WAL `events` 账本出发，经 100% 只读 FastAPI/SSE、确定性 OpenAPI `schema.d.ts` 与三视图 React 控制台，延伸至 Harness 遥测聚类、版本化 `Lessons` 三态单向注入，以及可选 Orca ADE 混合后端与原子 `--json` CLI 原语。
- **微观下钻分支（3 组）**：深入剖析零 Broker 的 WAL + `asyncio.Queue` 混合 SSE 扇出、`LessonInjector` 匹配规则与审查零经验运行期断言，以及 Orca Linux 安全二进制解析（规避 GNOME `/usr/bin/orca`）、`--unread` 后台投影与原子 CLI 原语。
- **关联实录轨迹**：`trace-human-gates`。
