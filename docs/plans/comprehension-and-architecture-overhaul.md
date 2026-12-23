# ForgeCruise 可理解性与架构治理完整改造方案

> **适用分支**：`feat/comprehension-and-architecture-overhaul`（基于最新 `master` `cf7b128` 切出）  
> **执行方式**：本方案专为 `/goal` 模式分阶段自主交付而设计，涵盖 **P0（风险显性化与决策简报）→ P1（上帝模块拆解与 CI 架构守卫）→ P2（结构化 Diff、爆炸半径与轻量活架构地图）** 全部 9 个工作包（`WP-1` ~ `WP-9`）。

---

## 一、背景与北极星目标

经过多轮需求驱动的高速敏捷迭代，ForgeCruise 已经沉淀了扎实的核心工程不变量（`ports.py` 四大协议、Worktree 禁 hooks 与脱敏沙箱、认识论隔离、`fc/state` 跨机交接、三层收敛审查与 PoC 复现门控），但在**人类可理解性**与**持续演进健康度**两个维度上暴露出明显瓶颈：

1. **产品侧（Agent 输出理解与风险透明度）**：
   - `forgecruise/engine.py` 的 `_excerpt(..., limit=2400)` 采用盲目头部截断，常把 `pytest`/`mypy`/CI 末尾的真正失败堆栈丢弃。
   - `web/src/views/RunsView.tsx` 的 `Changed Files` 仅为纯文件路径清单，缺乏按架构层分组、增删统计、符号级变化与爆炸半径视图。
   - `_render_pr_body` 仅输出 3 行模板文本，工程师在 `awaiting_pr_approval` 节点仍被迫在 GitHub/GitLab 裸读冗长原始 Diff。
   - 被 Skeptic Verifier / PoC / Frozen-Delta 自动降级的高危发现以半透明（`opacity-75`）折叠在轮次列表内，存在自动化偏见（Automation Bias）掩盖真实风险的隐患。
2. **架构侧（代码库可理解性债务与防腐蚀缺失）**：
   - 上帝文件严重膨胀：`forgecruise/engine.py`（5,711 行 / 68 方法，单函数 `converge_spec` 达 1,243 行）、`forgecruise/cli/main.py`（4,082 行 / 60 函数）、`forgecruise/store.py`（1,750 行 / 45 方法）、`forgecruise/config.py`（1,635 行）、`forgecruise/api/app.py`（1,491 行，单项目与多项目路由双份实现）、`web/src/views/RunsView.tsx`（1,326 行）。
   - 适配器层存在横向隐式依赖：`hosts/gitlab.py` 与 `hosts/bitbucket.py` 反向导入 `hosts/github.py`；`runners/antigravity.py`、`runners/mock.py`、`ade/orca.py`、`engine.py` 反向导入 `runners/codex.py`。
   - 缺少自动架构防腐蚀守卫；同时前序尝试的 2.5 万行独立 `docs-app/`（已由 `cf7b128` 回滚）证明：**绝不能为了理解主仓而平行建造第二套重型前端应用**。

### 北极星目标

1. **看得懂、不掩盖风险**：每次 Run 与每个 PR 自动产出由确定性 Python 控制面生成的 **Evidence Brief（人审决策简报）**、**Structural Diff（符号与依赖变化）** 与 **Blast Radius（爆炸半径）**，并强制显性审计所有降级/不可判定高危项。
2. **代码库恢复自顶向下的清晰骨架**：彻底拆解 `engine.py`、`cli/main.py`、`store.py`、`config.py`、`review.py`、`api/app.py` 与 `RunsView.tsx`，消除横向耦合，并在 `tests/hygiene/` 中固化确定性 AST 架构守卫防止未来再次腐化。
3. **零维护债的同源活架构地图**：用 `<500` 行零外部依赖的静态分析器在只读 API 与现有三视图控制台（`Runs` + `Harness`）内原生呈现“宏观架构 → 变更影响 → 微观文件”，随代码提交自动保鲜。

---

## 二、不可违背的工程不变量（Hard Constraints）

在整个 `/goal` 改造过程中，以下红线必须在每一个提交点保持 100% 成立：

1. **扁平包布局与纯工具仓卫生**：Python 代码始终位于根目录 `forgecruise/`，不引入 `src/`；仓库根目录绝不出现 `specs/`、`draft/` 或 `.forgecruise/config.yaml`；任何受跟踪文件中绝不出现工作站绝对路径或敏感凭据模式。
2. **严格只读 Web 控制台与三视图聚焦**：FastAPI `/api/*` 仅允许暴露 `GET` 与 `/api/events` SSE 接口；前端保持 `Specs`（`Board`）、`Runs`、`Harness` 三个主导航视图，不新造独立前端工程（不重建 `docs-app/`）。
3. **认识论隔离不变**：`AgentRunner.run_review`、`ReviewRequest` 与 `forgecruise/review/` 全包永不接触 `Lesson` 或 `LessonInjector`；所有 `EvidenceBrief`、`StructuralDiff` 与 `BlastRadius` 均由确定性控制面计算，绝不依赖 Coding Agent 自述。
4. **沙箱安全底线不变**：所有 `git` 子进程均须注入 `-c core.hooksPath=/dev/null` 并使用 `build_sanitized_env()`；FastAPI 读取任何仓库状态均保持严格只读（绝不触发 `git fetch/pull` 或写工作树）。
5. **向后兼容门面与测试锚点保护**：
   - `from forgecruise.engine import WorkflowEngine, PathBoundaryViolationError` 保持完全兼容。
   - `forgecruise.cli.main` 保持对外导出 `app`、`main`、`_build_engine`、`_build_sandbox`、`_build_runner`、`_build_host`、`_build_github_token_provider`、`GitHubAppTokenProvider`、`OrcaCLIClient`、`uvicorn`，并确保测试中通过 `monkeypatch.setattr(sys.modules["forgecruise.cli.main"], ...)` 替换这些符号时依然生效。
   - SQLite Schema 变更仅通过幂等 `ALTER TABLE ... ADD COLUMN` 实现，兼容已有 `runtime.db`。
   - Pydantic 响应模型新增字段全部采用默认值或可选字段，且每次接口/模型变更必须在同一次提交中运行 `(cd web && npm run generate)` 更新 `web/src/api/schema.d.ts`。
