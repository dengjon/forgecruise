---
id: FEAT-001
title: Add structured run timeline endpoint and SSE live refresh
kind: feat
status: draft
target_branch: master
depends_on:
  - FIX-001
spec_review: true
spec_approved: true
allowed_paths:
  - forgecruise/api/
  - forgecruise/models.py
authorized_protected_paths: []
verify_cmd: null
---

## Goal
Expose deterministic read-only `/api/runs/{run_id}` timeline steps, review findings, and `/api/events` Server-Sent Events for the three-view Web Engineering Console.

## Scope & Non-Goals
- In scope: Read-only `GET` endpoints and live SSE broker integration.
- Out of scope: Web mutation forms or session authentication.

## Acceptance Criteria
- [ ] Zero `POST`, `PUT`, `PATCH`, or `DELETE` routes registered under `/api/*`.
- [ ] Live `RuntimeEvent` items stream over `/api/events` with monotonic `id` fields.
