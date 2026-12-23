# 实战工作流手册：编写 Spec 与处理四个 Needs You 节点

本文档聚焦日常使用 ForgeCruise 交付代码的 CLI 与运维操作清单。若需深入了解底层状态机、三层审查算法、并发锁序或跨机交接源码实现，请直接跳转对应的[双粒度实现导览](README.md#四六篇双粒度中文实现导览代码锚定ci-零漂移校验)。

---

## 一、快速上手：单仓模式与多项目控制面模式

### 方式 A：单仓快速上手（适合单一业务仓库）

在任意已完成首次提交的 Git 仓库根目录执行：

```bash
# 1. 初始化配置 (.forgecruise/config.yaml) 与契约目录 (specs/{active,archive,lessons})
forgecruise init
forgecruise doctor

# 2. 创建一份修复类契约并限定允许修改的路径前缀
forgecruise spec new fix normalize-cursor-parsing \
  --title "修复游标解析对空字符串的边界处理" \
  --allowed-path app/

# 3. 校验契约语法与依赖图无环后，标记为就绪
forgecruise spec check FIX-001
forgecruise spec ready FIX-001

# 4. 执行单次同步编排（或使用 --drain / daemon 持续并发调度）
forgecruise run once --spec FIX-001

# 5. 若目标分支为受保护分支 main，人工确认后批准合入
forgecruise pr approve FIX-001
```

### 方式 B：独立多仓库控制面模式（推荐用于纯工具仓自举与多仓团队）

若希望目标代码仓保持 100% 纯净（零 `specs/` 与部署态配置污染），可建立独立控制面仓（如 `engineering-specs`）。执行 `forgecruise workspace init` 时，CLI 会自动写入 `.gitignore`（`.forgecruise/state/`、`.forgecruise/local.yaml`、`*.pem`）并在不存在时生成初始 `README.md` 与 `AGENTS.md`（可用 `--no-docs` 关闭）：

```bash
# 1. 初始化多项目工作区（可选同步写入 github_app 元数据）
forgecruise workspace init --runner antigravity --host github \
  --app-id 123456 --installation-id 789012

# 2. 或使用 bot setup 一步持久化 github_app 配置并安装 chmod 600 私钥
forgecruise bot setup \
  --app-id 123456 --installation-id 789012 \
  --bot-name "forgecruise-bot[bot]" \
  --key-file /path/to/app.pem

# 3. 注册目标代码库并同步托管克隆
forgecruise project add my-service \
  --repo-url https://github.com/org/my-service.git \
  --default-branch main \
  --sync

# 4. 使用 -p/--project 驱动单项目，或使用 --all-projects 统筹全工作区
forgecruise spec new fix normalize-cursor-parsing -p my-service --allowed-path app/
forgecruise spec ready FIX-001 -p my-service
forgecruise run once -p my-service --spec FIX-001

# 5. 在共享主机上启动全工作区守护进程与只读团队控制台
forgecruise run daemon --all-projects
forgecruise serve --host 0.0.0.0 --port 8787
```

> **防误用护栏**：目录已存在 `.forgecruise/workspace.yaml` 时，`forgecruise init` 会以退出码 `1` 拒绝并提示改用 `forgecruise project add`；反之已存在 `.forgecruise/config.yaml` 时，`forgecruise workspace init` 同样拒绝，避免单仓与多项目配置混用。

在开发机设置 `export FORGECRUISE_WORKSPACE=/path/to/engineering-specs` 后，身处任意纯净目标代码仓中运行 `forgecruise spec list` 都会依据 `git remote origin` 自动匹配对应项目。若想零改动体验完整三视图只读控制台，可直接执行 `forgecruise serve --demo-workspace`。

---

## 二、常见运行模式与特性命令速查

| 场景 | 核心 CLI / 配置要点 | 对应源码深度导览 |
| --- | --- | --- |
| **单人本地模式（Solo）** | `forgecruise run once --drain` 或 `forgecruise run daemon`（并发槽位由 `max_concurrent_runs` 配置驱动） | [01 · 自主闭环](tours/01-spec-lifecycle-and-gates.md) · [03 · 并发调度与 Merge Queue](tours/03-concurrent-scheduler-and-merge-queue.md) |
| **共享主机多仓模式（Shared-Host）** | `forgecruise run daemon --all-projects` + `forgecruise serve --host 0.0.0.0 --port 8787`，支持在同一工作区混合托管 GitHub / GitLab / Bitbucket | [04 · 多项目与跨平台托管](tours/04-multi-project-dual-loop-handoff.md) |
| **混合分阶段双循环（Hybrid）** | 开启 `handoff_mode: git_state`；本机运行 `forgecruise run daemon --all-projects --role dispatch --owner me`，共享主机运行 `--role converge` | [04 · 双循环与 `fc/state` 交接](tours/04-multi-project-dual-loop-handoff.md) |
| **多 Spec 集成分支与提升（Promotion）** | 子 Spec 设置 `target_branch: feat/<topic>` 与 `base_branch: main`（或执行 `forgecruise spec retarget`）；收尾运行 `forgecruise spec promote feat/<topic> --into main --merge-strategy merge` | [05 · 集成分支与 Promotion](tours/05-integration-branches-and-promotion.md) |
| **三层收敛审查与 PoC 门控** | 在 `review_policy` 中按需配置 `scope_policy: frozen_delta`、`shard_large_diffs: true`、`skeptic_verifier_mode` 与 `poc_gate_mode: core_paths \| blocking_only` | [02 · 收敛审查与 PoC 门控](tours/02-convergent-review-and-poc-gate.md) |
| **长任务超时与续跑** | 通过配置或环境变量覆盖 `FORGECRUISE_CODING_TIMEOUT_SEC`（默认 `1800`）、`FORGECRUISE_REVIEW_TIMEOUT_SEC`（默认 `900`）与 `FORGECRUISE_MAX_CODING_CONTINUATIONS`（默认 `2`） | [01 · 进展感知续跑下钻](tours/01-spec-lifecycle-and-gates.md) |
| **可选 Orca ADE 与原子原语** | 在 `.forgecruise/local.yaml` 设置 `sandbox: orca`、`runner: orca`、`review_runner: antigravity`；或直接调用 `spec claim`、`check paths`、`verify`、`review`、`pr handoff`、`run precheck`（均支持 `--json`） | [06 · 控制台、Harness 与 Orca](tours/06-readonly-console-harness-and-orca.md) |

---

## 三、如何写好一份统一 Spec 契约

ForgeCruise 对所有任务类型采用**同一份契约结构**（`specs/active/<ID>-<slug>/spec.md`）：

```markdown
---
id: FEAT-002
title: 为运行时间线补充阶段耗时统计字段
kind: feat
status: draft
target_branch: main
depends_on:
  - FIX-001
spec_review: true
allowed_paths:
  - forgecruise/models.py
  - forgecruise/store.py
authorized_protected_paths: []
verify_cmd: pytest -q tests/unit/test_specs_and_config.py
---

## Goal
在 `RunRecord` 中持久化编码、审查、自动修复与验证四个阶段的毫秒耗时。

## Scope & Non-Goals
- In scope: 数据模型字段与 SQLite `runs` 表读写同步。
- Out of scope: 修改前端图表样式。

## Acceptance Criteria
- [ ] `RunRecord` 新增阶段耗时整型字段且默认值为 `0`。
- [ ] 单元测试覆盖数据库重开后的持久化读取。
```

### 实战编写建议

1. **善用 `kind` 与 `spec_review` 的正交配合**：`kind: feat` 默认开启 `spec_review: true`；`kind: fix | refactor | perf` 默认直接进入调度队列，高风险重构可显式声明 `spec_review: true`。
2. **用 `allowed_paths` 收敛爆炸半径**：留空 `[]` 表示允许修改 `protected_paths` 之外的任意代码；填写具体目录或文件前缀后，越界修改会在提交与建 PR 前被直接拦截。
3. **显式放行测试修改（`authorized_protected_paths`）**：默认 `tests/`、`.github/`、`.forgecruise/` 处于受保护状态以防 Agent 篡改断言；确需同步更新测试时，在契约中精确声明允许放行的测试路径。
4. **用 `depends_on` 串联小步契约**：大需求拆分为多份聚焦的 Spec，调度器自动在依赖上游 `merged` 后拉起下游，并按 `path_overlap_policy` 规避同目录并发踩踏。
5. **标注 `owner` 与 `dispatch_mode`**：配合只读控制台顶部的项目、Owner 与集成分支筛选器，实现多成员清晰分工且保持零写接口。

---

## 四、四个 `Needs You` 人工介入节点处置指南

### 1. `spec_review_required`（前置方案审批）
- **触发时机**：`spec_review: true` 且尚未批准的契约被标记 `ready`。
- **处置命令**：审阅 `spec.md` 边界与验收条件无误后执行 `forgecruise spec approve <ID>`。

### 2. `path_boundary_violation`（路径越界拦截）
- **触发时机**：控制面在提交与建 PR 前扫描到未授权的 `protected_paths` 或超出 `allowed_paths` 的变更。
- **处置方式**：误改无关文件时在 `Scope & Non-Goals` 补充约束并执行 `forgecruise run retry <ID>`；若属合理范围扩充，由工程师更新 `spec.md` 的 `allowed_paths` / `authorized_protected_paths` 后再执行 `forgecruise run retry <ID>`。

### 3. `circuit_breaker_tripped`（自动修复熔断或 Git 冲突）
- **触发时机**：超出 `max_autofix_rounds`（默认 `2` 轮）、审查单调收敛停滞/震荡，或与 `target_branch` 存在真实 Git 合并冲突。
- **处置方式**：在只读控制台 `Runs` 视图或 `forgecruise run status` 排查根因，拆分过粗的 Spec 或细化指引后执行 `forgecruise run retry <ID>`（废弃任务执行 `forgecruise run abort <ID>`）。

### 4. `awaiting_pr_approval`（受保护分支合入把关）
- **触发时机**：路径守卫、零经验独立审查、确定性 `verify_cmd` 与托管检查全绿，且目标分支命中 `protected_branches`（如 `main`、`master`、`release/*`）。
- **处置方式**：在代码托管平台审批 PR（下次调度轮询自动合入并归档），或直接执行 `forgecruise pr approve <ID>`。

继续阅读：[架构与源码地图](codebase-map.md) · [Harness 自演进详解](harness-evolution.md) · [六篇双粒度实现导览](README.md#四六篇双粒度中文实现导览代码锚定ci-零漂移校验)。
