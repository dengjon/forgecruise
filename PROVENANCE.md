# Clean-Room Provenance

ForgeCruise (formerly PlanFerry) is an independent, clean-room implementation of the PlanFerry 0.3 specification.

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

## 0.4 evolution

The 0.3 documents at the baseline commit remain the historical specification. The 0.4 working documents record approved changes to execution isolation, protected file grants, local membership and the second CLI provider. Platform adapters follow the public interfaces linked in the execution and hosting guides. Open-source dependencies are declared in the Python and Web manifests.