6. **双语文档卫生约束**：`tests/hygiene/test_repo_hygiene.py` 强制要求 `README.md` + `docs/*.md` 恰为 7 份纯英文文档、`docs/zh/*.md` 恰为 4 份中文文档、`docs/showcase.html` 自包含且零外链；不得在 `docs/` 或 `docs/zh/` 顶层增删 `.md` 文件数量，也不得引入任何遗留标签模式。
7. **模块规模收敛红线**：所有新创建与已拆分的 Python / TypeScript 核心模块目标控制在 `<= 800` 行（硬上限 `<= 950` 行，现有暂未拆分的纯协议适配器按显式棘轮阈值纳管）。

---

## 三、分阶段工作包总览（`WP-1` ~ `WP-9`）

| 阶段 | 工作包 | 目标主题 | 核心改动区域 | 前置依赖 |
| --- | --- | --- | --- | --- |
| **Phase 0 (P0)** | `WP-1` | 智能头尾摘录、文件 Diff 统计与 `EvidenceBrief` 领域模型 | `models.py`, `workspace.py`, `ports.py`, `store.py`, `engine.py`, `api/app.py` | 无 |
| **Phase 0 (P0)** | `WP-2` | PR 决策简报升级 & `RunsView` 风险显性化与组件拆分 | `engine.py`, `web/src/views/RunsView.tsx`, `web/src/components/*`, `schema.d.ts` | `WP-1` |
| **Phase 1 (P1)** | `WP-3` | 消除适配器横向耦合 + 拆分 `config/` 与 `review/` 子包 | `hosts/common.py`, `runners/base.py`, `config/`, `review/` | `WP-2` |
| **Phase 1 (P1)** | `WP-4` | 拆解 5,711 行 `WorkflowEngine` 为 6 个高内聚协作器 | `forgecruise/engine/*` | `WP-3` |
| **Phase 1 (P1)** | `WP-5` | 拆解 `cli/main.py`、统一 `api/` 路由与拆解 `store/` | `forgecruise/cli/*`, `forgecruise/api/*`, `forgecruise/store/*` | `WP-4` |
| **Phase 1 (P1)** | `WP-6` | 落地确定性 AST 架构防腐蚀守卫测试（分层 + 规模 + 隔离） | `tests/hygiene/test_architecture_guard.py` | `WP-5` |
| **Phase 2 (P2)** | `WP-7` | 确定性 AST 架构快照、`StructuralDiff` 与爆炸半径引擎 | `forgecruise/harness/architecture.py`, `structural_diff.py`, `diagnostics.py`, `engine/`, `store/` | `WP-6` |
| **Phase 2 (P2)** | `WP-8` | 只读 `/api/architecture`、`harness arch` CLI 与三视图内生可视化 | `api/`, `cli/harness_cmds.py`, `web/src/views/{Runs,Harness}View.tsx`, `web/src/components/*` | `WP-7` |
| **Phase 2 (P2)** | `WP-9` | 演示工作区升级、双语文档同步与全量回归验收 | `api/demo.py`, `docs/*.md`, `docs/zh/*.md`, 全量测试套件 | `WP-8` |

---

## 四、各工作包详细工程设计

### Phase 0（P0）：止血、决策简报与风险绝不掩盖

#### `WP-1`：智能头尾摘录、文件级 Diff 统计与 `EvidenceBrief` 控制面数据模型

**解决痛点**：`_excerpt(limit=2400)` 截掉尾部报错；数据库与 API 仅保存平铺 `changed_files: list[str]`，缺少结构化决策依据与风险审计字段。

**具体设计**：
1. **智能摘录与失败摘要工具**（先放入 `forgecruise/models.py` 或独立小模块 `forgecruise/diagnostics_excerpt.py`，后续归位）：
   - 实现 `smart_excerpt(text: str, *, head_chars: int = 600, tail_chars: int = 1800) -> str`：当文本超长时保留头部上下文 + 明确省略行数标记 + 尾部 1,800 字符，确保 `pytest` / `mypy` / `vitest` / 异常堆栈的根因永远可见。
   - 实现 `extract_failure_highlights(text: str, *, max_items: int = 8) -> list[str]`：确定性抽取匹配 `FAILED `、`AssertionError`、`error:`、`Traceback`、`exit=` 等关键行用于简报置顶。
   - 替换 `engine.py` 中对报错与 `verify_cmd` 日志的 `_excerpt(...)` 调用为 `smart_excerpt(...)`（同时保留 `_excerpt` 兼容函数名或作为包装）。
