# ForgeCruise 工程师手册：第一性原理与架构导览

欢迎阅读 **ForgeCruise** 中文工程师导览。本目录作为代码锚定的单一中文架构文档源，提供第一性原理设计取舍、日常操作手册、AST 自动同步的源码地图，以及 6 篇双粒度源码导览（宏观主干 + 可展开微观实现细节）。配套的现代化本地交互式架构浏览器位于 `docs-app/`，同时保留轻量化零外链离线入口 [`docs/showcase.html`](../showcase.html)。

---

## 一、第一性原理：为什么这样设计 ForgeCruise？

自主软件工程系统最容易陷入两个极端：要么退化为缺乏边界校验的脚本拼接（一旦 Agent 误改测试或卡在死循环就污染主干），要么过度设计出庞大的多层规划树、分布式租约锁和复杂的后台 CRUD 表单，导致工程师花在维护编排系统上的精力超过写代码本身。

ForgeCruise 回归软件工程的四个本质不变量：

### 1. 工程师掌管意图与边界，Agent 掌管执行闭环
工程师只需在 Git 仓内编写一份简明的 Markdown + YAML 契约（`specs/active/<ID>-<slug>/spec.md`），明确目标、验收条件与允许触碰的路径范围。标记 `ready` 后，ForgeCruise 自动分配隔离的 `git worktree`，驱动编码、拉取请求同步、三层收敛独立审查、有界自动修复（默认最多 `2` 轮）与确定性验证命令，直至合入归档。

### 2. 最小化高杠杆人工介入（四个 `Needs You` 节点）
常规非受保护分支任务全程零打扰自动闭环；系统**仅在四个高杠杆决策点**请求工程师介入：
- **`spec_review_required`**：高影响变更（`kind: feat` 或显式 `spec_review: true`）在消耗模型算力前先由人工确认方案契约；
- **`path_boundary_violation`**：工作区变更越出 `allowed_paths` 或未经显式授权触碰 `protected_paths`（在提交和创建 PR 之前即被控制面拦截）；
- **`circuit_breaker_tripped`**：经历 `max_autofix_rounds` 轮自动修复后仍存在确认阻塞级审查缺陷、测试失败或真实 Git 冲突；
- **`awaiting_pr_approval`**：所有确定性校验与独立 AI 审查均已通过，针对受保护分支（`main`、`master`、`release/*`）等待最终人工 PR 审批。

### 3. 单一状态变更面 + 100% 只读精密 Web 工程控制台
所有状态写操作统一收敛到 **Git 文件、CLI 命令（`forgecruise ...`）与原生 Pull Request**。Web 控制台（`web/`）被严格限定为 **100% 只读实时观测台**（仅暴露 `GET /api/*` 与 `/api/events` SSE 推送）：
- 彻底消除 Web 表单与本地 Git 契约之间的双写不一致问题；
- 无需在本地自托管控制台维护登录会话、CSRF 或乐观锁冲突弹窗；
- 当任何任务停在 `Needs You` 时，界面直接给出可一键复制的精确 CLI 命令。

### 4. Harness 诊断顾问与独立审查的认识论隔离
系统在运行期自动采集各阶段耗时分位数（`P50` / `P95`）、误报过滤率与失败聚类，生成只读改进建议（绝不后台静默篡改配置或自发提代码 PR）；工程师可将高频修复经验提炼为仓内版本化的 YAML 规则（`specs/lessons/*.yaml`）。最核心的安全红线在于**认识论隔离**：激活态经验仅注入编码与自动修复环节，绝不注入独立代码审查环节（`AgentRunner.run_review` 从函数签名层面即不接收任何经验参数），从根源避免编码器与审查器共享同一提示词盲区。

---

## 二、核心架构减法清单

为了保持控制面的极致清晰与可维护性，ForgeCruise 明确排除了以下低收益复杂度：

| 舍弃的复杂机制 | ForgeCruise 的简洁替代方案 |
| --- | --- |
| 多层拆解树与双层火车分支状态机 | **`1 Spec = 1 Worktree = 1 PR`**，复杂特性直接通过 `target_branch`、`depends_on` 与 `spec promote` 组合 |
| 运行期自动拓宽 `allowed_paths` | Spec 在运行期间严格不可变；越界立刻暂停为 `path_boundary_violation` 交由工程师裁决 |
| 第二冷工作区补丁导出回放 | 直接在任务隔离 `git worktree` 内以禁用 Hook（`-c core.hooksPath=/dev/null`）和清洗后的环境变量执行 `git diff` 校验与 `verify_cmd` |
| 分布式租约围栏代数与外置消息队列 | 本地 `ProcessFileLock` 单写者 + SQLite WAL 持久化 + 孤儿分支 `fc/state` 乐观并发交接 |
| 自研 GitHub REST 协议栈 | 薄封装官方 `gh pr` CLI（`GitHubCLIAdapter`），配合零网络离线 `LocalGitAdapter` 及纯标准库 GitLab / Bitbucket 适配器 |

