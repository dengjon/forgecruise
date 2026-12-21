# Unified Spec Workflow & Human Gates

Every task in ForgeCruise begins as a Git-native `Spec` contract under `specs/active/<ID>-<slug>/spec.md` and finishes archived under `specs/archive/<ID>-<slug>/spec.md` upon squash-merge.

## Unified Spec Contract Schema

```markdown
---
id: FEAT-001
title: Add structured run timeline endpoint
kind: feat                  # feat | fix | refactor | perf
status: draft               # draft | review_required | ready | active | needs_human | merged | closed
target_branch: main
depends_on: []              # e.g. ["FIX-001"]
spec_review: true           # defaults to true for kind=feat, false otherwise
allowed_paths:              # optional; empty list allows all non-protected paths
  - forgecruise/api/
  - forgecruise/models.py
authorized_protected_paths: []  # explicit human opt-in for specific protected files
verify_cmd: null            # optional override for ProjectConfig.default_verify_cmd
---

## Goal
Describe the problem and intended engineering outcome concisely.

## Scope & Non-Goals
- In scope: ...
- Out of scope: ...

## Acceptance Criteria
- [ ] Criterion 1
- [ ] Criterion 2
```

### Key Contract Fields

- **`kind`**: Semantic tag (`feat`, `fix`, `refactor`, `perf`). By default, `feat` sets `spec_review: true` while `fix`, `refactor`, and `perf` default to `spec_review: false`. Engineers can override `spec_review` explicitly on any Spec.
- **`target_branch` & `depends_on`**: Multi-part work chains cleanly by pointing `depends_on` at upstream Spec IDs. The dispatcher holds a `ready` Spec until every ID in `depends_on` reaches `merged`.
- **`allowed_paths` & `authorized_protected_paths`**:
  - Project-wide `protected_paths` (default: `tests/`, `.github/`, `.forgecruise/`) are blocked from autonomous modification unless a specific file or prefix is listed in `authorized_protected_paths`.
  - When `allowed_paths` is non-empty, every touched file must match `allowed_paths` or `authorized_protected_paths`.
  - ForgeCruise **never** mutates `spec.md` mid-run to widen `allowed_paths`.

## Four High-Leverage `Needs You` Gates

| Gate | Trigger | Resolution Command |
| --- | --- | --- |
| `spec_review_required` | `forgecruise spec ready <ID>` called when `spec_review: true` and not yet approved. | `forgecruise spec approve <ID>` |
| `path_boundary_violation` | Worktree diff touched unauthorized `protected_paths` or escaped `allowed_paths` (caught before opening/updating PR). | Inspect diff or update `allowed_paths` / `authorized_protected_paths`, then `forgecruise run retry <ID>` |
| `circuit_breaker_tripped` | Blocking (`Blocker` / `Major`) review findings or `verify_cmd` failures persist after `max_autofix_rounds` (default `2`), or PR has a Git merge conflict. | Refine Spec or resolve conflict, then `forgecruise run retry <ID>` |
| `awaiting_pr_approval` | All checks and Independent Review passed, and `target_branch` matches `protected_branches` (`main`, `master`, `release/*`). | Approve via GitHub PR review or `forgecruise pr approve <ID>` |

## Step-by-Step Execution Loop

1. **Author & Validate**: `forgecruise spec new fix guard-empty-yaml --allowed-path forgecruise/specs.py` followed by `forgecruise spec check FIX-002`.
2. **Entry Gate**: `forgecruise spec ready FIX-002` transitions straight to `ready` (or `review_required` if `spec_review: true`).
3. **Isolated Coding**: `WorkflowEngine` creates `.forgecruise/state/worktrees/<ID>` on branch `fc/<ID>-<slug>`, injects matching `active` lessons from `specs/lessons/`, and invokes `AgentRunner.run_coding`.
4. **Pre-PR Path Verification**: `GitWorktreeSandbox.check_path_boundaries` inspects committed, staged, unstaged, and untracked files before committing or pushing.
5. **Independent Review & Bounded Auto-Fix**: `AgentRunner.run_review` evaluates the unified diff in read-only mode with zero lessons injected. Any `Blocker` or `Major` finding triggers up to `max_autofix_rounds` repair cycles.
6. **Control-Plane Verification & Merge**: `GitWorktreeSandbox.run_verify` executes `verify_cmd` and checks `GitHostAdapter` CI status. Non-protected branches squash-merge immediately; protected branches pause at `awaiting_pr_approval` until approved, then squash-merge and archive the Spec to `specs/archive/`.
