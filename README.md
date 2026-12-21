# ForgeCruise

**Self-hosted, GitHub-first autonomous software engineering engine.**

Engineers own intent and safety boundaries; agents own execution. Author a concise Markdown + YAML `Spec` contract under `specs/active/<ID>-<slug>/spec.md` and mark it `ready`. ForgeCruise claims an isolated Git worktree, runs a Coding Agent to open or update a Pull Request, dispatches an epistemically isolated Independent Reviewer, executes bounded Auto-Fix rounds, verifies path boundaries and test commands deterministically, and drives the Pull Request to squash-merge.

---

## Why ForgeCruise

| Principle | How ForgeCruise Implements It |
| --- | --- |
| **1 Spec = 1 Worktree = 1 PR** | Every task maps directly to one isolated `git worktree` and one Pull Request. Multi-part work composes cleanly via `target_branch` and `depends_on`. |
| **High-Leverage Human Gates** | Routine tasks flow zero-touch; engineers are interrupted only at four crisp `Needs You` gates (`spec_review_required`, `path_boundary_violation`, `circuit_breaker_tripped`, `awaiting_pr_approval`). |
| **Control-Plane Truth** | Python deterministically checks `git diff` against `allowed_paths` and `protected_paths`, disables Git hooks (`-c core.hooksPath=/dev/null`), scrubs sensitive tokens, and checks real `verify_cmd` exit codes. |
| **Single Mutation Surface** | All state mutations flow through Git, `forgecruise` CLI commands, and native Pull Requests. The 3-view Web Engineering Console (`Board`, `Runs`, `Harness`) is 100% read-only with live SSE updates. |
| **Epistemic Reviewer Isolation** | Harness distills Git-tracked engineering lessons (`specs/lessons/*.yaml`) and injects `active` lessons into Coding and Auto-Fix runs only—never into Independent Code Review. |

---

## System Architecture

```mermaid
flowchart LR
    Engineer["Engineer (Git + CLI + GitHub PR)"] -->|"Authors & approves"| Specs["specs/active/*/spec.md"]
    Specs --> Engine["Single-Writer WorkflowEngine"]
    Lessons["specs/lessons/*.yaml"] -->|"Active scoped lessons"| Coding["AgentRunner.run_coding"]
    Engine --> Sandbox["GitWorktreeSandbox (hooks disabled, clean env)"]
    Sandbox --> Coding
    Coding --> Host["GitHostAdapter (LocalGit / gh CLI)"]
    Engine -->|"Zero lessons (isolated)"| Reviewer["AgentRunner.run_review"]
    Engine --> Store[("SQLite WAL Store & Event Broker")]
    Store --> Harness["Harness Telemetry & Read-Only Advisor"]
    Store -->|"GET /api/* + SSE /api/events"| Console["Read-Only 3-View Web Console"]
```

## Autonomous Execution Lifecycle

```mermaid
flowchart TD
    Draft["draft"] -->|"forgecruise spec ready ID"| Gate1{"spec_review && !approved?"}
    Gate1 -->|"Yes"| ReviewReq["review_required (Needs You #1)"]
    ReviewReq -->|"forgecruise spec approve ID"| Ready["ready"]
    Gate1 -->|"No"| Ready
    Ready -->|"depends_on merged & slot free"| Coding["coding (isolated worktree + active lessons)"]
    Coding --> PathGuard{"Within allowed & protected paths?"}
    PathGuard -->|"Violation"| Gate2["needs_human: path_boundary_violation (#2)"]
    PathGuard -->|"Clean"| Review["in_review (Independent Reviewer, 0 lessons)"]
    Review -->|"Blocker/Major & round < max"| AutoFix["auto_fixing (<= 2 rounds)"]
    AutoFix --> PathGuard
    Review -->|"Blocker/Major & round >= max"| Gate3["needs_human: circuit_breaker_tripped (#3)"]
    Review -->|"0 Blocker & 0 Major"| Verify["verifying (control-plane verify_cmd + CI)"]
    Verify -->|"Failed & round < max"| AutoFix
    Verify -->|"Failed & round >= max"| Gate3
    Verify -->|"All checks green"| ProtectedCheck{"Protected target_branch & !PR approved?"}
    ProtectedCheck -->|"Yes"| Gate4["needs_human: awaiting_pr_approval (#4)"]
    Gate4 -->|"PR approved"| Merge["merging -> merged (archived to specs/archive/)"]
    ProtectedCheck -->|"No"| Merge
```

---

## Quickstart

Requirements: **Python 3.12+**, **Git 2.38+**, and **Node.js 22+** (for building the Web Console). Optional: GitHub CLI (`gh`) and Codex CLI (`codex`) for live GitHub and LLM execution.

```bash
# 1. Install ForgeCruise in an isolated virtual environment
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# 2. Build the read-only 3-view Web Engineering Console
(cd web && npm ci && npm run generate && npm run build)

# 3. Explore immediately with an isolated pre-populated demo workspace
forgecruise serve --demo-workspace
```

Open `http://127.0.0.1:8787` to inspect the **Board**, **Runs**, and **Harness** views with live Server-Sent Events and Light/Dark themes.

### Run Inside Your Own Repository

```bash
forgecruise init
forgecruise doctor
forgecruise spec new fix tighten-timeout-handling --allowed-path app/
forgecruise spec ready FIX-001
forgecruise run once --spec FIX-001
forgecruise pr approve FIX-001
forgecruise harness diagnose
```

---

## Harness Evolution & Reviewer Isolation

ForgeCruise continuously aggregates run telemetry (`first_pass_review_rate`, `avg_autofix_rounds`, `human_intervention_rate`, and `P50`/`P95` stage latencies), clusters recurring failure modes, and surfaces deterministic read-only **Improvement Suggestions**.

When an Auto-Fix trajectory uncovers a reusable codebase rule, engineers distill and curate it as a Git-versioned YAML record under `specs/lessons/<LES-ID>.yaml`:

```bash
forgecruise lesson distill --run run-001
forgecruise lesson activate LES-001
```

By signature construction, `AgentRunner.run_coding(request, lessons)` receives matching `active` lessons while `AgentRunner.run_review(request)` accepts zero lesson inputs—preventing shared prompt priors from blinding independent review.

---

## Documentation

### English Technical Reference (`docs/`)
- [System Overview & First Principles](docs/overview.md)
- [Unified Spec Workflow & Human Gates](docs/workflow.md)
- [Control-Plane Architecture & Sandbox](docs/architecture.md)
- [Harness Diagnostics & Git Lessons](docs/harness.md)
- [CLI & Configuration Reference](docs/cli-and-config.md)
- [Extending Runners, Hosts & Stores](docs/extending.md)

### Chinese Engineer Playbook & Offline Interactive Showcase (`human/`)
- [Chinese Engineer Playbook](human/README.md)
- [Standalone Offline Interactive Visual Showcase (`human/showcase.html`)](human/showcase.html)

## Contributing & License

See [AGENTS.md](AGENTS.md) for contributor invariants and local verification commands. Released under the [MIT License](LICENSE).
