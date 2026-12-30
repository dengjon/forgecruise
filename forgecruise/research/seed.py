"""Shared admission gate for delivery Specs carrying a `ResearchSeedBinding`."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from forgecruise.models import SpecContract
    from forgecruise.store import RuntimeStore


def is_seeded_spec_admissible(
    spec: SpecContract,
    store: RuntimeStore,
    *,
    project_id: str,
) -> bool:
    """Return whether a delivery Spec with `seed_binding` may enter autonomous dispatch.

    Deny-by-default through `FEAT-086`: all seeded delivery Specs are blocked from
    ordinary coding/PR dispatch until `FEAT-087` implements clean-seed verification
    and lifts admission selectively inside this single shared predicate.
    """
    _ = (spec, store, project_id)
    return False
