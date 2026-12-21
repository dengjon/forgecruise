---
id: PERF-001
title: Batch review finding inserts inside single SQLite WAL transaction
kind: perf
status: draft
target_branch: master
depends_on:
  - FEAT-001
spec_review: false
allowed_paths:
  - forgecruise/store.py
authorized_protected_paths: []
verify_cmd: pytest -q tests/unit/test_specs_and_config.py
---

## Goal
Keep multi-finding review persistence single-round-trip inside `RuntimeStore.add_findings`.

## Scope & Non-Goals
- In scope: `executemany` batching inside SQLite WAL lock.
- Out of scope: Changing finding schema fields.

## Acceptance Criteria
- [ ] Findings persist atomically in a single SQLite write transaction.
- [ ] Ordering within each review round remains deterministic.
