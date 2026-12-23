# Harness 自演进详解：遥测诊断、只读建议与经验隔离闭环

在长时间运行自主研发引擎的过程中，最大的痛点不是“单次任务失败”，而是**同类错误在不同任务间反复重演**（例如每次改动后端响应模型都忘记同步前端 OpenAPI 类型，导致验证阶段反复触发一轮 Auto-Fix）。

ForgeCruise 的 `Harness` 子系统（[`forgecruise/harness/`](../../forgecruise/harness/)）围绕**“可观测诊断 → 只读建议 → 人工策展落盘 → 认识论隔离注入”**构建了一套可审计、无失控风险的演进闭环。

---

## 一、核心遥测指标（Telemetry）

`forgecruise harness report` 与 Web 控制台 `Harness` 视图实时计算以下指标：

1. **吞吐与结果分布**：`total_runs`（总运行次数）、`merged_runs`（已合入）、`needs_human_runs`（等待人工介入）、`aborted_runs`（已中止）。
2. **一次审查通过率（`first_pass_review_rate`）**：首轮（Round 0）独立代码审查即达到 `0 Blocker / 0 Major` 的运行占比。该指标直接反映编码 Agent 结合现有仓内经验后的首发质量。
3. **平均自动修复轮次（`avg_autofix_rounds`）**：每次运行消耗的平均修复迭代次数。当经验库有效命中高频踩坑点时，该均值应随时间稳步下降。
4. **人工介入率（`human_intervention_rate`）**：触发四个 `Needs You` 门控的运行比例，用于衡量自主边界设置的合理度。
5. **分阶段耗时分位数（`P50` / `P95`）**：分别统计 `coding_ms`、`review_ms`、`autofix_ms` 与 `verify_ms`，快速识别拖慢反馈闭环的慢测试瓶颈。

---

## 二、失败聚类与只读改进建议（Read-Only Advisor）

`forgecruise harness diagnose` 会对历史运行和审查发现进行确定性聚类：

- **路径越界簇（`gate:path_boundary_violation`）**：识别反复触碰未授权目录的契约，提示工程师收紧需求描述或显式配置 `authorized_protected_paths`；
- **熔断未收敛簇（`gate:verify_exhausted` / `gate:circuit_breaker_tripped`）**：提示将粒度过粗的契约通过 `depends_on` 拆分为小步契约；
- **高频阻塞审查簇（`review:<category>`）**：当同一类别（如 `security`、`correctness`）阻塞级问题出现 `>= 2` 次时，建议提炼为正式的仓内 `Lesson`；
- **慢验证告警（`latency`）**：当 `verify_cmd` 的 `P95 >= 5000ms` 时，建议在具体契约头部设置模块级定向 `verify_cmd` 加速修复验证循环。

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
- `AgentRunner.run_review(request)` 与 `ReviewRequest` 数据模型**不包含任何经验字段**，并在运行时间线的每一个 `review` 步骤上显式记录 `lessons_injected: []`，同时由 [`tests/hygiene/test_architecture_guard.py`](../../tests/hygiene/test_architecture_guard.py) 在 CI 中执行 AST 静态签名校验，让“独立审查零污染”随时可验证。

---

## 五、确定性人审证据简报、StructuralDiff 与同源活架构地图

为了在高速 AI 迭代下既大幅降低人审阅读负担、又绝不掩盖任何真实风险，`forgecruise/harness/` 额外提供三类零 LLM 幻觉的确定性理解工件：

1. **人审决策简报（`evidence.py`）**：直接基于控制面真值生成 `EvidenceBrief` 与按架构层分类的 `FileDiffStat`（`+N / -M`、`is_protected`、`outside_allowed`），并自动将所有被 Skeptic/PoC 降级的原阻塞级安全/正确性发现、不确定 PoC、验证失败高亮与架构漂移边置顶展示在 **Risk & Downgrade Audit** 中（同步输出至 PR 正文与 `Runs` 视图首屏）。
2. **AST 结构化 Diff 与 2 跳爆炸半径（`structural_diff.py`）**：只读对比变更文件在 `base_sha` 与 `head_sha` 之间的 AST 符号表（类/函数/方法/TS 导出及其参数签名哈希）与内部 import 边，实时识别公开接口签名变更、越层漂移依赖边以及 1–2 跳上游调用方，直接渲染在 `Runs` 视图 `Changed Files` 面板顶部；当近期运行频繁出现架构漂移或高爆炸半径时，`diagnostics.py` 还会自动生成只读架构顾问建议。
3. **同源活架构地图（`architecture.py`）**：通过 `forgecruise harness arch [--project <id>] [--json]` 或只读接口 `GET /api/architecture`（按 `(repo_root, HEAD SHA)` 进程内 LRU 缓存）实时扫描源码依赖图，并在 `Harness` 视图内置的 **Architecture Map** 分区提供“宏观分层泳道 → 微观模块上下游钻取与核心符号查看”，彻底消除人工架构图过期漂移问题。

您也可以直接双击打开上级目录中的 [`docs/showcase.html`](../showcase.html)，或执行 `forgecruise serve --demo-workspace` 启动内置演示工作区，一站式体验新版人审决策简报、2 跳爆炸半径与活架构地图。