---

## 三、启动本地交互式架构浏览器（`docs-app/`）

想要以可视化拓扑图、双粒度代码锚点切片与 4 条真实运行轨迹回放来深入探索 ForgeCruise 源码，请先准备好本机 Python 3.12 虚拟环境（已安装本项目及 `pytest` 依赖，并确保 `git` 与 Node.js 22+ 在 `PATH` 中），随后在仓库根目录启动本地交互式浏览器：

```bash
source .venv/bin/activate
cd docs-app && npm install && npm run dev
```

若处于无法启动 Node 服务端的完全离线环境，也可以直接用浏览器打开单文件零外链入口页 [`docs/showcase.html`](../showcase.html) 查看五大架构域全景图与六大导览索引。

---

## 四、六篇双粒度中文实现导览（代码锚定，CI 零漂移校验）

每篇导览均采用**“宏观主干流程（6–8 步）+ 可展开微观实现下钻分支”**双粒度结构，所有源码符号与测试锚点均由 `docs-app/scripts/extract_explorer_data.py --require-tours` 在 CI 中实时核验：

1. **[01 · Spec 契约到合入归档的完整自主闭环与四道人工门控](tours/01-spec-lifecycle-and-gates.md)**：涵盖契约解析与三色 DFS 环检测、隔离工作树沙箱、进展感知超时续跑、路径边界守卫、`LocalGitAdapter` 无污染合入与归档。
2. **[02 · 三层收敛审查体系与“无复现，不阻塞”临时沙箱 PoC 门控](tours/02-convergent-review-and-poc-gate.md)**：涵盖认识论防火墙、工作树只读快照断言、大 Diff 分片、Skeptic 反驳、临时沙箱 PoC 退出码裁决矩阵与冻结增量单调收敛。
3. **[03 · 事件驱动并发调度器、排他规则与按分支串行化 Merge Queue](tours/03-concurrent-scheduler-and-merge-queue.md)**：涵盖 `ProcessFileLock` 互斥与 inode 保留、`ConcurrentScheduler` 无队头阻塞补位、SQLite `BEGIN IMMEDIATE` 原子认领、路径重叠排他、双信号量与试合并新鲜度守卫。
4. **[04 · 多项目控制面、双循环分阶段协作与跨平台 Git 交接通道](tours/04-multi-project-dual-loop-handoff.md)**：涵盖 `resolve_workspace` 五层配置覆盖、`RepoManager` 托管克隆、`WorkspaceDaemon` 配额隔离、Dispatch/Converge 双循环、`fc/state` 乐观并发锁与 GitHub/GitLab/Bitbucket 适配。
5. **[05 · 集成分支栈、多 Spec 协同交付与 Promotion 整体提升闭环](tours/05-integration-branches-and-promotion.md)**：涵盖共享 `feat/*` 集成分支供给与 `spec retarget`、`spec promote` 排空门控、`base_sync_strategy` 漂移校验、零经验整体审查与前端 `StacksDagView` 三分区投影。
6. **[06 · 只读工程控制台、Harness 诊断自演进与可选 Orca ADE 集成](tours/06-readonly-console-harness-and-orca.md)**：涵盖跨进程 SQLite WAL/SSE 扇出、OpenAPI 契约同步、三视图只读台、Harness 遥测与经验隔离注入，以及可选 Orca ADE 后端与原子 `--json` CLI 原语。

---

## 五、核心中文操作手册与自动同步地图

1. **[实战工作流手册](workflow-guide.md)**：单仓与多项目控制面初始化、编写高质量 `Spec` 契约、协作模式选型及四个 `Needs You` 节点的 CLI 处置清单。
2. **[架构与源码地图（AST 自动同步）](codebase-map.md)**：由 [`docs/zh/modules.yaml`](modules.yaml) 与 live AST 确定性生成的五大领域模块、符号、只读 `/api/*` 与 CLI 全量索引。
3. **[Harness 自演进详解](harness-evolution.md)**：遥测指标口径、失败聚类与只读建议操作流程、`specs/lessons/*.yaml` 三态策展与认识论隔离红线。
4. **[轻量化离线架构入口（`docs/showcase.html`）](../showcase.html)**：零外部 URL、开箱即看的静态架构全景图、导览地图与 `docs-app/` 启动指引。