2. **新增 Pydantic 只读领域模型（`forgecruise/models.py`）**：
   - `FileDiffStat`：
     - `path: str`
     - `additions: int = 0`
     - `deletions: int = 0`
     - `status: Literal["added", "modified", "deleted", "renamed"] = "modified"`
     - `layer: str = "other"`（基于路径前缀确定性归类，如 `engine` / `review` / `sandbox` / `api` / `cli` / `web` / `tests` / `docs` / `other`）
     - `is_protected: bool = False`
     - `outside_allowed: bool = False`
   - `RiskAuditItem`：
     - `kind: Literal["downgraded_blocker", "inconclusive_poc", "path_violation", "protected_path_touched", "verify_failed", "architecture_drift", "high_blast_radius"]`
     - `severity: Literal["high", "medium", "low"]`
     - `title: str`
     - `detail: str = ""`
     - `file_path: str | None = None`
     - `finding_id: str | None = None`
     - `original_severity: FindingSeverity | None = None`
     - `disposition: FindingDisposition | None = None`
     - `poc_status: Literal["skipped", "confirmed", "refuted", "inconclusive"] | None = None`
   - `EvidenceBrief`：
     - `spec_id: str`
     - `spec_title: str = ""`
     - `spec_goal: str = ""`
     - `acceptance_criteria: list[str] = []`（从 `spec.md` `## Acceptance Criteria` 确定性解析勾选条目）
     - `risk_level: Literal["low", "medium", "high"] = "low"`
     - `path_boundary_passed: bool | None = None`
     - `verify_passed: bool | None = None`
     - `verify_exit_code: int | None = None`
     - `verify_highlights: list[str] = []`
     - `blocking_findings_count: int = 0`
     - `downgraded_blocking_count: int = 0`
     - `inconclusive_poc_count: int = 0`
     - `total_additions: int = 0`
     - `total_deletions: int = 0`
     - `changed_layers: list[str] = []`
     - `risk_audit_items: list[RiskAuditItem] = []`
   - 在 `RunDetail` 上增加向后兼容字段：
     - `diff_stats: list[FileDiffStat] = Field(default_factory=list)`
     - `evidence_brief: EvidenceBrief | None = None`
3. **沙箱 Diff 统计采集（`forgecruise/workspace.py`）**：
   - 在 `GitWorktreeSandbox` 新增 `get_diff_numstat(worktree_path: Path, base_sha: str) -> list[FileDiffStat]`：通过 `-c core.hooksPath=/dev/null` 执行 `git diff --numstat --find-renames <base_sha>` 与 `git diff --name-status --find-renames <base_sha>`，并统计未跟踪文件的行数；无外部依赖。
   - 在引擎调用处做安全兼容：若传入自定义/Mock `WorkspaceSandbox` 未实现 `get_diff_numstat`，则降级从已有 `get_diff` 文本解析 `FileDiffStat`，确保所有既有测试无缝通过。
4. **确定性 `build_evidence_brief(...)` 与 SQLite 持久化（`forgecruise/store.py`、`forgecruise/api/app.py`）**：
   - 在 `runs` 表幂等迁移新增 `diff_stats_json TEXT NOT NULL DEFAULT '[]'`、`evidence_brief_json TEXT` 两列。
   - 实现纯函数 `build_evidence_brief(spec, run, steps, findings, diff_stats, *, protected_paths, structural_diff=None) -> EvidenceBrief`：
     - 凡出现以下任一情况，自动写入 `risk_audit_items` 并相应抬升 `risk_level`：
       - 原始严重度为 `blocker` 或 `major` 但最终被降级（`refuted_by_verifier` / `refuted_by_poc` / `downgraded_out_of_scope`）→ `kind="downgraded_blocker"`（若涉及 `security`/`boundary`/`correctness` 则 `severity="high"`）。
       - 存在 `poc_status == "inconclusive"` → `kind="inconclusive_poc"`, `severity="high"`。
       - 存在路径越界或触碰已授权的 `protected_paths`（如 `tests/`）→ 显式记录。
       - `verify` 失败或 `needs_human_gate` 触发 → 显式记录退出码与失败摘录。
   - 在 `GET /api/runs/{run_id}` 读取 `RunDetail` 时：若持久化了 `evidence_brief_json` 则直接反序列化；对于历史旧数据为 `NULL` 的 Run，实时调用 `build_evidence_brief` 确定性回填，确保新旧记录均可展示。

**验收标准**：
- 单元测试覆盖 `smart_excerpt` 头尾保留、`extract_failure_highlights`、`get_diff_numstat`、`build_evidence_brief` 对降级高危项与 `inconclusive` PoC 的强捕获，以及旧库平滑迁移。
- 全套 `ruff` / `mypy` / `pytest` / `npm run generate && npm test && npm run build` 绿灯。

---

#### `WP-2`：升级 PR 决策简报 & `RunsView` 风险显性化与组件瘦身

**解决痛点**：PR 描述过于简陋；`RunsView.tsx` 达 1,326 行且缺乏高层决策视图与风险置顶审计。

**具体设计**：
1. **升级 PR 决策简报渲染（`forgecruise/engine.py`）**：
   - 抽出纯函数 `render_evidence_brief_markdown(brief: EvidenceBrief, diff_stats: list[FileDiffStat]) -> str`，升级 `_render_pr_body` 与 `_render_promotion_pr_body`：
     - **区块 1：意图与验收核对**：展示 Spec 标题、目标摘要与验收条目清单。
     - **区块 2：控制面确定性核验表**：Markdown 表格展示 路径边界 / 独立审查（含 0 经验隔离标识与有效阻塞数）/ `verify_cmd` 退出码 / 总增删行数与涉及模块层。
     - **区块 3：风险与降级审计（Risk Audit — 永不静音）**：若 `risk_audit_items` 非空，明确以高醒目列表列出每条被降级的高危发现（含原严重度、处置方式、原因摘要）、`inconclusive` PoC 及受保护路径改动；若为空则显式声明 `No elevated risks or downgraded blocking findings recorded`。
     - **区块 4：按层分组的文件变更统计表**：列出文件路径、状态、`+N / -M` 与归属层（超 30 个文件时按变更量展示前 30 并注明总数）。
     - 尾部继续保留确定性机器注释 `<!-- forgecruise:v1 {...} -->`，确保 `parse_pr_metadata_comment` 100% 兼容。
   - 在 PR 同步或进入 `awaiting_pr_approval` / `circuit_breaker_tripped` 前更新 PR body，确保人审点开 PR 第一眼看到的就是完整证据链。
