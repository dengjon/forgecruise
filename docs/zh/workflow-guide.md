# 实战工作流手册：零配置 Solo（L0）与统一 Spec 契约（L1–L4）

本文档面向日常使用 ForgeCruise 交付代码的工程师，按渐进式路径梳理从 **L0 零配置本地 Solo** 到 **L1–L2 单仓 Spec** 与 **L3–L4 多仓控制面** 的标准操作闭环。

---

## 零、L0 零配置 Solo 快速上手（零仓内配置文件）

在任意已有至少一次提交的本地 Git 仓库中，无需运行 `forgecruise init`，也无需创建 `.forgecruise/` 或 `specs/`，直接执行五条核心动词：

```bash
# 1. 在隔离 worktree 中执行编码 -> 冻结提交 -> 路径/测试防篡改守卫 -> 0-Lessons 独立审查 -> 冻结验证
forgecruise do "为游标解析补充空字符串边界校验，并新增独立单元测试"

# 2. 对账中断任务并查看当前仓库的 Solo 任务列表（加 --all 查看已合入/已丢弃任务）
forgecruise tasks

# 3. 检视精确锚定 base_sha..head_sha 的完整补丁或统计摘要
forgecruise diff SOLO-001 --stat

# 4. 零漂移快速前推合入本地分支（必须显式指定任务 ID；拒绝 SIMULATED 与任何漂移/冲突）
forgecruise merge SOLO-001

# 5. 或安全丢弃未合入任务的 worktree、临时分支与独立缓存（若存在手动未提交改动需加 --force）
forgecruise drop SOLO-001
```

### L0 核心安全契约与防假绿机制

1. **仓外版本化状态与跨 worktree 锁域**：全部任务回执（`schema_version: 1`）、信任记录（`trust.json`）、锁文件（`repo.lock` 与 `locks/<ID>.lock`）、隔离 `worktrees/` 及独立 `caches/` 均保存在 `~/.local/state/forgecruise/repos/<sha256(git_common_dir)[:16]>/`（`0o700` 目录、`0o600` 原子写文件，支持 `FORGECRUISE_SOLO_STATE_DIR` 覆盖）。主仓库与关联 `git worktree` 自动共享同一 `git_common_dir` 锁域，禁止在活跃锁持有期间丢弃或合入任务。
2. **显式 Trust Gate 与同 UID 边界**：仓库内自动探测的验证命令（如 `pyproject.toml`、`package.json`、`Makefile`）及自动审批执行器（`agy`）在交互终端会通过 `stderr` 明确展示来源、命令与模型提供方并询问 `[y]es / [a]lways / [N]o`；在非 TTY/CI 或 `--json` 模式下默认 **fail-closed**，必须显式传入 `--trust-repo` 或匹配已持久化的 `trust.json` 指纹。同时请牢记：验证命令仍在本地同 UID 下执行，批准前务必核对命令内容。
3. **`--allow` 与 `--authorize-protected` 严格分离 + 操作感知测试防篡改守卫**：
   - `--allow <path>` 仅收敛允许修改的业务范围，**绝不**绕过 `protected_paths`（默认 `.github/`、`.forgecruise/`）；修改受保护路径必须显式传入 `--authorize-protected <path>`。
   - 新增测试文件（Git 状态 `A`）默认放行并单独记录在 `added_test_files`；修改/删除既有测试文件或改动验证控制文件（`pyproject.toml`、`pytest.ini`、`conftest.py`、`package.json`、`Makefile`、`vitest.config.*`、`jest.config.*` 等）会立即阻断为 `TEST_TAMPER_BLOCKED`，且**绝不执行**被篡改的验证脚本。
   - 对 Python 验证命令启用 `check_python_import_shadowing` 前置校验，阻止 `.venv` 可编辑安装指向主仓导致误报“假绿”。
4. **零漂移 `ff-only` 合入与两阶段崩溃恢复**：
   - `do` 严格从本地 `refs/heads/<base_branch>` 尖端拉出分支（即使本地已超前 `origin`），`merge` 仅本地快进且绝不私自推送 `origin`。
   - 遇到主分支前进（漂移）、切换分支或 detached HEAD、主工作区存在暂存/未暂存改动、未跟踪文件或 `.gitignore` 忽略文件碰撞（`--no-overwrite-ignore`）、或存在 `MERGE_HEAD`/`REBASE_HEAD` 时，全部 fail-closed 拒绝合入，逐字节保全主工作区并保留隔离 worktree。
   - 遇到 `SIGINT` 时通过进程组与 Linux subreaper（`_supervise.py`）清理所有后台孙进程并释放单任务 `flock`；若在 `git merge --ff-only` 推进本地分支后、清理 worktree 前发生崩溃，下次运行 `forgecruise tasks` 会依据 Git 祖先事实对账为 `MERGED`（`cleanup_pending=true`），再次执行 `forgecruise merge <ID>` 即可幂等完成清理。
5. **双层活性超时模型与可选总预算（`--timeout`）**：
   - L0 Solo 与全引擎统一采用“活性无输出看门狗 + 宽松阶段安全上限”模型：默认 `agent_idle_timeout_sec: 1200s`、`verify_idle_timeout_sec: 1800s`（设为 `0` 关闭），阶段安全上限默认 `coding: 14400s`、`review: 7200s`、`verify: 7200s`（最高支持 `86400s`），并移除默认的 `3600s` 总墙钟硬限制。
   - 不传 `--timeout` 时，各阶段仅按各自活性看门狗与安全上限运行，`stderr` 心跳仅显示已耗时（`elapsed=...s`）而不展示虚假倒计时；显式传入 `--timeout <秒>` 时，各阶段上限按 `min(阶段上限, 剩余总预算)` 收敛并展示总预算倒计时。
   - 验证阶段严格依据类型化超时标记判定超时（绝不将测试框架内部返回的退出码 `124` 误判为 ForgeCruise 验证超时），在编码、自动修复、审查与验证的 `needs_attention` 诊断中精确保留 `idle` / `ceiling` / `total_budget` 原因，且验证超时直接进入 `needs_attention` 而不消耗 Auto-Fix 轮次。

### 真实执行器烟雾基准检查清单（`codex` 0.178+ / `agy`）

