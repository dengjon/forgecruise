# Clean-Room Provenance

This repository (`planferry`) is an independent, clean-room implementation of the PlanFerry 0.3 specification.

## Specification Baseline

All architectural, domain, persistence, simulation, API, and CLI implementations starting at milestone `S0` are derived exclusively from the five committed 0.3 design documents in this repository (commit `baab65e`):

- `README.md`
- `docs/product.md`
- `docs/architecture.md`
- `docs/platforms.md`
- `docs/delivery.md`

## Clean-Room Boundaries

1. **No external legacy code**: No code, schemas, scripts, or internal implementations from any prior or external repositories were read, copied, or adapted.
2. **Specification-first**: Every entity, state transition, guard, error code, API route, CLI command, and simulation invariant traces directly to the locked `D1–D8` decisions and `R01–R18` requirements in `docs/`.
3. **License**: Licensed under the MIT License (`LICENSE`).
