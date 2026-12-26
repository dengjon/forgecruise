# Harness 自演进详解：遥测诊断、只读建议与经验隔离闭环

在长时间运行自主研发引擎的过程中，最大的痛点不是“单次任务失败”，而是**同类错误在不同任务间反复重演**（例如每次改动后端响应模型都忘记同步前端 OpenAPI 类型，导致验证阶段反复触发一轮 Auto-Fix）。

ForgeCruise 的 `Harness` 子系统（[`forgecruise/harness/`](../../forgecruise/harness/)）围绕**“可观测诊断 → 只读建议 → 人工策展落盘 → 认识论隔离注入”**构建了一套可审计、无失控风险的演进闭环。

---

## 一、核心遥测指标（Telemetry）

`forgecruise harness report` 与 Web 控制台 `Harness` 视图实时计算以下指标：

1. **吞吐与结果分布**：`total_runs`（总运行次数）、`merged_runs`（已合入）、`active_runs`（运行中）、`needs_human_runs`（等待人工介入）、`aborted_runs`（已中止）。
2. **一次审查通过率（`first_pass_review_rate`）**：以实际进入审查的运行数（`reviewed_runs_count`）为分母，统计首轮（Round 0）独立代码审查即达到 `0 Blocker / 0 Major` 的运行占比，真实反映编码 Agent 结合现有仓内经验后的首发质量。
3. **平均自动修复轮次（`avg_autofix_rounds`）**：每次运行消耗的平均修复迭代次数。当经验库有效命中高频踩坑点时，该均值应随时间稳步下降。
4. **人工介入率（`human_intervention_rate`）**：统计历史上曾触发四个 `Needs You` 门控的运行比例（`human_intervened_runs_count`），用于衡量自主边界设置的合理度。
5. **误报过滤率（`false_positive_filter_rate`）**：独立 Skeptic Verifier 证伪阻塞发现的占比（`findings_refuted_count / blocking_findings_evaluated_count`），透明呈现收敛审查对假阳性的过滤收益。
6. **分阶段耗时分位数（`P50` / `P95`）**：分别统计 `coding_ms`、`review_ms`、`autofix_ms` 与 `verify_ms`，快速识别拖慢反馈闭环的慢测试瓶颈。

---

## 二、失败聚类、结构化事件证据与只读改进建议（Read-Only Advisor）

`forgecruise harness diagnose`（与 `GET /api/harness` 共享同一份只读 `HarnessSnapshot` 契约）会对本地历史运行、结构化 `TimelineStep` 执行结果（`outcome_code`、`duration_measured` 与真实耗时 `duration_ms`）以及阻塞审查发现进行确定性聚类：

- **路径越界簇（`gate:path_boundary_violation`）**：识别反复触碰未授权目录或硬性边界的契约，提示工程师收紧需求描述、使用内容寻址 `forgecruise run approve-boundary` 无损放行或显式配置 `authorized_protected_paths`；
- **熔断未收敛簇（`gate:circuit_breaker:<stage>`）**：提示将粒度过粗的契约通过 `depends_on` 拆分为小步契约；
- **高频阻塞审查簇（`review:<category>`）**：涵盖 `security`、`correctness` 以及语义边界治理产出的 **`test_integrity`**（`test_integrity_mode: audit` 检出的弱化/删除测试断言）与 **`scope_drift`**（`allowed_paths_mode: advisory` 检出的无关范围漂移）两类诊断簇；当同一类别阻塞问题出现 `>= 2` 次时，建议提炼为正式的仓内 `Lesson`；
- **交付恢复可见性（区分“后续合入”与“底层缺陷根治”）**：每个 `FailureCluster` 同时记录 `affected_deliveries` 与 `merged_deliveries`（以及 `occurrence_count`、`affected_attempts`）。后续合入比例仅反映**受影响交付经重试或 Auto-Fix 后最终合入的恢复情况**，**绝不代表同类底层缺陷已经根治**；当 `affected_deliveries` 缺失或为 `0` 时，不展示任何恢复百分比；
- **诚实的实测步骤耗时（`measured_ms` / `measured_count`）**：仅累计带有 `duration_measured: true` 的实测步骤耗时；当 `measured_count == 0`（如历史未计时记录）时明确显示 `Unmeasured`（未测量），绝不伪造误导性的 `0s`；
- **脱敏证据预览与失败尝试一键下钻**：`latest_evidence` 携带有限长度、已完成脱敏的 `ClusterEvidence`（`run_id`、`spec_id`、`project_id`、`step_kind`、`outcome_code`、`round_num`、`summary`、`excerpt`、`duration_ms`、`duration_measured`、`occurred_at`）。在只读 Web 控制台 `Harness` 视图中，顶部展示 `OverviewResponse` 聚合策略徽章（`allowed_paths_mode`：`hard`/`advisory`/`mixed`；`test_integrity_mode`：`audit`/`hard`/`off`/`mixed`）；每个失败聚类卡片除为 `test_integrity`/`scope_drift` 提供安全引用的可复制 CLI 排查命令外，还直接展示交付恢复统计、实测耗时样本数、纯文本脱敏摘要预览（禁用原始 HTML）以及保留 `project_id` 作用域的 `Inspect <run_id>` 下钻按钮，点击后经纯 `GET` 接口直接跳转至 `Runs` 视图定位失败尝试，不新增第四个控制台视图；

> **安全边界：为什么 Harness 绝不自动改配置或自己发代码 PR？**
> 自动修改运行策略或自发提交修复 PR 极易引发反馈震荡与权限逃逸。ForgeCruise 坚持让 Harness 扮演**高信噪比只读顾问**——每条 `Suggestion` 都附带确凿证据与可一键复制的 CLI 命令，最终是否采纳始终由工程师拍板。

