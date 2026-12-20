"""Canonical serialization and SHA-256 digest helpers.

Per docs/architecture.md:
All frozen objects compute digests using fixed field ordering, UTF-8 encoding,
and explicit null representation.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel


def _normalize(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return _normalize(value.model_dump(mode="python"))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _normalize(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    if isinstance(value, set):
        return sorted(_normalize(item) for item in value)
    return value


def canonical_json(obj: Any) -> str:
    """Serialize any supported Python/Pydantic object to deterministic UTF-8 JSON."""
    normalized = _normalize(obj)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_bytes(obj: Any) -> bytes:
    """Return canonical UTF-8 bytes."""
    return canonical_json(obj).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    """Return 'sha256:<hex>' digest of raw bytes."""
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def sha256_canonical(obj: Any) -> str:
    """Return 'sha256:<hex>' digest of canonicalized object."""
    return sha256_bytes(canonical_bytes(obj))