2. **拆分与升级 `web/src/views/RunsView.tsx`（目标瘦身至 `<650` 行）**：
   - 拆出 3 个职责单一的展示组件：
     - `web/src/components/EvidenceBriefCard.tsx`：位于 Run 详情顶部（紧贴头部概览与瀑布流下方），4 格结构化展示：**Risk Posture & Audit（风险等级 + 降级/边缘风险强提示，支持一键展开证据）**、**Verification Truth（路径守卫 + verify 退出码 + 失败高亮行）**、**Change Footprint（`+N / -M` + 涉及层级胶囊）**、**Spec Intent & Criteria（验收条目）**。
     - `web/src/components/ChangedFilesPanel.tsx`：替换原有的纯文件名 `<ul>`，按架构层分组展示每文件的 `+N / -M` 视觉比例条、受保护/越界徽章、该文件关联的 Review Findings 数量（点击可筛选/定位）。
     - `web/src/components/FindingRow.tsx`：抽出 `renderFindingRow`，对“原为 Blocker/Major 后被降级”或 `poc_status === "inconclusive"` 的条目不再仅做暗淡折叠，增加明确的风险审计角标与 `Original Severity → Disposition` 对比说明。
   - 严格保护现有 `data-testid`（如 `run-elapsed-timer`、`stage-latency-waterfall`、`changed-files-panel`、`round-N-micro-strip`）与既有交互语义，不破坏 `web/src/App.test.tsx`。
3. **同步 OpenAPI Schema 与前端测试**：
   - 运行 `(cd web && npm run generate)` 更新 `web/src/api/schema.d.ts`。
   - 为 `EvidenceBriefCard`、`ChangedFilesPanel`、高风险降级置顶渲染补充 Vitest 组件测试。

**验收标准**：
- PR 正文包含完整 4 区块简报且保留可解析 `forgecruise:v1` 元数据。
- `RunsView.tsx` 降至 `<650` 行；在含降级 Blocker 的 Run 中，顶部风险审计卡强制可见且可展开依据。
- 全套 Python + Web 验证绿灯。

---

### Phase 1（P1）：拆解上帝模块、消灭横向耦合与 CI 架构防腐蚀

#### `WP-3`：消除适配器横向耦合 + 拆分 `config/` 与 `review/` 子包

**解决痛点**：横向跨适配器 import 破坏清晰分层；`config.py`（1,635 行）与 `review.py`（1,357 行）单文件过长。

**具体设计**：
1. **消除 `hosts/` 横向耦合**：
   - 新增 `forgecruise/hosts/common.py`，迁入 `GitHostError`、`_bound_ci_log`、`_truncate_utf8`、`HttpResponse`、`HttpRequestFn`、`_default_http_request`。
   - `github.py`、`gitlab.py`、`bitbucket.py` 统一仅从 `forgecruise.hosts.common` 导入（`github.py` 与 `gitlab.py` 重新导出这些符号以兼容现有调用与测试）。
2. **消除 `runners/` 横向耦合**：
   - 新增 `forgecruise/runners/base.py`，迁入 `RunnerExecutionError`、`RunnerTimeoutError`、`DEFAULT_CODING_TIMEOUT_SEC` 及跨 runner 共享的提示词/JSON 解析工具。
   - `codex.py`、`antigravity.py`、`mock.py`、`ade/orca.py`、`engine.py` 统一从 `forgecruise.runners.base` 导入（`codex.py` 保留 re-export）。
3. **拆分 `forgecruise/config.py` → `forgecruise/config/` 包**：
   - `config/models.py`（枚举与所有 Pydantic 配置类：`ReviewPolicyConfig`, `OrcaConfig`, `HostAuthConfig`, `GitHubAppConfig`, `ProjectConfig`, `WorkspaceConfig`, `LocalOverridesConfig`, `WorkspaceContext`）
   - `config/env.py`（环境变量覆盖解析 `apply_env_overrides` 及所有 `FORGECRUISE_*` 常量）
   - `config/loader.py`（配置文件读写、单仓/多项目反查 `resolve_workspace`、`load_workspace_project_context`）
   - `config/__init__.py`（完整 re-export 原 `forgecruise.config` 全部公开与测试用到的符号）
4. **拆分 `forgecruise/review.py` → `forgecruise/review/` 包**：
   - `review/scope.py`（`split_unified_diff_by_file`、`enforce_frozen_delta_scope`、`evaluate_convergence_progress` 与规范化指纹）
   - `review/sharding.py`（`partition_diff_shards`、`merge_and_dedupe_shard_findings`）
   - `review/skeptic.py`（`apply_skeptic_verdicts`）
   - `review/poc.py`（`select_poc_eligible_findings`、`classify_poc_execution`、`apply_poc_outcome`、`_build_poc_test_excerpt`）
   - `review/orchestrator.py`（`ReadOnlyReviewViolationError`、`ReviewOrchestrator`）
   - `review/__init__.py`（100% 兼容 re-export）

**验收标准**：
- `hosts/{gitlab,bitbucket}.py` 不再 import `hosts/github.py` 或 `hosts/gitlab.py`；`runners/{antigravity,mock}.py` 与 `ade/orca.py` 不再 import `runners/codex.py`。
- `config/` 与 `review/` 下所有文件均 `<650` 行；现有全部单测与集成测试零修改通过。

---

#### `WP-4`：拆解 5,711 行 `WorkflowEngine` 为 6 个高内聚协作模块

**解决痛点**：`forgecruise/engine.py`（5,711 行 / 68 方法）是全仓最大认知黑洞，Dispatch、Converge、Promotion、恢复、调度选择与合入全部缠绕在单个类中。