切勿将离线 `--agent mock` 或 fake-CLI 确定性测试的耗时当作真实模型收敛时间。在升级本地真实执行器或验证新仓库时，按以下清单实测并记录真实指标：

1. **能力探测与环境健康**：确认 `codex --version`、`codex exec --help`（编码参数在 Codex `0.178+` 使用 `--approve-for-me`、旧版 `0.105–0.177` 使用 `--full-auto`，只读审查单独使用 `--sandbox read-only` 及探测到的可选参数）或 `agy --version`（`1.6.x`）/ `agy --help`，并运行 `forgecruise doctor --json`。
2. **有界真实任务实测（编码 + 独立审查 + 真实测试）**：
   ```bash
   forgecruise do "新增一个纯函数工具并补充覆盖正常与边界输入的全新单元测试" \
     --agent codex --trust-repo --json
   ```
   如实记录端到端 `duration_ms`、`review_rounds`、`autofix_rounds`、`added_test_files`、`touched_existing_test_files` 与最终 `status`；若同时评测 `agy`，先验证非 TTY 缺失 `--trust-repo` 时正确返回 `trust_required`，再单独记录 `agy` 的真实耗时与收敛表现。
3. **合入与零残留复核**：运行 `forgecruise diff <ID> --stat` 与 `forgecruise merge <ID> --json`，确认主仓 `git status --porcelain == ""`、`git worktree list` 仅剩主工作区且未向纯净目标仓写入 `.forgecruise/`。

---

## 一、进阶上手：单仓 Spec 模式（L1–L2）与多项目控制面模式（L3–L4）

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

# 4. 使用 -p/--project 驱动单项目，或使用 --all-projects 统筹全工作区
forgecruise spec new fix normalize-cursor-parsing -p my-service --allowed-path app/
forgecruise spec ready FIX-001 -p my-service
forgecruise run once -p my-service --spec FIX-001

# 5. 在共享主机上启动全工作区守护进程与只读团队控制台
forgecruise run daemon --all-projects
forgecruise serve --host 0.0.0.0 --port 8787
```

### 方式 C：三种协作模式与双循环（Solo / 共享主机 / 混合分阶段）

无需修改 Spec 编写方式，ForgeCruise 可平滑演进至团队协作：

| 协作模式 | 拓扑说明 | 典型启动命令 |
| --- | --- | --- |
| **单人模式（Solo）** | 个人开发机以 `worker_role: all` 运行单仓或本地多项目工作区。 | `forgecruise run once` / `forgecruise run daemon` |
| **共享主机模式（Shared-Host）** | 一台团队服务器统一托管 GitHub、GitLab 与 Bitbucket（Cloud / Server）多仓库，配合只读团队控制台与反向代理/内网 SSO。 | `forgecruise run daemon --all-projects` + `forgecruise serve` |
| **混合分阶段模式（Hybrid Split-Stage）** | 工程师本机运行轻量 **Dispatch 内循环**（`--role dispatch --owner me`）完成编码、路径守卫与快速验证，通过无平台锁定的孤儿分支 `fc/state` 交接；共享主机运行 **Converge 外循环**（`--role converge --all-projects`）执行独立审查、完整 CI 校验与合入。 | 本机：`forgecruise run daemon --all-projects --role dispatch --owner me`<br>服务器：`forgecruise run daemon --all-projects --role converge` |

> **跨平台 `fc/state` 交接与远端归档安全**：开启 `handoff_mode: git_state` 后，每次 `fc/state` 认领与写入均受 OS 级 `fcntl.flock` + Git CAS 保护；远端控制面归档在独立临时 detached worktree 中完成推送并无条件销毁（零 `git pull --autostash`，不触碰工程师本地工作区）。本机 Dispatch 即使在未创建 PR 前熔断失败，也会将 `executor_host`、`gate`、`reason` 与 `error_excerpt` 写入 `fc/state`，共享只读 Web 控制台（SQLite `mode=ro`）与单轮询器异步 `/api/events` SSE 会直接展示该失败与恢复命令。
>
> **共享主机项目级 Webhook 唤醒与归属人感知通知**：在本机 `.forgecruise/local.yaml` 中启用 `webhook_trigger`（或配合 `--webhook-listen`）后，已验签且长度受限的 GitHub、GitLab、Bitbucket Server（`pr:*`/`repo:*`，不含 `pr:comment`）及 Bitbucket Cloud Webhook 会提取拒绝 `file://`/本地路径、去除凭证并兼容端口与 `/scm/` 前缀的 `WebhookWakeupHint`，使多项目守护进程即时拉取并调度命中项目，同时保持独立单调周期全量扫描时钟、保留未采样静默项目的队列停滞计时器、每次 tick 全局消费 `control_intents`，并在畸形 JSON、歧义、部分未命中或超过 64 条上限时安全回退为全工作区扫描。`notifications` 输出的 `NotificationEvent` 新增脱敏可选字段 `"spec_owner"`（按事件隔离读取 SQLite `specs_index`，缺失或查库异常时静默退化为 `null`），通过既有 `WebhookSink` HTTP JSON 与 `CommandSink` stdin JSON 投递给外部告警路由（不改变 `OrcaBotSink` 路由行为）。

### 集成分支与 Promotion Spec（多 Spec 协同交付）

当多个 Spec 面向同一共享集成分支（如 `feat/multi-mode-collab`）协作开发时：
1. 在子 Spec 中声明 `target_branch: feat/multi-mode-collab` 与可选 `base_branch: main`（自动创建远端集成分支），或使用 `forgecruise spec retarget <ID...> --target-branch feat/multi-mode-collab --base-branch main` 原子重定目标；
2. 使用 `forgecruise spec promote feat/multi-mode-collab --into main --merge-strategy merge` 生成 **Promotion Spec**（`promote_from: feat/multi-mode-collab`）；
3. 默认 `wait_for_branch_specs: true` 会等待该集成分支下所有未关闭子 Spec 合入，按 `base_sync_strategy`（`trial_merge` / `merge_base` / `none`）验证目标分支漂移，并执行零经验注入的整体集成审查（`integration_review: true`）后统一合入 `main`。

