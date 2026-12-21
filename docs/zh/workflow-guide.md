# 实战工作流手册：编写 Spec 与处理四个 Needs You 节点

本文档面向日常使用 ForgeCruise 交付代码的工程师，梳理从初始化项目、编写契约到合入归档的标准操作闭环。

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

# 4. 执行单次同步编排（或运行 forgecruise run daemon 持续监听）
forgecruise run once --spec FIX-001

# 5. 若目标分支为受保护分支 main，人工确认后批准合入
forgecruise pr approve FIX-001
```

### 方式 B：独立多仓库控制面模式（推荐用于纯工具仓自举与多仓团队）

若希望目标代码仓保持 100% 纯净（零 `specs/` 与部署态配置污染），可建立独立控制面仓（如 `engineering-specs`）。执行 `forgecruise workspace init` 时，CLI 会自动写入 `.gitignore` 规则（`.forgecruise/state/`、`.forgecruise/local.yaml`、`*.pem`），并在不存在时生成初始 `README.md` 与 `AGENTS.md`（不覆盖已有文件，可用 `--no-docs` 关闭）：

```bash
# 1. 初始化多项目工作区（可选同步写入 github_app 元数据）
forgecruise workspace init --runner antigravity --host github \
  --app-id 123456 --installation-id 789012

# 2. 或使用 bot setup 一步持久化 github_app 配置并安全安装 chmod 600 私钥
forgecruise bot setup \
  --app-id 123456 --installation-id 789012 \
  --bot-name "forgecruise-bot[bot]" \
  --key-file /path/to/app.pem

# 3. 注册目标代码库并同步托管克隆
forgecruise project add my-service \
  --repo-url https://github.com/org/my-service.git \
  --default-branch main \
  --sync

# 4. 使用 -p/--project 驱动闭环（或在 projects/my-service/ 子目录下免 -p 执行）
forgecruise spec new fix normalize-cursor-parsing -p my-service --allowed-path app/
forgecruise spec ready FIX-001 -p my-service
forgecruise run once -p my-service --spec FIX-001
```

> **防误用护栏**：若目录已存在 `.forgecruise/workspace.yaml`，执行 `forgecruise init` 会以退出码 `1` 拒绝并提示改用 `forgecruise project add`；反之若目录已存在 `.forgecruise/config.yaml`，执行 `forgecruise workspace init` 也会以退出码 `1` 拒绝，防止单仓与多项目配置混用。

#### 标准多项目 Spec 控制面仓目录结构

```text
engineering-specs/
├── .gitignore                        # 自动忽略 .forgecruise/state/、.forgecruise/local.yaml、*.pem
├── README.md                         # 自动生成的控制面说明文档（不会覆盖已有文件）
├── AGENTS.md                         # 自动生成的控制面 Agent 规范护栏（不会覆盖已有文件）
├── .forgecruise/
│   ├── workspace.yaml                # 多项目共享配置（runner、host、github_app、路径/分支守卫）
│   ├── local.yaml                    # gitignored 本机覆盖配置（本地 repo_path 等）
│   └── state/                        # gitignored 托管克隆、worktree 与 SQLite WAL
└── projects/
    └── my-service/
        ├── config.yaml               # 单项目仓库地址、默认分支与 setup/verify 命令
        └── specs/
            ├── active/               # 进行中的 Spec 契约（<ID>-<slug>/spec.md）
            ├── archive/              # 已合入归档的 Spec 契约
            └── lessons/              # Git 持久化的工程教训（仅注入 Coding/Auto-Fix）
```

最小配置示例：

```yaml
# .forgecruise/workspace.yaml
projects_dir: projects
min_engine_version: "1.1.0"
runner: antigravity
host: github
github_app:
  app_id: 123456
  installation_id: 789012
  private_key_path: ~/.config/forgecruise/bot.pem
  bot_name: forgecruise-bot[bot]
