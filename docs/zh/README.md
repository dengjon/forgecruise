# ForgeCruise 工程师手册：第一性原理与架构导览

欢迎阅读 **ForgeCruise** 中文工程师导览。本目录专为研发团队提供从第一性原理出发的架构取舍解析、日常实战工作流与源码导航，配套单文件零外部依赖的离线可视化交互展板 [`docs/showcase.html`](../showcase.html)（支持在任意断网环境直接双击打开）。

---

## 一、第一性原理：为什么这样设计 ForgeCruise？

自主软件工程系统最容易陷入两个极端：要么退化为缺乏边界校验的脚本拼接（一旦 Agent 误改测试或卡在死循环就污染主干），要么过度设计出庞大的多层规划树、分布式租约锁和复杂的后台 CRUD 表单，导致工程师花在维护编排系统上的精力超过写代码本身。

ForgeCruise 回归软件工程的四个本质不变量：

### 1. 工程师掌管意图与边界，Agent 掌管执行闭环
工程师只需在 Git 仓内编写一份简明的 Markdown + YAML 契约（`specs/active/<ID>-<slug>/spec.md`），明确目标、验收条件与允许触碰的路径范围。标记 `ready` 后，ForgeCruise 自动分配隔离的 `git worktree`，驱动编码、拉取请求同步、独立代码审查、有界自动修复（默认最多 `2` 轮）与确定性验证命令，直至合入归档。

### 2. 最小化高杠杆人工介入（四个 `Needs You` 节点）
常规非受保护分支任务全程零打扰自动闭环；系统**仅在四个高杠杆决策点**请求工程师介入：
- **`spec_review_required`**：高影响变更（`kind: feat` 或显式 `spec_review: true`）在消耗模型算力前先由人工确认方案契约；
- **`path_boundary_violation`**：工作区变更未经显式授权触碰 `protected_paths`、触发硬性 `allowed_paths`/`test_integrity_mode` 拦截，或触发不可豁免的完整性红线（如 `spec_tampered`、`symlink_escape`、`untrusted_ignored_input`）；对宿主机本地可豁免暂停，支持内容寻址的 `forgecruise run approve-boundary <ID> --sha <FULL_SHA>` 无损续跑且绝不改写 `spec.md`；
- **`circuit_breaker_tripped`**：经历 `max_autofix_rounds` 轮自动修复后仍存在阻塞级审查缺陷、测试失败或真实 Git 冲突；
- **`awaiting_pr_approval`**：所有确定性校验与独立 AI 审查均已通过，针对受保护分支（`main`、`master`、`release/*`）等待最终人工 PR 审批。

### 3. 单一状态变更面 + 100% 只读精密 Web 工程控制台
所有状态写操作统一收敛到 **Git 文件、CLI 命令（`forgecruise ...`，包括无损边界豁免 `forgecruise run approve-boundary`，在守护进程持锁期间通过事务性 `control_intents` 队列交由单写者 `ConcurrentScheduler` 串行消化）与原生 GitHub/GitLab/Bitbucket PR**。Web 控制台（`web/`）被严格限定为 **100% 只读实时观测台**（SQLite 严格以 `mode=ro` 打开，仅暴露 `GET /api/*` 与带游标/纪元/`reset` 契约的单轮询器异步 `/api/events` SSE 推送，涵盖 `run.boundary_approved` 事件）：
- 彻底消除 Web 表单与本地 Git 契约之间的双写不一致问题；
- 无需在本地自托管控制台维护登录会话、CSRF 或乐观锁冲突弹窗；
- 当任何任务停在 `Needs You` 时，界面直接展示 `boundary_pause` 越界路径、宿主归属、不可豁免原因以及可一键复制的精确 CLI 命令。

### 4. Harness 诊断顾问与独立审查的认识论隔离
系统在运行期自动采集各阶段耗时分位数（`P50` / `P95`）与失败聚类，生成只读改进建议（绝不后台静默篡改配置或自发提代码 PR）；工程师可将高频修复经验提炼为仓内版本化的 YAML 规则（`specs/lessons/*.yaml`）。最核心的安全红线在于**认识论隔离**：激活态经验仅注入编码与自动修复环节，绝不注入独立代码审查环节（`AgentRunner.run_review` 从函数签名层面即不接收任何经验参数），从根源避免编码器与审查器共享同一提示词盲区。

---

## 二、核心架构减法清单

为了保持控制面的极致清晰与可维护性，ForgeCruise 明确排除了以下低收益复杂度：

| 舍弃的复杂机制 | ForgeCruise 的简洁替代方案 |
| --- | --- |
| 多层拆解树与双层火车分支状态机 | **`1 Spec = 1 Worktree = 1 PR`**，复杂特性直接通过 `target_branch` 与 `depends_on` 组合 |
| 运行期自动拓宽 `allowed_paths` | Spec 在运行期间严格不可变；采用解耦四层语义边界治理（安全红线 `protected_paths`、`verification_control_paths`、操作感知 `test_integrity_mode`、`allowed_paths_mode`、`dot_typo_roots` 与 `diff_stats`），既有项目默认 fail-closed 硬拦截、新脚手架默认 `[".github/", ".forgecruise/"]` + `advisory`/`audit`；越界时可通过宿主机本地 `forgecruise run approve-boundary` 内容寻址无损放行 |
| 第二冷工作区补丁导出回放 | 直接在任务隔离 `git worktree` 内以禁用 Hook（`-c core.hooksPath=/dev/null`）和清洗后的环境变量执行 `git diff` 校验与 `verify_cmd` |
| 分布式租约围栏代数 | 单写者 `ConcurrentScheduler` + `ProcessFileLock`（`fcntl.flock`）+ SQLite WAL（含 `control_intents`）+ `flock` 保护的 `fc/state` CAS 与临时 worktree 远端归档（零 `--autostash`） |
| 宿主机非沙箱 PoC 执行门控 | 两层只读收敛审查（冻结增量范围 + 分片与独立 Skeptic Verifier）配合确定性 `verify_cmd`，严禁审查期在宿主机运行未受沙箱隔离的 Agent 生成测试代码 |
| 自研 GitHub REST 协议栈 | 薄封装官方 `gh pr` CLI（`GitHubCLIAdapter`），配合零网络离线 `LocalGitAdapter` |

---

## 三、手册导航

1. **[实战工作流手册](workflow-guide.md)**：如何编写高质量 `Spec` 契约、拆解多任务依赖链、处理四个 `Needs You` 介入节点。
2. **[架构与源码地图](codebase-map.md)**：扁平化 `forgecruise/` 包与 `web/` 三视图控制台的模块职责、SQLite WAL 表结构及协议扩展点。
3. **[Harness 自演进详解](harness-evolution.md)**：遥测指标口径、失败聚类与只读建议生成逻辑、仓内 `Lessons` 生命周期与独立审查隔离机制。
4. **[离线可视化交互展板（`docs/showcase.html`）](../showcase.html)**：无需启动服务端、零外部网络依赖的单文件交互沙盘（含全景架构拓扑、动态工作流推演、源码下钻地图、四道门控管线模拟器与 Harness 闭环演示）。
