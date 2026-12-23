# Harness 自演进详解：遥测诊断、只读建议与经验隔离闭环

在长期运行自主研发引擎的过程中，最大的痛点不是“单次任务失败”，而是**同类错误在不同任务间反复重演**（例如改动后端响应模型后漏跑前端 OpenAPI 类型生成，导致反复消耗一轮 Auto-Fix）。

ForgeCruise 的 `Harness` 子系统（[`forgecruise/harness/`](../../forgecruise/harness/)）围绕**“可观测诊断 → 只读建议 → 人工策展落盘 → 认识论隔离注入”**构建可审计、无失控风险的自演进闭环。底层模块、指标聚合函数与运行期断言代码锚点详见 **[导览 06：只读工程控制台、Harness 诊断自演进与可选 Orca ADE 集成](tours/06-readonly-console-harness-and-orca.md)** 与 **[导览 02：三层收敛审查与 PoC 门控](tours/02-convergent-review-and-poc-gate.md)**。

---

## 一、核心遥测指标（Telemetry）

运行 `forgecruise harness report` 或查看 Web 控制台 `Harness` 视图，可实时获取以下确定性聚合指标：

1. **吞吐与结果分布**：`total_runs`（总运行数）、`merged_runs`（已合入）、`needs_human_runs`（待人工介入）、`aborted_runs`（已中止）。
2. **一次审查通过率（`first_pass_review_rate`）**：首轮（Round 0）独立审查即达 `0 Blocker / 0 Major` 的运行占比，直接衡量编码首发质量。
3. **误报过滤率与证伪计数**：量化 Skeptic Verifier 与临时沙箱 PoC 门控拦截的误报占比，帮助调优审查策略与模型配置。
4. **平均自动修复轮次（`avg_autofix_rounds`）与人工介入率（`human_intervention_rate`）**：验证经验库激活与契约拆粒度的长期收益。
5. **四阶段延迟分位数（`P50` / `P95`）**：分别统计 `coding_ms`、`review_ms`、`autofix_ms` 与 `verify_ms`，精准定位拖慢闭环的慢测试瓶颈。

---

## 二、失败聚类与只读改进建议（Read-Only Advisor）

运行 `forgecruise harness diagnose` 对历史运行与审查发现执行确定性聚类，并输出附带证据和一键复制 CLI 命令的只读 `Suggestion`：

- **路径越界簇（`gate:path_boundary_violation`）**：提示收紧契约范围说明或显式配置 `authorized_protected_paths`；
- **熔断未收敛簇（`gate:verify_exhausted` / `gate:circuit_breaker_tripped`）**：提示通过 `depends_on` 拆小粒度过粗的契约；
- **高频阻塞审查簇（`review:<category>`）**：同类阻塞问题重复出现 `>= 2` 次时，建议提炼为仓内版本化 `Lesson`；
- **慢验证告警（`latency`）**：当 `verify_cmd` 的 `P95 >= 5000ms` 时，建议在契约头部配置模块级定向 `verify_cmd`。

> **只读红线**：Harness 绝不后台自动修改配置、放宽路径或自发提交代码 PR；每条建议均由工程师审阅后通过显式 CLI 或 Git 提交采纳。

---

## 三、仓内版本化经验库（`specs/lessons/<LES-ID>.yaml`）

经验文件随业务契约存放于 Git 仓内，完整接受版本追踪与人工评审：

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

### 三态策展操作闭环

1. **提炼草案（`candidate`）**：对经历过 Auto-Fix 的运行执行 `forgecruise lesson distill --run <RUN-ID>`，生成 `status: candidate` 草案。**候选态经验绝不会被自动注入。**
2. **审校激活（`active`）**：人工润色 `cue`、`guidance`、`counterexample` 与 `path_globs` 后执行 `forgecruise lesson activate <LES-ID>`，此后匹配任务将在编码与自动修复阶段自动加载。
3. **退役归档（`archived`）**：当规则已被静态 Linter、类型检查或 CI 门禁固化时，执行 `forgecruise lesson archive <LES-ID>` 退役并保留溯源记录。

---

## 四、认识论隔离（Epistemic Isolation）：守住独立审查客观性

```mermaid
flowchart LR
    YAML["specs/lessons/*.yaml (status: active)"] --> Injector["LessonInjector.select_for_coding()"]
    Injector -->|"仅注入匹配经验"| Coding["AgentRunner.run_coding (初始编码 & Auto-Fix)"]
    SpecOnly["Spec 契约 + Git Unified Diff"] --> Reviewer["AgentRunner.run_review (独立审查 / Skeptic / PoC)"]
    Injector -.->|"协议签名级物理阻断 (lessons_injected: [])"| Reviewer
```

- `AgentRunner.run_coding(request, lessons)` 接收匹配的 `active` 经验列表；
- `AgentRunner.run_review(request)` 与 `ReviewRequest` 不包含任何经验字段，时间线中的每个 `review` 步骤恒定记录 `lessons_injected: []`，并由 CI 集成测试与交互式浏览器的 4 条实录轨迹持续断言守护。

延伸阅读：[工程师手册总览](README.md) · [导览 06（控制台、Harness 与 Orca 源码下钻）](tours/06-readonly-console-harness-and-orca.md) · [轻量化离线入口 `docs/showcase.html`](../showcase.html)。