**具体设计**：
将 `forgecruise/engine.py` 替换为 `forgecruise/engine/` 包（Python 导入路径 `forgecruise.engine` 保持 100% 不变）：
1. `forgecruise/engine/types.py`（~220 行）：`PathBoundaryViolationError`、`_DispatchOutcome`、`_PendingWorkItem`、`smart_excerpt`、失败格式化/指纹归一化、PR 简报渲染等纯辅助函数。
2. `forgecruise/engine/git_ops.py`（~260 行）：封装目标仓库 Git 子进程工具（`_run_target_git`、`_fetch_target_origin`、分支同步/推送、`handoff` 状态发布与 ADE 非致命状态投影包装），消除各流程里重复的底层 Git 调用。
3. `forgecruise/engine/reconciler.py`（~280 行）：独立承载启动期崩溃任务对账恢复逻辑 `reconcile_interrupted_runs()`。
4. `forgecruise/engine/selector.py`（~580 行）：独立承载无副作用任务发现与排期逻辑（`inspect_pending_work`、`_collect_pending_work`、`select_dispatchable_specs`、`sort_dispatch_candidates`、`has_branch_promotion_conflict`、`find_path_overlap_conflict`、`poll_approved_prs`、`claim_spec_run`）。
5. `forgecruise/engine/dispatch.py`（~800 行）：独立承载 Stage 1 Dispatch 内循环（`_dispatch_spec_internal`、`_run_coding_with_continuation`、`_build_continuation_context`）以及 ADE 无关原子原语（`check_worktree_paths`、`verify_worktree`、`review_worktree`、`handoff_worktree`）。
6. `forgecruise/engine/converge.py`（~850 行）：独立承载 Stage 2 Converge 外循环（`converge_spec`、`_run_convergent_review`、`_execute_autofix_round`、`Merge Queue` 试合并复验、`_complete_merge`、`_record_external_merge`）。
7. `forgecruise/engine/promotion.py`（~750 行）：独立承载集成分支 Promotion 排空检查、漂移同步与整体集成审查（`execute_promotion`、`_is_promotion_drained`、`_resolve_effective_base`、`_resolve_branch_parent`）。
8. `forgecruise/engine/facade.py` + `forgecruise/engine/__init__.py`（~450 行）：
   - `WorkflowEngine` 保留原 `__init__` 签名与全部对外方法（`tick`, `dispatch_spec`, `converge_spec`, `execute_spec`, `execute_promotion`, `approve_pr`, `retry_spec`, `abort_spec`, `reconcile_interrupted_runs`, `inspect_pending_work` 等），将实际业务委托给上述协作器。
   - 协作器之间通过显式共享的 `EngineContext`（持有 `config`, `store`, `spec_store`, `sandbox`, `runner`, `host`, `repo_locks`, `handoff_channel` 等）交互，避免循环导入。

**验收标准**：
- `forgecruise/engine/` 中不再存在超过 900 行的单文件；每个子模块职责清晰、无循环依赖。
- 全量集成测试（`test_workflow_lifecycle.py`、`test_concurrent_execution.py`、`test_concurrent_scheduler.py`、`test_hybrid_dispatch_converge.py`、`test_integration_branch_promotion.py`、`test_multi_project_workspace.py`）100% 通过。

---

#### `WP-5`：拆解 `cli/main.py`、统一 `api/` 路由与拆解 `store/`

**解决痛点**：`cli/main.py` 达 4,082 行；`api/app.py` 1,491 行存在单/多项目双份路由重复；`store.py` 1,750 行单类 45 个方法。

**具体设计**：
1. **拆分 `forgecruise/cli/`（严格保护 `cli/main.py` monkeypatch 兼容点）**：
   - `cli/runtime.py`（~420 行）：工厂构建（`_build_sandbox`, `_build_runner`, `_build_host`, `_build_engine`, `_build_github_token_provider`）、上下文解析与统一 JSON/Rich 输出辅助。
   - `cli/workspace_cmds.py`（~550 行）：`init`, `workspace init`, `project list/add/sync`, `bot verify/setup`。
   - `cli/spec_cmds.py`（~650 行）：`spec list/show/new/retarget/promote/check/ready/approve/claim`。
   - `cli/run_cmds.py`（~750 行）：`run precheck/once/daemon/status/retry/abort`, `serve`。
   - `cli/primitives_cmds.py`（~550 行）：`check paths`, `verify`, `review`, `pr approve`, `pr handoff`。
   - `cli/harness_cmds.py`（~350 行）：`harness report/diagnose`, `lesson list/distill/activate/archive`。
   - `cli/doctor_cmd.py`（~420 行）：`doctor` 全套诊断命令。
   - `cli/main.py`（`<250` 行）：装配 `app` 与所有子 Typer，保持 `pyproject.toml` 入口 `forgecruise.cli.main:main` 不变；并在调用 `_build_engine`、`GitHubAppTokenProvider`、`OrcaCLIClient`、`uvicorn` 时通过 `forgecruise.cli.main` 模块命名空间查找，确保现有 `tests/integration/test_cli.py` 与 `tests/adapters/test_orca_ade.py` 的 `monkeypatch` 100% 生效。
2. **拆分与收敛 `forgecruise/api/`**：
   - `api/events.py`（~260 行）：`_WorkspaceEventHub` 与跨进程 WAL + `asyncio.Queue` SSE 生成器。
   - `api/workspace_loader.py`（~260 行）：单项目与多项目统一只读数据源抽象（把单项目包装为 1-project 只读 provider，消除 `create_app` 与 `create_workspace_app` 的双份路由重复）。
   - `api/routes.py`（~520 行）：唯一一套只读 `/api/*` 路由定义（保持所有路径、查询参数与 `operation_id` 完全不变，保证 `schema.d.ts` 零破坏性变化）。
   - `api/demo.py`（~240 行）：`create_demo_workspace`。
   - `api/app.py`（`<180` 行）：薄门面导出 `HealthResponse`、`create_app`、`create_workspace_app`、`create_demo_workspace`。