### 统一跨执行器 `(model, effort)` 阶段配置与超时续跑

- **统一阶段模型与推理强度**：支持在 `workspace.yaml`、`config.yaml`、`local.yaml` 或环境变量中配置 `coding_model`/`coding_effort`、`review_model`/`review_effort`、`converge_model`/`converge_effort` 以及 `review_policy.skeptic_verifier_model`/`review_policy.skeptic_verifier_effort`（推理强度取值 `none | low | medium | high | xhigh | max`），也支持在单份 `spec.md` frontmatter 中用 `coding_model`、`coding_effort`、`review_model`、`review_effort` 按需覆盖，控制面会将其统一映射至 `agy`、`codex` 与 `orca`。
- **双层活性看门狗、宽松安全上限与类型化 `verify_timeout`**：子进程执行采用“活性无输出看门狗 + 有限安全上限”双层模型——仅在读取到非空 `stdout`/`stderr` 字节时刷新无输出计时器（`agent_idle_timeout_sec: 1200`、`verify_idle_timeout_sec: 1800`，设为 `0` 关闭并无损持久化），安全上限放宽至 `coding_timeout_sec: 14400`（4 小时单阶段截止时间）、`review_timeout_sec: 7200`（2 小时，按单次审查调用计）、`verify_timeout_sec: 7200`（2 小时，均可配置 `30..86400s`），并支持通过配置、单份 `spec.md` frontmatter 或环境变量（`FORGECRUISE_CODING_TIMEOUT_SEC`、`FORGECRUISE_REVIEW_TIMEOUT_SEC`、`FORGECRUISE_VERIFY_TIMEOUT_SEC`、`FORGECRUISE_MAX_CODING_CONTINUATIONS`）覆盖。编码与自动修复阶段全程共享单一单调截止时间（信号量放行后剩余不足 `30s` 拒绝启动），仅在空闲超时、剩余预算 `>= 30s`、进程清理确认、路径边界完好且工作区 `git diff` 产生新进展时在 `max_coding_continuations`（默认 `2` 次）上限内自动续跑，绝不续期硬上限；全量验证、快速预检与试合并验证超时均记录类型化 `verify_timeout`（区分 `idle` 与 `ceiling`）并直接进入 `Needs You` 暂停，不浪费自动修复轮次。

### 统一发现审查、独立质疑与多席盲审 Council（`review_policy`）

ForgeCruise 在严格保持 **零经验注入** 与 **只读工作区校验**（`snapshot_worktree_state`）的前提下，通过 `review_policy` 提供统一发现审查与误报过滤能力（已彻底移除宿主机非沙箱 PoC 执行门控，并退役旧版按字节分片与 `FINAL_BLOCKER_AUDIT` 开关）：

1. **统一发现审查与冻结增量范围（`scope_policy: frozen_delta`）**
   - Round 0 基于锚定 diff 与变更清单执行统一发现审查；从第 1 轮自动修复复审起，`scope_policy: frozen_delta` 仅允许阻塞性结论针对 Round 0 冻结的 Issue Ledger 未解决项（`origin_finding_id` 或规范指纹匹配）或本轮新增改动文件 `delta_changed_files`，对未触碰文件的越界阻塞项确定性降级为 `minor`（`disposition: downgraded_out_of_scope`），并由后端计算权威 `ReviewFinding.delta`（`new`/`open`/`recurred`/`fixed`/`escalated`）与 `previous_severity` 供前端直接渲染。
2. **可选独立 `SKEPTIC_VERIFY` 误报裁决与多席盲审 Council（`review_policy.council`）**
   - `skeptic_verifier_mode`（`auto | off | blocking_only | all`，可选配独立无头 `skeptic_verifier_runner` 及统一 `skeptic_verifier_model` / `skeptic_verifier_effort`）：以对抗视角核验每条阻塞发现的代码事实依据，将误报降级为 `minor`（`disposition: refuted_by_verifier`），且严禁反向升级严重度或凭空新增发现；
   - 在受保护目标分支与 Promotion PR 上，可通过 `review_policy.council`（`mode`、`seats`、`max_parallel_seats`、`on_protected_branches`、`on_promotion`、`auto_detect_peer_runner`、`unavailable_seat_policy`、`members`）运行跨执行器/模型的多席盲审 Council 与独立 Judge 裁决。

### 结构化 PR 报告、模板与零安装 CI 校验（`pr_report`）

ForgeCruise 在人工提交与自动 PR 中采用统一的 8 段式证据驱动报告结构（`Summary (ELI5)`、`Problem & Why`、`What Changed`、`Visual Proof`、`Verification & Testing`、`Performance`、`Risk & Rollback`、`Review & Checklist`）：

- **仓库模板与极速校验**：`.github/pull_request_template.md` 提供标准模板，`.github/workflows/pr-description.yml` 仅稀疏检出纯标准库模块 `forgecruise/pr_report.py` 并运行 `python3 forgecruise/pr_report.py --check`（零 `pip install`），拒绝缺失、空白或占位回答（`N/A`、`None`、`TODO`、未写完的 `None, because` 等），同时自动忽略代码块与 HTML 注释。目标仓库可通过 `forgecruise init --pr-template` 按需生成该模板（绝不覆盖已有文件）。
- **控制面权威与两阶段诚实刷新**：默认 `pr_report.format: structured`（可在配置中设为 `minimal` 回退极简模式）。审查前首次同步 PR 时诚实展示 `Pending` 状态；收敛阶段审查与验证全部通过后，控制面在不重新推送（`force_push=False`，正文编辑仍可能触发描述校验）的前提下将 PR 正文刷新为最终通过证据（含 Promotion PR 的 `Included Specs` 汇总表与零 `<!-- forgecruise:... -->` 遗留注释）；即使刷新遇到瞬时远端错误也仅记录 `pr.body_refresh_failed` 事件，不会阻断已通过的运行。
- **可选非权威编码摘要**：编码 Agent 可在 stdout 末尾输出可选 `forgecruise-pr-notes` JSON 块补充自然语言说明（严禁在 worktree 落盘报告文件），且经过密钥脱敏与 HTML 清理；改动文件统计、路径审计、`verify_cmd` 结果、CI 状态与独立审查结论（`0 Lessons injected`）始终由控制面确定性渲染，编码摘要绝不注入独立审查提示词。

