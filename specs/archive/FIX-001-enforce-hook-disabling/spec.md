---
id: FIX-001
title: Enforce git hook disabling across isolated worktree operations
kind: fix
status: merged
target_branch: main
depends_on: []
spec_review: false
allowed_paths:
  - forgecruise/workspace.py
authorized_protected_paths: []
verify_cmd: pytest -q tests/unit/test_path_guards.py
---

## Goal
Ensure all `git` subprocesses run inside `GitWorktreeSandbox` disable repository hooks (`-c core.hooksPath=/dev/null`) and scrub host credentials.

## Scope & Non-Goals
- In scope: `GitWorktreeSandbox` git command runner and environment whitelist.
- Out of scope: External container runtimes.

## Acceptance Criteria
- [x] Every `git` invocation passes `-c core.hooksPath=/dev/null`.
- [x] Sensitive tokens (`GH_TOKEN`, `GITHUB_TOKEN`, `SSH_AUTH_SOCK`) are stripped from `verify_cmd`.