3. **拆分 `forgecruise/store/`**：
   - `store/schema.py`（~320 行）：`SCHEMA_SQL` 与幂等列迁移逻辑。
   - `store/specs_mixin.py`（~380 行）：`specs_index` 同步与 `SpecView` 投影查询。
   - `store/runs_mixin.py`（~520 行）：`runs`、`timeline_steps`、`review_findings` 读写与原子认领。
   - `store/events_mixin.py`（~220 行）：`events` 追加账本与异步 SSE 订阅广播。
   - `store/local_pr_mixin.py`（~260 行）：`local_prs` 与 `local_commit_statuses`。
   - `store/__init__.py`（~120 行）：组合 `RuntimeStore` 类，对外导入路径 `from forgecruise.store import RuntimeStore` 100% 不变。

**验收标准**：
- `cli/`、`api/`、`store/` 下所有文件均 `<850` 行；`export_openapi.py` 导出的 OpenAPI 契约与现有路由兼容。
- `pytest -q` 全量绿灯。

---

#### `WP-6`：CI 确定性架构防腐蚀守卫（`tests/hygiene/test_architecture_guard.py`）

**解决痛点**：没有自动化护栏时，高速 AI 迭代很快会重新长出上帝文件和反向耦合。

**具体设计**：
新增纯 Python `ast` 静态架构测试文件 `tests/hygiene/test_architecture_guard.py`（零新增依赖）：
1. **声明式分层表与依赖方向守卫**：
   - `L0_FOUNDATION`: `forgecruise.models`, `forgecruise.ports`（只能互依或零内部依赖；`models` 零内部依赖）
   - `L1_DOMAIN`: `forgecruise.config`, `forgecruise.specs`, `forgecruise.store`, `forgecruise.workspace`, `forgecruise.handoff`, `forgecruise.harness`（禁止依赖 `L2`/`L3`/`L4`；允许 `harness.lessons` 依赖 `workspace` 路径匹配工具）
   - `L2_ADAPTERS`: `forgecruise.hosts`, `forgecruise.runners`, `forgecruise.ade`, `forgecruise.review`（禁止依赖 `L3`/`L4`；**禁止同层适配器横向互导**，即 `hosts/{github,gitlab,bitbucket,local}` 不可互相 import，只能 import `hosts.common`；`runners/{codex,antigravity,mock}` 不可互相 import，只能 import `runners.base`）
   - `L3_ORCHESTRATION`: `forgecruise.engine`, `forgecruise.repos`, `forgecruise.scheduler`, `forgecruise.workspace_daemon`（禁止依赖 `L4`）
   - `L4_INTERFACE`: `forgecruise.api`, `forgecruise.cli`（最顶层入口）
   - 检测内部模块依赖图无非法跨层边，且包级依赖无环。
2. **文件规模棘轮守卫（Size Ratchet Guard）**：
   - 断言所有 `forgecruise/**/*.py` 单文件行数 `<= 950` 行（仅允许对极少数既有单平台重协议适配器如 `hosts/{github,gitlab,bitbucket}.py`、`ade/orca.py`、`runners/codex.py`、`workspace.py`、`handoff.py` 设定显式、带注释的上限表且不得高于当前值，禁止任何新文件或已拆分核心模块超标）。
   - 断言所有 `web/src/**/*.{ts,tsx}`（不含 `schema.d.ts` 与 `*.test.tsx`）单文件行数 `<= 900` 行。
3. **认识论隔离静态断言**：
   - AST 扫描 `forgecruise/review/` 全包与 `ports.py` 的 `AgentRunner.run_review` 签名，强制断言绝不导入 `forgecruise.harness.lessons` 或接收 `lessons` 参数。

**验收标准**：
- `pytest tests/hygiene/test_architecture_guard.py -q` 全绿，且人工注入一个违规 import 场景可证实该测试能精准报错拦截。

---

### Phase 2（P2）：Rasoi 式结构化 Diff 爆炸半径 + 轻量同源活架构地图

#### `WP-7`：确定性 AST 架构快照、`StructuralDiff` 与爆炸半径引擎

**解决痛点**：`Changed Files` 无法回答“改了哪些接口/类、是否引入了非法模块依赖、改动波及哪些上游调用方”；仓库也缺乏自动同步的轻量结构真相源。

**具体设计**：
1. **新增 Pydantic 结构模型（`forgecruise/models.py`）**：
   - `ArchitectureModuleNode`：`module_id`, `file_path`, `layer`, `loc`, `class_count`, `function_count`, `symbols: list[str]`, `imports: list[str]`, `imported_by: list[str]`, `health: Literal["healthy", "watch", "hotspot"]`, `summary: str`（从模块 docstring 首行自动提取，零幻觉）。
   - `ArchitectureEdge`：`source`, `target`, `is_violation: bool = False`, `violation_reason: str = ""`。
   - `ArchitectureLayerSummary`：`layer`, `label`, `module_count`, `total_loc`, `hotspot_count`。
   - `ArchitectureSnapshot`：`generated_at`, `head_sha`, `project_id`, `total_modules`, `total_loc`, `violation_count`, `layers: list[ArchitectureLayerSummary]`, `modules: list[ArchitectureModuleNode]`, `edges: list[ArchitectureEdge]`。
   - `SymbolChange`：`file_path`, `symbol_name`, `symbol_kind: Literal["class", "function", "method", "export"]`, `change_type: Literal["added", "removed", "modified"]`, `signature_changed: bool = False`。
   - `DependencyEdgeChange`：`source`, `target`, `change_type: Literal["added", "removed"]`, `is_architecture_drift: bool = False`。
   - `BlastRadiusSummary`：`risk_level: Literal["low", "medium", "high"]`, `direct_modules: list[str]`, `impacted_upstream_modules: list[str]`, `impacted_depth_1: list[str]`, `impacted_depth_2: list[str]`, `public_signature_changes: int`, `new_dependency_edges: int`, `architecture_drift_edges: int`。
   - `StructuralDiff`：`base_sha`, `head_sha`, `symbol_changes: list[SymbolChange]`, `dependency_changes: list[DependencyEdgeChange]`, `blast_radius: BlastRadiusSummary`。
   - 在 `RunDetail` 新增 `structural_diff: StructuralDiff | None = None`。