### GitLab 与 Bitbucket 托管配置（`host_auth`）与可选提交状态回写（`publish_commit_status`）

除 GitHub（`gh` + `github_app`）外，可在 `workspace.yaml` 或 `projects/<id>/config.yaml` 中设置 `host: gitlab` 或 `host: bitbucket` 并配置 `host_auth`（含 `provider`、`flavor: cloud | server`、`api_base_url`、`token_env`/`token_file` 与严格隔离的 `human_token_env`），在同一工作区内混合托管多平台仓库。

若希望将控制面验证结果作为非致命展示遥测回写到 GitHub、GitLab、Bitbucket（Server / Cloud）或 Local 的提交状态中，可在受跟踪配置（含 `workspace.yaml` `defaults`）中按需开启：
- `publish_commit_status: true`（默认 `false`，对既有项目零行为变更）；
- `commit_status_context: "forgecruise/verify"`（严格安全标识符 `^[A-Za-z0-9._:/-]+$`，最长 128 字符）；
- `publish_pending_commit_status: false`（可选开启，仅在 `head_sha` 确认推送后发布 `pending`，推送前自动抑制）。

控制面严格在**确认远端分支推送之后、首次轮询远端 PR 检查之前**（以及 `trial_merge_verify` 完成时）发布带脱敏截断元数据（`target=<branch> base=<target_sha[:12]> profile=<name>`，兼容 GitHub 140 字符上限）的终态 `success`/`failure`（同 SHA 重试通过会自动覆盖先前自发 `failure`），绝不从 `fast_verify_cmd` 发布终态 `success`；所有托管平台检查汇总仅按协议精确键排除自身 `PENDING`/`INPROGRESS` 条目（Bitbucket 按 `key`、GitHub 仅按 `StatusContext.context` 绝不过滤 `CheckRun`、GitLab 先按最新 `id` 去重再按提交状态 `name` 绝不过滤独立 pipeline、Local 合并 `local_prs` 与 `local_commit_statuses`），绝不忽略失败、未知状态、拉取错误或外部 CI 检查；提交状态 RPC 瞬时异常仅记录脱敏告警与 `run.commit_status_failed` 事件，不会阻断收敛流程。

### 只读 Gitlink 锚定 Submodule 装配与本机可信镜像（`submodules` / `submodule_mirrors`）

若目标仓库包含 Git submodule，可在受跟踪配置（`workspace.yaml` / `config.yaml`）中设置 `submodules: init` 或 `submodules: recursive`（默认 `none`，零额外 Git 调用），并在 gitignored 的 `.forgecruise/local.yaml` 中通过 `submodule_mirrors` 将规范相对子模块路径映射为本机绝对路径 Git 镜像（支持普通仓或 bare 仓，拒绝相对路径、`..`、符号链接与控制字符，且禁止写入受跟踪配置；多项目层级叠加支持用 `{}` 显式清空继承映射）：

- **严格按 `160000` Gitlink OID 锚定且 Fail-Closed**：控制面通过 `git ls-tree -r -z` 发现子模块（`recursive` 模式限定最大深度 `max_depth=4` 并校验祖先 OID 环路），全程禁用 Git hooks 与 `ext::` 协议，仅从 `submodule_mirrors` 解析且绝不回退到 `.gitmodules` 远端 URL；缺失镜像或缺失目标 OID 时立即 fail-closed。
- **编码工作区与无 `.git` 隔离验证双形态**：编码 worktree（含 `GitWorktreeSandbox` 与 `OrcaWorktreeSandbox`）在工作区内部独立 detached 检出目标 OID（避免竞争共享 `.git/modules`）；独立验证与试合并检出（`_verification_checkout`、`run_detached_trial_merge_verify`，并在目标分支推进 gitlink 时于试合并提交后重新装配）则通过 `git archive` 导出零嵌套 `.git` 的纯净源码树，确保 `docker_run` 容器验证零 `.git` 泄漏。
- **守卫、指纹与环境诊断**：Agent 对子模块或 `160000` gitlink 的任何修改仍被非豁免守卫 `UNSUPPORTED_GIT_ENTRY` 阻断；`submodules` 模式计入验证指纹（本机镜像路径不影响跨主机复用）；开启后运行 `forgecruise doctor` 会自动校验每个 `submodule_mirrors` 路径是否存在且为有效 Git 仓库。

### 宿主机计算的差异清单（`FORGECRUISE_CHANGED_FILES_FILE`，Schema v1）

为使基于差异的验证脚本在无 `.git` 的 `docker_run` 容器（以及 `host` 与 `docker_exec`）中安全运行而不削弱 `.git` 屏蔽或验证复用语义，ForgeCruise 在宿主机基于锚定提交（禁用 hooks 的 `git diff --raw --no-renames --ignore-submodules=none -z` 与 `git merge-base --all`）原子生成只读 JSON 清单并在 `finally:` 中无条件清理：

- **三类独立差异视图**：清单（`schema_version: 1`）显式区分 `source_changes`（`merge_base..head` 候选改动）、`target_drift`（`merge_base..target` 目标分支漂移）与 `tested_tree_diff`（`target..tested_tree` 实际被测树差异，附带 `tested_tree_oid`、`merge_base_sha`、`target_sha`、`head_sha`、`verify_stage`、`verify_profile`、`target_branch`）。
- **Fail-Closed 消费铁律**：当验证运行在脏工作树、非 Git 目录、缺少 `target_sha`、merge-base 为零或多个、或遇到不支持的 Git 状态/diff 错误时，控制面诚实标记 `complete: false` 并将不可证明的差异数组置为 `null`（绝不伪造 `[]`）。**下游 `verify_cmd` 脚本在 `FORGECRUISE_CHANGED_FILES_FILE` 未设置、文件不存在/不可读、JSON 非法或 `complete != true` 时，必须回退执行全量验证。**
- **跨执行器投递**：`host` 导出宿主机临时清单路径（临时路径不计入 `verify_env_equivalence_snapshot`）；`docker_run` 保留 `/run/fc-meta/changed-files.json`（拒绝与 `workdir`、`cache_mounts` 或 `extra_ro_mounts` 重叠），在可遍历临时目录中以 `0444` 只读挂载 `:ro` 并在 `0600` `--env-file` 中导出该路径，同时保持 `<workdir>/.git:ro` 屏蔽不变；`docker_exec` 在经 `resolve_verified_docker_exec_workdir` 校验的 `verify_scratch_root` 同级临时目录落盘、导出容器内映射路径并在 `finally:` 清理，且保持零复用策略不变。

