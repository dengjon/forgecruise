"""Single-writer SQLite (WAL) runtime store, event ledger, and async SSE pub/sub broker."""

from __future__ import annotations

from forgecruise.store.local_pr_mixin import _LocalPrMixin
from forgecruise.store.schema import SCHEMA_SQL


class RuntimeStore(_LocalPrMixin):
    """Thread-safe single-writer SQLite WAL runtime store with async SSE event broker."""


__all__ = ["SCHEMA_SQL", "RuntimeStore"]