2. **新增确定性静态分析模块（总计 `<500` 行，零重型外部依赖）**：
   - `forgecruise/harness/architecture.py`（~260 行）：
     - 扫描目标仓库源码（Python 用标准库 `ast` 精准解析模块/类/函数/docstring/相对与绝对 import；TypeScript/JS 用确定性正则解析相对 import 与 `export function/class/interface/type/const`）。
     - 自动识别分层（对 ForgeCruise 自身仓库使用精确分层映射，对任意外部多语言仓库按顶层目录自动聚类为逻辑层），计算 `imported_by` 反向图、热点状态与违规边。
   - `forgecruise/harness/structural_diff.py`（~240 行）：
     - 给定 `worktree_path`, `base_sha`, `head_sha`，通过 `-c core.hooksPath=/dev/null` 只读调用 `git show <sha>:<path>` 对比变更文件前后的 AST 符号表（名称 + 参数签名哈希）与 import 边集合。
     - 结合仓库反向依赖图执行 2 跳 BFS 计算 `BlastRadiusSummary`：
       - 若出现架构漂移边、或改动影响 `>= 5` 个上游模块、或修改了 `>= 2` 个公开函数/类签名 → `risk_level = "high"`。
3. **接入控制面闭环**：
   - 在 `store/schema.py` 为 `runs` 表幂等新增 `structural_diff_json TEXT`。
   - 在 `WorkflowEngine`（Dispatch/Converge 的 PR 同步与审查前）确定性计算 `StructuralDiff` 并持久化；将其接入 `build_evidence_brief`（出现 `architecture_drift_edges > 0` 或 `blast_radius.risk_level == "high"` 时自动追加到 `risk_audit_items`，同时写入 PR 正文决策简报的“架构影响与爆炸半径”小节）。
   - 在 `forgecruise/harness/diagnostics.py` 中新增只读顾问检测：当近期 Runs 频繁触发高爆炸半径或架构漂移时生成低噪 `Suggestion`。

**验收标准**：
- 单元测试覆盖 Python AST 与 TS 符号增删/签名修改识别、新增反向依赖边漂移检测、2 跳爆炸半径计算与异常语法文件的安全降级（解析单文件失败绝不阻断主流程）。
- 性能：对当前 ~43k LOC 仓库执行一次完整 `build_architecture_snapshot` 耗时 `< 500ms`。

---

#### `WP-8`：只读 `/api/architecture`、`harness arch` CLI 与现有三视图内生可视化

**解决痛点**：提供真正可持续的、自上而下的宏观到微观交互界面，且完全复用现有 `web/` 控制台，绝不产生双份前端维护债。

**具体设计**：
1. **只读 API 与 CLI 扩展**：
   - `GET /api/architecture`（`operation_id="getArchitecture"`，支持可选 `?project=`）：严格只读，按 `(repo_root, HEAD SHA)` 进程内 LRU 缓存 `ArchitectureSnapshot`；无本地源码目录时优雅返回空快照。
   - `forgecruise harness arch [--project <id>] [--json]`：在终端以 Rich 树/表格输出分层统计、热点模块与依赖违规；支持 `--json` 机器输出。
   - 运行 `(cd web && npm run generate)` 更新 `web/src/api/schema.d.ts`。
2. **`Runs` 视图升级（`Changed Files` → `Impact & Diff` 语义透视）**：
   - 在 `web/src/components/ChangedFilesPanel.tsx` 顶部集成 **Blast Radius & Structural Diff 面板**：
     - 紧凑 SVG 影响拓扑图：居中显示本次直接修改的模块，左侧展示受影响的 1–2 跳上游调用方，虚线标红新增的跨层/漂移依赖边。
     - **符号变更摘要表**：按 `added` / `modified (签名变更高亮)` / `removed` 列出受影响的类与函数，无需展开千行 Diff 即可看清接口契约变化。
     - 按层折叠的文件树，展示 `+N / -M`、受保护标识与关联 Findings。
3. **`Harness` 视图内生融合轻量活架构图（`Architecture Map` 分区）**：
   - 保持顶栏只有 `Specs` / `Runs` / `Harness` 三个视图；在 `HarnessView.tsx` 顶部提供清晰的分区切换（`Diagnostics & Lessons` | `Architecture Map`）。
   - 新建精简组件 `web/src/components/ArchitectureMapPanel.tsx`（`<450` 行）：
     - **宏观视图**：按分层泳道展示所有模块卡片，标注行数健康度（绿/黄/红）与违规边告警数。
     - **微观钻取**：点击任意模块节点即高亮它的直接上游调用方（谁依赖它）与直接下游依赖（它依赖谁），右侧面板展示模块摘要、核心符号列表与健康度指标。
     - 支持按层级筛选与搜索模块，完全由 `GET /api/architecture` 实时驱动，零手工维护成本。

**验收标准**：
- `web/src/api/schema.d.ts` 严格同步，Vitest 覆盖 `ArchitectureMapPanel` 与 `ChangedFilesPanel` 的结构 Diff/爆炸半径渲染。
- `web` 构建产物干净，`App.test.tsx` 既有全部测试保持通过。