### 按槽位隔离的验证缓存挂载（`cache_mounts[].scope`）与 `FORGECRUISE_VERIFY_SLOT_ID`

为在高并发验证场景下安全复用 CMake、Cargo、Gradle、Bazel 等增量构建缓存而不引入构建工具耦合，`GitWorktreeSandbox` 在每次验证尝试获取 `verify_semaphore` 后按最小空闲非负整数（`0, 1, 2, ...`）分配确定性槽位 ID，并在 `finally:` 中先于 `verify_semaphore` 释放（包含瞬时重试退避期间），同时将该变量排除在 `verify_env_equivalence_snapshot` 之外，并向 `host`、`docker_run` 与 `docker_exec` 统一导出 `FORGECRUISE_VERIFY_SLOT_ID`（剥离宿主机伪造值）：

- **`verify_executor.cache_mounts[].scope`（`shared` | `per_slot`，默认 `shared`）**：`shared` 完整保留既有 `<cache_root>/<name>` 布局与字节一致指纹；`per_slot` 严格落在保留前缀 `<cache_root>/.per-slot/<name>/...` 下（使用显式 `verify_cache_dir` 时附加按 `state_dir` 哈希隔离的 `proj-<project_id>-<state_hash>` 或 `ctx-<state_hash>` 命名空间，最终挂载 `slot-<id>`），杜绝与 `shared` 挂载、跨项目或同 `project_id` 不同工作区之间的路径重叠，并对每一级路径执行无符号链接与根目录约束校验。
- **预写持久化槽位隔离标记（防未确认清理污染）**：`DockerRunVerifyExecutor` 在启动 `docker run` 前为每个 `per_slot` 挂载在容器挂载目录之外原子写入 `0600` 预写标记 `<per_slot_base>/.slot-<id>.quarantined.json`（含 `container_name`、`nonce`、`slot_id`；任一写入失败即回滚已写标记并拒绝启动），仅在容器正常退出或 `_confirm_container_cleanup` 确认容器不存在后删除。若清理未确认或进程被强杀，标记跨进程持久保留，后续运行（含新启动的 `forgecruise run once`）会通过 `docker inspect` 检查容器：确认不存在则自动清理并复用槽位，否则立即 fail-closed 并提示 `docker rm -f <container_name>` 恢复命令。`forgecruise doctor` 会以只读方式探测 `per_slot` 挂载（含 `slot-0` 与残留隔离标记）并输出 `scope`。

### Orca ADE 集成与原子化 CLI 原语（可选扩展）

ForgeCruise 默认零外部 ADE 依赖；在安装 Orca 等 Agentic Development Environment 的开发机上，可通过两种互补方式接入而不牺牲控制面确定性：

1. **方式 A：轻量级混合 Orca 后端（推荐用于本机自动 Dispatch 内循环）**
   在 gitignored 的 `.forgecruise/local.yaml` 中配置 `sandbox: orca`、`runner: orca` 以及独立无头审查后端 `review_runner: antigravity`（或 `codex`）：
   - `OrcaWorktreeSandbox` 在后台创建受 Orca 追踪的 worktree（不抢占焦点，绝不调用 `orca open`，并在 Linux 端安全解析 `orca-ide` 避免误触 GNOME `/usr/bin/orca`），并通过非阻塞的 `OrcaWorktreeObserver`（实现 `WorktreeObserver` 协议）同步卡片状态（`in-progress` / `in-review` / `completed`）、通过 `orca reference add` 挂载 GitHub/GitLab/Bitbucket PR/MR 链接，并在触发 `Needs You` 时点亮 `--unread` 侧边栏提醒；
   - `OrcaAgentRunner` 聚焦 **Coding/Auto-Fix 专用**：让编码与自动修复在同一个可见 Orca Chat 会话（`session_ref`）中连续执行并遵循统一的 `(coding_model, coding_effort)` 配置，熔断时工程师可即时接管；独立审查始终运行在无头 OS 沙箱子进程（`review_runner: antigravity | codex`，零经验注入）中；
   - 运行 `forgecruise doctor` 时会自动检查 Orca CLI 解析结果与 `orca status --json` 运行时健康度。
