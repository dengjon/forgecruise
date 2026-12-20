# ForgeCruise development

ForgeCruise is an independent Python and TypeScript project. Work from the repository root. Read README.md and docs/acceptance.md first. Use docs/product.md for product requirements, docs/architecture.md for invariants and docs/delivery.md for the R/T/S mapping. Keep documentation and tests aligned with behavior.

## Setup and verification

- Use Linux x86_64, CPython 3.12 and Node.js 22 for the locked development environment. Run `bash tools/setup-cloud.sh` during setup. Activate `source .venv/bin/activate` in each new shell. Use `FORGECRUISE_VENV` to choose another virtual environment.
- For quick checks run `ruff check .`, `ruff format --check .`, and `python -m pytest -q` with the affected tests. Run `forgecruise sim run --seed 42 --iterations 300 --json` after state-machine changes.
- Run `bash tools/verify.sh cloud` for local or cloud checks without Docker or PostgreSQL. Report skipped integrations. For the complete suite use `bash tools/verify.sh full` with the dedicated resources in docs/cloud.md. GitHub Actions runs this profile.
- After changing Pydantic models or API schemas run `(cd web && npm run generate)`, inspect the generated diff and include the updated schema. Keep UI changes within the three existing views. Run `(cd web && npm test)` for browser coverage.
- Modify dependency declarations before regenerating hash locks. Keep web/package-lock.json synchronized via npm. Never commit local paths, workstation details, secrets, browser traces, virtual environments or build output.

## Boundaries

- Keep one daemon writer. Use the API for interactive mutations. Preserve server-side identity, optimistic concurrency, durable receipts, isolation, evidence signatures and merge-tree verification.
- Use offline fixtures by default. Never use a production database in tests. Do not mount host credentials, a Docker socket or a developer profile into untrusted workloads. Missing Docker isolation must block real execution.
- External model use, remote writes, pushes, releases, credential changes and repository administration require explicit user authority for the task. Never change branch protection to get CI to pass.

## Review guidelines

Prioritize authorization regressions, stale approval or lease reuse, lost remote intents, evidence drift, budget overruns and path escapes. Check that a regression test observes durable state after restart where relevant. Review release permissions and prevent privileged execution of pull request code. Identify exact files, impact, and how to verify each issue.