---

#### `WP-9`：演示工作区升级、双语文档同步与全量回归验收

**具体设计**：
1. **增强 `forgecruise serve --demo-workspace`（`forgecruise/api/demo.py`）**：
   - 在内置演示工作区中补充带完整 `EvidenceBrief`、`FileDiffStat`、`StructuralDiff`、`BlastRadiusSummary` 以及“被 Skeptic/PoC 降级的高危安全发现审计记录”的演示 Run，使任何用户一键运行 `forgecruise serve --demo-workspace` 即可完整体验新版人审简报与活架构视图。
2. **同步更新既有中英文文档（严格遵守双语文档卫生规则）**：
   - 英文文档（仅更新现有 6 份，零中文字符）：`docs/architecture.md`、`docs/harness.md`、`docs/cli-and-config.md`（同步拆包后的模块地图、架构守卫、`/api/architecture` 与 `harness arch`）。
   - 中文文档（仅更新现有 4 份）：`docs/zh/codebase-map.md`、`docs/zh/harness-evolution.md`、`docs/zh/workflow-guide.md`。
   - 检查所有相对链接完整解析、零死链。
3. **最终全链路回归验收**：
   - 全量跑通五道官方验证门控 + `tests/hygiene/` 全部守卫。
   - 检查 `git status` 干净且所有 `WP-1` ~ `WP-9` 勾选完成。

---

## 五、`/goal` 模式自主执行协议与防坑清单

### 1. 逐包提交与验收循环

在 `/goal` 模式下，严格按 `WP-1` → `WP-9` 顺序推进，**每完成 1 个工作包执行以下完整闭环后再进入下一个**：

1. 编码并编写对应单元测试 / 集成测试 / 前端测试。
2. 若修改了 FastAPI 路由或 Pydantic 模型，运行 `(cd web && npm run generate)`。
3. 运行全套五道验证门控（全部退出码为 `0` 才算完成）：
   ```bash
   source .venv/bin/activate
   ruff check .
   ruff format --check .
   mypy forgecruise
   pytest -q
   (cd web && npm run generate && npm test && npm run build)
   ```
4. 更新本文件第六节的进度勾选表（填入 commit SHA 与验收状态），创建 1 个语义化 commit 并推送到 `origin feat/comprehension-and-architecture-overhaul`。

### 2. 高频踩坑预警（已实测验证）

1. **`tests/hygiene/test_repo_hygiene.py` 硬约束**：
   - `docs/*.md` 必须恰好 6 份且零中文；`docs/zh/*.md` 必须恰好 4 份且含中文；本方案文件位于 `docs/plans/` 子目录不受该数量断言影响。
   - 任何受跟踪文件中禁止出现工作站主目录前缀、密钥正则与历史遗留标签模式。
2. **`forgecruise.cli.main` 的测试 `monkeypatch` 锚点**：
   - `tests/integration/test_cli.py` 与 `tests/adapters/test_orca_ade.py` 会直接 patch `sys.modules["forgecruise.cli.main"]` 上的 `_build_engine`、`GitHubAppTokenProvider`、`OrcaCLIClient.status`、`uvicorn.run`。拆分子命令文件后，命令实现必须通过 `main` 模块引用或延迟委托获取这些对象，切忌在子模块顶层直接值拷贝绑定。
3. **`WorkspaceSandbox` 自定义测试桩兼容性**：
   - 单元测试中可能存在仅实现旧 `WorkspaceSandbox` 方法的桩对象；新增 `get_diff_numstat` 时须在引擎调用处使用 `getattr` 检测并提供从 `get_diff` 解析的降级路径。
4. **`mypy --strict` 要求**：
   - `pyproject.toml` 开启了 `strict = true`，拆分包和新增 Mixin/协作器时注意显式类型注解与协议接口定义，避免 `Any` 泄漏。
5. **前端既有测试选择器保护**：
   - 拆分 `RunsView.tsx` 时保留全部现有 `data-testid`、`aria-label` 与文本标签约定，确保 `web/src/App.test.tsx` 2,982 行测试套件稳定通过。

---

## 六、执行进度追踪表（供 `/goal` 模式实时更新）

| 状态 | 工作包 | 阶段 | 简要内容 | Commit SHA |
| --- | --- | --- | --- | --- |
| [x] | `WP-1` | P0 | 智能头尾摘录、`FileDiffStat` 与 `EvidenceBrief` 持久化/回填 | `c47a6f4` |
| [x] | `WP-2` | P0 | PR 决策简报升级、`RunsView` 拆分与风险不掩盖审计卡 | `81008dc` |
| [x] | `WP-3` | P1 | 消除 `hosts/` 与 `runners/` 横向耦合，拆分 `config/` 与 `review/` | `ea987bd` |
| [x] | `WP-4` | P1 | 拆解 `WorkflowEngine`（5,711L → 模块化 `forgecruise/engine/` 包 + 兼容门面） | `6bbefe9` |
| [x] | `WP-5` | P1 | 拆解 `cli/main.py`、统一 `api/` 路由与拆解 `store/` | `d070f57` |
| [x] | `WP-6` | P1 | 新增 `tests/hygiene/test_architecture_guard.py` 架构防腐蚀守卫 | `f69d845` |
| [x] | `WP-7` | P2 | AST 架构快照、`StructuralDiff` 与 2 跳爆炸半径引擎 | `9bd2ac9` |
| [x] | `WP-8` | P2 | `/api/architecture`、`harness arch` CLI 与 `Runs`/`Harness` 可视化升级 | `65ca4fb` |
| [x] | `WP-9` | P2 | Demo 工作区升级、双语文档同步与全量回归验收 | completed |