2. **方式 B：ADE 无关的原子化 `--json` CLI 原语与零 Token 定时调度**
   任意交互式 ADE 会话（Orca、Cursor、Claude Code、Codex）均可直接调用单阶段确定性治理原语：
   - `forgecruise spec claim <ID> [--ade-provider orca --workspace-ref <ref> --session-ref <id>] --json`（校验就绪状态与依赖、在 `fc/state` 认领并返回契约、`spec_sha`、分支名与匹配经验）；
   - `forgecruise check paths <ID> --worktree <dir> --json`（路径边界守卫，干净返回 `0`，越界返回 `1`）；
   - `forgecruise verify <ID> --worktree <dir> [--stage dispatch|converge] --json`（脱敏环境执行 `verify_cmd`）；
   - `forgecruise review <ID> --worktree <dir> [--runner antigravity|codex] --json`（零经验独立审查 + 只读 worktree 校验）；
   - `forgecruise pr handoff <ID> --worktree <dir> --json`（提交前路径守卫 -> Bot 推送/建 PR -> 发布 `ready_for_converge`，越界时零提交并发布失败信封）；
   - `forgecruise run precheck [--role dispatch --owner me --all-projects] --json`（零 Token、无副作用就绪探测：有可执行任务退出 `0`，空闲退出 `1`，可直接作为 `orca-ide automations create --precheck ...` 门控条件）。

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
2. **用解耦四层语义边界（`boundary_policy`）平衡安全红线与工程吞吐**：
   - **第 1 层（硬安全边界）**：`protected_paths` 始终在提交前硬拦截（除非在 `authorized_protected_paths` 中显式授权）；`verification_control_paths`（如 `conftest.py`、`pytest.ini`、`pyproject.toml`、`vitest.config.*`、`setupTests.*` 等测试框架与验证控制文件）始终被确定性标记并送入零经验独立审查；
   - **第 2 层（操作感知测试完整性 `test_integrity_mode`: `audit` | `hard` | `off`）**：基于 `test_paths`（默认 `tests/`、`web/src/**/*.test.*`、`**/*.spec.*`）区分**新增测试文件（允许）**与**修改/删除既有测试文件**——在 `audit` 模式下交由零经验独立审查重点审计是否弱化断言（产出 `test_integrity` 发现），在 `hard` 模式下未经授权则 fail-closed 拦截至 Gate #2；
   - **第 3 层（语义范围 `allowed_paths_mode`: `hard` | `advisory`）**：`hard` 模式下触碰 `allowed_paths` 之外的文件会暂停至 Gate #2；`advisory` 模式下 `allowed_paths` 作为范围提示，越界路径（`advisory_outside_allowed`）进入零经验独立审查执行 `scope_drift` 审计。在 `advisory` 模式下，`path_overlap_policy: defer` 仍提供尽力而为的粗粒度并发防冲突，真正的合入正确性由 `MergeQueue.land()` 的乐观锁外 `trial_merge_verify` 配合短持锁复核与失败裁决兜底——慢速试合并验证在 `merge_branch` 分支锁外针对锚定提交执行（至多 3 次启动，不阻塞同分支兄弟 Spec 合入），通过后短持锁校验规范 `TrialMergeKey`（含 `target_sha`、`head_sha`、`forced_verify_profile`、`spec_sha`、`trial_tree_oid` 与 `envelope_digest`）再原子执行 `reserve_merge`、工作区清理与合入；锁外失败也会短持锁裁决，优先处理外部已合入、`HOLD`/`SET_VERIFY_PROFILE`、授权与取消信号，并在目标分支已推进时丢弃过时失败日志重试，避免基于陈旧目标误触发 Auto-Fix；
   - **第 4 层（体量预算遥测）**：记录 `diff_stats`（文件数、增删行、二进制文件数及 `exceeds_budget` 警告，默认阈值 `max_files_warning: 25`、`max_lines_warning: 1200`）；
   - **Fail-Closed 迁移 vs 新脚手架默认值**：存量项目未配置 `boundary_policy` 时保持既有硬策略（`protected_paths: ["tests/", ".github/", ".forgecruise/"]`、`allowed_paths_mode: hard`、`test_integrity_mode: audit`），绝不静默降级；新建脚手架项目（`forgecruise init` / `workspace init`）默认采用 `protected_paths: [".github/", ".forgecruise/"]` + `allowed_paths_mode: advisory` + `test_integrity_mode: audit`。存量仓库可按需将 `tests/` 移出 `protected_paths` 并显式配置 `boundary_policy` 平滑迁移。
3. **防止 Agent 弱化既有测试同时允许自由补充新测试**：
   - 既有配置保留 `tests/` 在 `protected_paths` 中时，需要显式写入 `authorized_protected_paths` 放行；
   - 迁移至 `boundary_policy`（`protected_paths: [".github/", ".forgecruise/"]` + `test_integrity_mode: audit`）后，Agent 可直接新增测试文件，而对既有测试文件的修改/删除与验证控制文件变更会在 `Runs` 视图的 **Boundary & Integrity Telemetry** 条带中清晰区分 **Detected（已检出待审）** 与 **Audited by 0-Lesson Review（已通过零经验审查）**。
4. **用 `depends_on` 串联多步变更**：
   - 大需求拆分为多份小 Spec（例如 `FIX-001` 铺底数据结构 → `FEAT-002` 暴露只读接口），下游填写 `depends_on: ["FIX-001"]`。调度器只会在上游彻底 `merged` 后才拉起下游工作区。
5. **善用 `owner`、`dispatch_mode`、`spec_id_strategy` / `spec_id_scope` 与团队只读控制台筛选**：
   - 创建契约时可自动或显式标注 `owner` 与 `dispatch_mode: local | shared | any`，在共享主机启动 `forgecruise serve` 后，Web 控制台顶部支持按 **项目（`All Projects` 或单项目）**、**负责人（`All` / `Mine` / 指定成员）** 与 **集成分支** 实时筛选 `Board`、`Runs`、`Harness` 三视图，且保持严格零写接口。
   - **单人零配置 vs 团队可选成员编号域（`spec_id_strategy` / `spec_id_scope` / `--scope`）**：默认 `spec_id_strategy: sequential`（`<KIND>-<NNN>`，零新增必填配置）。多人并行协作可在受跟踪 `workspace.yaml` / `config.yaml` 中开启 `spec_id_strategy: scoped`（`<KIND>-<SCOPE>-<NNN>`），并在本机 gitignored `.forgecruise/local.yaml` 中配置 `spec_id_scope: <TOKEN>`（或环境变量 `FORGECRUISE_SPEC_SCOPE`，严格校验原始 ASCII `^[A-Za-z0-9]{2,8}$` 后转大写，禁止提交到受跟踪配置），也可在 `forgecruise spec new` / `spec promote` 临时传入 `--scope <TOKEN>`（与 `--id` 互斥；显式为他人 `--owner <teammate>` 创建契约时不会误套本机 `spec_id_scope`）。`scoped` 模式下若既未配置 `spec_id_scope`/`--scope` 又无法从纯 ASCII `owner` 清晰推导（例如缺失 `owner`、中文名或过长单段用户名），将直接 **fail-closed** 报错并给出配置指引（不再静默回退 `YYMM`）；自动提案写入器在 `scoped` 模式下统一分配 `<KIND>-AUTO-<NNN>`。

### 基于锚定 Target Ref 划定 `allowed_paths`（只读 Git 查询）

起草 Spec 时无需切换分支或改动当前工作树，可直接基于目标分支（或锚定提交 SHA）运行以下 4 行禁用 Hook 的只读 Git 查询，精准定位候选源码与测试路径以填写 `allowed_paths`：