---

## 三、仓内版本化经验库（`specs/lessons/<LES-ID>.yaml`）

每一条经验都是存储在 Git 仓库中的标准 YAML 文件，随代码一同接受版本管理与 Code Review：

```yaml
id: LES-001
title: Keep FastAPI routes strictly read-only and regenerate OpenAPI schema
status: active          # candidate | active | archived
applies_to_kinds:
  - feat
  - fix
  - refactor
  - perf
path_globs:
  - forgecruise/api/**
  - web/src/api/**
cue: Changing Pydantic response models or FastAPI route signatures
guidance: Expose GET and SSE endpoints only, and regenerate web/src/api/schema.d.ts in the same change.
counterexample: Updating models.py without regenerating schema.d.ts breaks frontend typechecking.
source_run_id: run-001
created_at: "2026-12-21T00:00:00Z"
```

### 三态演进生命周期

1. **提炼候选（`candidate`）**：
   当某次运行经历了 Auto-Fix 才收敛时，执行 `forgecruise lesson distill --run run-001`，系统自动从首轮阻塞审查意见或失败验证输出中提取结构化草稿，保存为 `status: candidate`。**候选态经验绝不会被自动注入任何后续运行。**
2. **人工审校与激活（`active`）**：
   工程师检查并润色 YAML 中的触发线索（`cue`）、正向指引（`guidance`）与反例（`counterexample`），执行 `forgecruise lesson activate LES-001`。此后，凡是 `kind` 与 `allowed_paths` 匹配该规则的任务，在初始编码与自动修复阶段都会自动加载该经验。
3. **归档退役（`archived`）**：
   当某条经验已被静态 Linter 或类型系统彻底固化（不再需要占用提示词上下文）时，执行 `forgecruise lesson archive LES-001` 将其退役归档，保留历史溯源。

---

## 四、认识论隔离（Epistemic Isolation）：守住独立审查的客观性

为什么不能把激活的 `Lessons` 同时塞给独立审查员（Independent Reviewer）？

假设某条人为编写的 `Lesson` 表述不够严密（例如“在内部辅助函数中可跳过空值检查”）。如果编码 Agent 与审查 Agent 同时注入了这条规则，两者就会在相同的提示词先验下达成“错误共识”，导致潜在缺陷毫无阻碍地滑入主干分支。

因此 ForgeCruise 从架构构造上强制实施**单向注入与审查隔离**：

```mermaid
flowchart LR
    YAML["specs/lessons/*.yaml (status: active)"] --> Injector["LessonInjector.select_for_coding()"]
    Injector -->|"注入匹配经验"| Coding["AgentRunner.run_coding (初始编码 & Auto-Fix)"]
    SpecOnly["Spec 契约 + Git Unified Diff"] --> Reviewer["AgentRunner.run_review (只读独立审查)"]
    Injector -.->|"签名级物理阻断 (0 经验参数)"| Reviewer
```

- `AgentRunner.run_coding(request, lessons)` 显式接收匹配的激活经验列表；
- `AgentRunner.run_review(request)` 与 `ReviewRequest` 数据模型**不包含任何经验字段**，并在运行时间线的每一个 `review` 步骤上显式记录 `lessons_injected: []`，让“独立审查零污染”在测试断言与 Web 控制台中随时可验证。

---

## 五、盲测离线审查评测（`forgecruise harness eval`）

当重构审查协议或更换模型时，可以通过 [`forgecruise/harness/review_eval.py`](../../forgecruise/harness/review_eval.py) 与 `forgecruise harness eval` 在固定缺陷集与干净对照组（clean control）上开展可复现的盲测离线回归评测（完全独立于单工作树命令 `forgecruise review`，且绝不自动修改配置或提示词）：

```bash
# 在无 .forgecruise/config.yaml 的纯仓库目录也可离线运行并保存基线报告
forgecruise harness eval --suite tests/fixtures/review_eval --runner mock --out baseline.json --json

# 对比候选审查器与基线报告（出现回归时以退出码 1 返回）
forgecruise harness eval --suite tests/fixtures/review_eval --runner codex --model gpt-5-codex \
  --baseline baseline.json --json
```

核心评测保障：

1. **零经验、零真值盲测隔离**：每个用例都在禁用 Git hooks 的临时隔离仓库中基于固定提交范围（`base_sha..head_sha`，`include_working_tree=False`）物化，不向审查提示词注入任何经验、真值标签或后续修复提交；仅允许无头审查后端（传入 `--runner orca` 直接以退出码 `2` 拒绝）。
2. **显式结果态分离**：只有 `COMPLETE` 且没有任何活跃发现的审查才计为零发现通过（`complete_zero_finding_pass`）。即使只有 minor 或 nit，也归入 `complete_with_findings`。报告分别统计未完成（`INCOMPLETE`）、失败（`FAILED`）和跳过（`SKIPPED`）的用例。账本审查失败或未完成时，保留的旧阻塞项不计为本轮检出。
3. **确定性基线 A/B 对比**：`--baseline` 既可直接读取 `--out` 生成的规范报告，也兼容直接读取 `forgecruise harness eval --json` 保存的输出，自动按总体与风险类别、变更体量、Runner、模型、策略配置维度对比召回率、精确率、对照组误报及 `incomplete_rate` / `failed_rate` / `skipped_rate`。若旧版 v1 报告把失败计入未完成，评测器会根据 `case_results` 重新计算各组指标。

您也可以直接双击打开上级目录中的 [`docs/showcase.html`](../showcase.html)，在交互式展板中动态体验完整的架构拓扑、遥测诊断与经验隔离流转。
