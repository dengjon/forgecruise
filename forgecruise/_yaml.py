"""Accelerated safe YAML loading helper preferring libyaml `CSafeLoader`.

Compatibility boundary:
    Both ``yaml.CSafeLoader`` and ``yaml.SafeLoader`` enforce strictly safe
    YAML construction (rejecting unsafe ``!!python/*`` tags), return ``None``
    on empty documents, keep the last value on duplicate keys, and handle
    UTF-8 BOM / Unicode text consistently. Minor YAML 1.1 lexer corner cases
    (such as a literal tab before ``# comment`` or unquoted colons inside flow
    sequences like ``[x:, y:]``) follow PyYAML's standard ``CSafeLoader``-first
    semantics whenever libyaml is installed, with transparent fallback to
    ``yaml.SafeLoader`` otherwise.
"""

from __future__ import annotations

from typing import Any

import yaml

__all__ = ["safe_load_yaml"]


def _resolve_safe_loader() -> type[yaml.SafeLoader] | type[yaml.CSafeLoader]:
    """Return `yaml.CSafeLoader` when libyaml is available, falling back to `yaml.SafeLoader`."""
    c_loader: object = getattr(yaml, "CSafeLoader", None)
    if (
        c_loader is not None
        and isinstance(c_loader, type)
        and issubclass(c_loader, yaml.CSafeLoader)
    ):
        return c_loader
    return yaml.SafeLoader


def safe_load_yaml(raw: str) -> Any:
    """Parse a single YAML document using a strictly safe loader (`CSafeLoader` or `SafeLoader`)."""
    return yaml.load(raw, Loader=_resolve_safe_loader())