```bash
PINNED_SHA=$(git -c core.hooksPath=/dev/null rev-parse --verify origin/<target_branch>)
git -c core.hooksPath=/dev/null ls-tree -r --name-only "$PINNED_SHA" -- forgecruise/ tests/
git -c core.hooksPath=/dev/null grep -n "<SymbolOrTerm>" "$PINNED_SHA" -- forgecruise/
git -c core.hooksPath=/dev/null grep -n "<SymbolOrTerm>" "$PINNED_SHA" -- tests/
```

---

## 三、五个 `Needs You` 人工介入节点处置指南

### 节点 1：`spec_review_required`（前置方案审批）
- **触发时机**：对 `spec_review: true` 且尚未批准的契约执行 `forgecruise spec ready <ID>`。
- **处置方式**：审阅 `spec.md` 的边界与验收标准，确认无误后执行：
  ```bash
  forgecruise spec approve <ID>
  ```

### 节点 2：`path_boundary_violation`（路径越界与完整性拦截）
- **触发时机**：控制面在提交与创建 PR 前扫描工作区（含未暂存与未跟踪的新文件），发现触碰未授权 `protected_paths`、触发硬性 `allowed_paths`/`test_integrity_mode` 拦截，或检出不可豁免的完整性红线（`spec_tampered`、`spec_restore_failed`、`symlink_escape`、`unsafe_path`、`unsupported_git_entry`、`uncommitted_or_incomplete_tree`、`untrusted_ignored_input`、`missing_boundary_evidence`、`worktree_not_retained`）。
- **处置方式**：
  1. **本地可豁免暂停（内容寻址无损续跑，零 `spec.md` 改写）**：当暂停仅由未授权受保护路径或硬性越界引起且无任何不可豁免原因时，在持有保留 worktree 与 SQLite 证据的**本机宿主机**执行控制台 `SpecDrawer` / `SpecsView` 提供的精确命令（可附加 `--expected-pause-digest`、`--actor` 与幂等 `--request-id`）：
     ```bash
     forgecruise run approve-boundary <ID> --run-id <RUN_ID> --sha <FULL_SHA> \
       [--expected-pause-digest <sha256:...>] [--actor <ACTOR>] [--request-id <ID>]
     ```
     控制面会校验 `control_policy.boundary_approvers`（始终拒绝 `approval_policy.bot_accounts`，不复用 PR `authorized_approvers`），基于 SQLite 中完整未截断的越界路径计算 `BoundaryPauseSummary.pause_digest`（覆盖 PR 创建前与创建后的 Gate #2 暂停，并在只读 Web 控制台 `SpecsView` / `SpecDrawer` 中提供一键复制及预拼 `--expected-pause-digest <digest>` 的命令），对重复 `--request-id` 幂等回放已有意图（绝不复活失败意图），并将 `BoundaryApprovalGrant` 绑定到完整 40 位 `head_sha`、`base_sha`、`spec_sha`、`policy_digest` 及每个放行文件的字面 Git blob OID 与权限模式，同时在 `run.boundary_approved` 事件中记录 `actor` 与 `request_id`，绝不修改 `spec.md`。后续派生提交（如 Auto-Fix）若未改动被放行文件可继续复用该授权，**一旦再次修改被放行路径会立刻 fail-closed 重新暂停**；单 Spec 的边界授权绝不会自动延续到 Promotion Spec，Promotion 需独立校验与重新授权。
  2. **远端宿主机暂停或不可豁免失败**：跨机 `fc/state` 传回的远端暂停严禁在非宿主机器上远程豁免（`SpecDrawer` 会显式标注 `Remote host` 与 `Remote-Only Approval`）；对不可豁免完整性失败或确实误改无关文件的情况，请修复/收紧契约后执行 `forgecruise run retry <ID>` 在干净工作区重跑。

### 节点 3：`circuit_breaker_tripped`（有界自动修复熔断或 Git 冲突）
- **触发时机**：经过 `max_autofix_rounds`（默认 `2` 轮）自动修复后，独立审查仍报出 `Blocker`/`Major` 问题、`verify_cmd` 仍返回非零退出码，或分支与 `target_branch` 发生真实 Git 合并冲突。
- **处置方式**：在 Web 控制台 `Runs` 视图查看每一轮审查发现与验证日志（或运行 `forgecruise run status`），定位根因后拆分过大的 Spec 或细化指引，执行 `forgecruise run retry <ID>`（若决定废弃该任务则执行 `forgecruise run abort <ID>`）。