```

```yaml
# projects/my-service/config.yaml
project_name: my-service
repo_url: https://github.com/org/my-service.git
default_branch: main
default_verify_cmd: "pytest -q"
```

在开发机设置 `export FORGECRUISE_WORKSPACE=/path/to/engineering-specs` 后，即使直接身处纯净目标代码仓中运行 `forgecruise spec list`，引擎也会依据 `git remote origin` 自动匹配对应项目。运行期间 `active` / `needs_human` 等高频状态仅保存在 SQLite WAL 中，`spec.md` 保持干净无未提交脏文件。

若希望在不改动当前仓库的前提下直观体验完整三视图 Web 控制台，可随时启动内置演示工作区：

```bash
forgecruise serve --demo-workspace
```

---

## 二、如何写好一份统一 Spec 契约

ForgeCruise 对所有任务类型采用**同一份契约结构**（位于 `specs/active/<ID>-<slug>/spec.md`），不设僵化的分类模板校验器：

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

1. **善用 `kind` 与 `spec_review` 的正交配合**：
   - `kind: feat` 默认开启 `spec_review: true`，防止需求尚未收敛就消耗大量编码与审查轮次；
   - `kind: fix | refactor | perf` 默认 `spec_review: false`，标记 `ready` 后直接进入自动调度队列；
   - 若某次重构涉及核心接口调整，可显式在头部声明 `spec_review: true` 强制前置人工把关。
2. **用 `allowed_paths` 收敛爆炸半径**：
   - 留空 `[]` 代表允许修改 `protected_paths`（默认 `tests/`、`.github/`、`.forgecruise/`）以外的任意业务代码；
   - 一旦填写具体目录或文件（如 `["forgecruise/api/"]`），Agent 只要触碰范围外文件就会在提交前被立即拦下。
3. **禁止 Agent 私自改测试偷跑（`protected_paths`）**：
   - 默认配置将 `tests/` 列为受保护路径，确保编码 Agent 不能通过删改既有断言让测试“假绿”；
   - 当某项需求确实需要新增或同步更新某个测试文件时，由工程师显式写入 `authorized_protected_paths: ["tests/unit/test_api.py"]` 精确放行该文件。
4. **用 `depends_on` 串联多步变更**：
   - 大需求拆分为多份小 Spec（例如 `FIX-001` 铺底数据结构 → `FEAT-002` 暴露只读接口），下游填写 `depends_on: ["FIX-001"]`。调度器只会在上游彻底 `merged` 后才拉起下游工作区。

---

## 三、四个 `Needs You` 人工介入节点处置指南

### 节点 1：`spec_review_required`（前置方案审批）
- **触发时机**：对 `spec_review: true` 且尚未批准的契约执行 `forgecruise spec ready <ID>`。
- **处置方式**：审阅 `spec.md` 的边界与验收标准，确认无误后执行：
  ```bash
  forgecruise spec approve <ID>
  ```

### 节点 2：`path_boundary_violation`（路径越界拦截）
- **触发时机**：控制面在提交与创建 PR 前扫描工作区（含未暂存与未跟踪的新文件），发现触碰了未授权的 `protected_paths` 或超出了 `allowed_paths`。
- **处置方式**：
  1. 若 Agent 确实误改了无关文件：在契约 `Scope & Non-Goals` 中补充明确约束，执行 `forgecruise run retry <ID>` 重新在干净工作区运行；
  2. 若该文件变更属于合理需求：由工程师编辑 `spec.md` 扩充 `allowed_paths` 或 `authorized_protected_paths`，再执行 `forgecruise run retry <ID>`。

### 节点 3：`circuit_breaker_tripped`（有界自动修复熔断或 Git 冲突）
- **触发时机**：经过 `max_autofix_rounds`（默认 `2` 轮）自动修复后，独立审查仍报出 `Blocker`/`Major` 问题、`verify_cmd` 仍返回非零退出码，或分支与 `target_branch` 发生真实 Git 合并冲突。
- **处置方式**：在 Web 控制台 `Runs` 视图查看每一轮审查发现与验证日志（或运行 `forgecruise run status`），定位根因后拆分过大的 Spec 或细化指引，执行 `forgecruise run retry <ID>`（若决定废弃该任务则执行 `forgecruise run abort <ID>`）。

### 节点 4：`awaiting_pr_approval`（受保护分支合入把关）
- **触发时机**：路径守卫、独立代码审查（0 Blocker / 0 Major）以及确定性 `verify_cmd` 与托管检查全部通过，且目标分支命中 `protected_branches`（如 `main` 或 `release/*`）。
- **处置方式**：
  - 在 GitHub 模式下可直接前往对应 PR 页面点击 Approve，下次 `run once` 或 `daemon` 轮询将自动完成 Squash Merge 并把契约归档至 `specs/archive/`；
  - 或直接在终端执行：
    ```bash
    forgecruise pr approve <ID>
    ```

关于底层模块如何实现上述状态跃迁，请继续阅读 [架构与源码地图](codebase-map.md)。