### 节点 4：`awaiting_pr_approval`（受保护分支合入把关与正交 Spec Hold）
- **触发时机**：路径守卫、独立代码审查（0 Blocker / 0 Major）以及确定性 `verify_cmd` 与托管检查全部通过，且目标分支命中 `protected_branches`（如 `main` 或 `release/*`），或操作员通过 `forgecruise run hold` 挂起了该 Spec 的合入。
- **处置方式**：
  - 在 GitHub 模式下可直接前往对应 PR 页面点击 Approve，下次 `run once` 或 `daemon` 轮询将自动完成 Squash Merge 并把契约归档至 `specs/archive/`；
  - 或直接在终端执行：
    ```bash
    forgecruise pr approve <ID>
    ```
  - **正交合入挂起（`run hold` / `run unhold`）**：如需在不修改 `spec.md` 且不作废已验证证据的前提下暂停合入（包括普通 Spec 与 Promotion Spec），可在宿主机执行：
    ```bash
    forgecruise run hold <ID> --reason "release freeze" [--actor <ACTOR>] [--request-id <ID>]
    forgecruise run unhold <ID> [--actor <ACTOR>] [--request-id <ID>]
    ```
    控制面在 `control_policy.hold_operators` 授权下将状态原子写入 SQLite v8 `spec_controls` 并发出 `run.held` / `run.unheld` 事件；只读 FastAPI 会将 `held`、`hold_reason`、`held_by` 脱敏投影至 `SpecView`（面对 `mode=ro` v7 数据库自动安全降级且零写入）并通过 `/api/events` SSE 实时推送，Web 控制台 `SpecsView` 与 `SpecDrawer` 自动刷新展示 `Held` 徽章、原因及可一键复制的 `forgecruise run unhold` 命令。`MergeQueue.land()` 在目标分支锁内、进入 `RunPhase.MERGING` 与 `cleanup_worktrees()` 之前检查持锁状态及待消费的 `HOLD` 意图，命中时保留 worktree 并平滑停留在 `awaiting_pr_approval`（`reason_code="spec_held"`），解除挂起后 `verify -> hold -> unhold -> approve` 无需重跑验证即可直接合入。外部合入仍会如实记录并在 `MERGED` 时自动清除挂起；合入后才消费到的 `HOLD` 意图会被标记为失败（`already_merged`）。
  - **单调验证档位升级（`run set-verify-profile`）**：如需在不修改 `spec.md` 的前提下对指定 Spec 强制升级更严格的验证档位，可执行：
    ```bash
    forgecruise run set-verify-profile <ID> --profile <NAME> [--actor <ACTOR>] [--request-id <ID>]
    ```
    控制面校验 `control_policy.profile_escalators` 及 `VerifyProfileRule.rank`（`0..100`，默认 `0`）：仅允许严格向上升级（`target.rank > baseline_rank`，基线取匹配目标分支的规则与当前 `forced_verify_profile` 中的较强者，未命中规则时基线秩为 `-1`；同名请求幂等无副作用，同秩异名、降级或目标/已激活档位缺失或无命令均 fail-closed 拒绝），并在同一 SQLite 事务内写入 `spec_controls.forced_verify_profile` 与 `run.verify_profile_escalated` 事件（只读控制台通过 `SpecView.forced_verify_profile` 与 `/api/events` SSE 实时展示 `Verify Profile Escalated` 徽章，无重连循环）。当 Spec 同时声明了与升级档位命令不同的 `spec.verify_cmd` 时，控制面在共享截止预算 `max(spec_timeout, profile_timeout)` 下**独立监督执行两条命令** `(spec.verify_cmd, escalated_profile_cmd)`（严禁拼装为 `(<cmd1>) && (<cmd2>)`，避免破坏 POSIX `set -e` 与尾部 `#` 注释），仅在两条命令均返回 `0` 时放行；同时激活的 `forced_verify_profile` 与有序命令元组直接进入 `resolve_verify_profile` / `verification_fingerprint`，自动作废低档位缓存、拦截在途验证的过时结果、在 `hold -> escalate -> unhold` 后自动触发重验，并在 `MergeQueue.land()` 进入 `RunPhase.MERGING` 与 `cleanup_worktrees()` 前拦截待消费的 `SET_VERIFY_PROFILE` 意图。独立的 `forgecruise verify` 仍保持零数据库依赖。

### 节点 5：`research_decision_required`（探索性研究 `SPIKE` 综合决策与 Outbox 闭环）
- **触发时机**：显式启用 `research:` 契约的 `SPIKE`（强制 `spec_review: true`）通过 `ResearchLaneCoordinator` 完成先预占后结算的预算切分（搜索预算与成对基线/候选确认回放预算显式隔离）、两步预启动栅栏（`staging -> launching -> executing`）、有界只读沙箱交换与确定性零复用审计，停在 `research_decision_required`（若发生基础设施中断且确认无在途任务，可按 `infra_aborted` 走显式 `DROP`）。
- **严格隔离守卫**：研究 `SPIKE` 同时受 YAML 与 SQLite `research_attempts` 持久化记录双重保护，全面拒绝 `pr handoff`、`pr approve`、`spec convert`、`spec retarget`、活跃/暂停后的 `spec ready`/`approve`、`run retry`、`run approve-boundary`、`run abort`、`merge_queue`、Promotion 自动纳入与通用 `fc/state` 发布，且终态归档使用 `CLOSED`（绝不写 `MERGED`，不会误满足生产 `depends_on`）。
- **处置方式**：
  ```bash
  # 1. 查询受信任的 policy_sha 与只读研究状态/预算台账
  forgecruise research policy-sha <BACKEND> [-p <project>] [--json]
  forgecruise research show <ID> [-p <project>] [--json]

  # 2. 只读预览渲染结果、预留 Spec ID、active_revision 与绑定决策内容的 decision_sha（无需提供 SHA/revision）
  forgecruise research preview <ID> --action promote|rewrite|drop|defer [--to feat|fix|perf|refactor|spike] [--reason "..."] [-p <project>] [--json]

  # 3. 提交并落盘幂等决策（校验 control_policy.research_deciders；DEFER 原子落库且零 outbox；PROMOTE 需要 supported + reusable_patch + 完整 0-Lessons 审计与零豁免边界校验）
  forgecruise research decide <ID> --action promote|rewrite|drop|defer [--to feat] --revision <N> --decision-sha <SHA> [--actor <ACTOR>] [--request-id <ID>] [-p <project>] [--json]

  # 4. 取消在途或状态不确定的研究尝试（绑定 attempt_id + epoch，校验 control_policy.research_operators）
  forgecruise research cancel <ID> [--attempt <ATTEMPT_ID> --epoch <N>] [--actor <ACTOR>] [--request-id <ID>] [-p <project>] [--json]
  ```
- **三视图只读 Web 控制台与实时 SSE**：`Specs` 视图实时追踪 `researching` 运行并渲染 `Needs Decision`（`research_decision_required`）卡片及可复制的 `preview` 命令；`SpecDrawer` 与 `Runs` 视图通过只读 `GET /api/specs/{spec_id}/research`（按 `?project=&run_id=&attempt_id=` 精确绑定历史尝试）展示自然语言 $H_0/H_1$ 对比、内联 SVG 试验轨迹曲线、预算消耗条、声称分数与独立回放对比、确定性一票否决与 0-Lessons Auditor/Skeptic 结论、不可变决策历史以及脱敏 Markdown 摘录（禁用原始 HTML 与远程图片）；`Harness` 视图通过 `ResearchPortfolioSummary` 独立展示研究资产台账，并按 `(project_id, run_id)` 持久化成员关系将所有阶段的研究运行完全排除在普通交付 KPI 与失败聚类之外。`/api/events` SSE 持续推送 `research.trial_recorded`、`research.audited` 与 `research.decided` 并在前端自动合并高频试验事件风暴。

关于底层模块如何实现上述状态跃迁，请继续阅读 [架构与源码地图](codebase-map.md)。
