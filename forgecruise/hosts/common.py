"""Shared host error, bounded CI log redaction, and stdlib HTTP helpers for Git host adapters."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SECRET_TOKEN_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|Bearer\s+[A-Za-z0-9._\-]{10,})"
)
_CI_SECTION_ANCHOR_RE = re.compile(
    r"(?:={3,}\s*(?:FAILURES|ERRORS)\s*={3,}|short test summary info)",
    re.IGNORECASE,
)
_CI_SECTION_BOUNDARY_RE = re.compile(r"={3,}\s*[A-Za-z0-9 _-]+\s*={3,}")
_CI_TRACEBACK_ANCHOR_RE = re.compile(r"Traceback \(most recent call last\):")
_CI_LINE_ANCHOR_RE = re.compile(r"(?:(?:^|[\s\t])FAILED\s+|##\[error\])")


class GitHostError(RuntimeError):
    """Raised when `gh`, GitHub App token minting, HTTP APIs, or remote Git operations fail."""


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response envelope used by pure-stdlib host adapters."""

    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """Decode response body as UTF-8 with replacement."""
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        """Parse response body as JSON."""
        return json.loads(self.text)


HttpRequestFn = Callable[[str, str, dict[str, str], bytes | None, int], HttpResponse]


def _default_http_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: int,
) -> HttpResponse:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return HttpResponse(status=int(resp.status), body=resp.read(), headers=resp_headers)
    except urllib.error.HTTPError as exc:
        err_body = exc.read() if exc.fp is not None else b""
        err_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return HttpResponse(status=int(exc.code), body=err_body, headers=err_headers)
    except OSError as exc:
        raise GitHostError(f"Host HTTP request failed ({method}): {exc}") from exc


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _tail_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    tail_bytes = encoded[-max_bytes:]
    start = 0
    while start < len(tail_bytes) and (tail_bytes[start] & 0xC0) == 0x80:
        start += 1
    decoded = tail_bytes[start:].decode("utf-8", errors="ignore")
    nl_pos = decoded.find("\n")
    if 0 <= nl_pos < len(decoded) // 4 and nl_pos + 1 < len(decoded):
        return decoded[nl_pos + 1 :]
    return decoded


def _redact_ci_log(raw_log: str, *, extra_secrets: tuple[str, ...] = ()) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_log).replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _SECRET_TOKEN_RE.sub("[REDACTED]", cleaned)
    for secret in extra_secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _bound_ci_log(raw_log: str, *, max_bytes: int, extra_secrets: tuple[str, ...] = ()) -> str:
    """Build a deterministic UTF-8 byte-bounded excerpt prioritizing failures and tail context."""
    if max_bytes <= 0:
        return ""
    cleaned = _redact_ci_log(raw_log, extra_secrets=extra_secrets).strip()
    if not cleaned:
        return ""
    if len(cleaned.encode("utf-8")) <= max_bytes:
        return cleaned

    lines = cleaned.splitlines()
    ranges: list[tuple[int, int]] = []
    total_lines = len(lines)
    for idx, line in enumerate(lines):
        if _CI_SECTION_ANCHOR_RE.search(line):
            end = min(total_lines, idx + 80)
            for scan in range(idx + 1, end):
                if _CI_SECTION_BOUNDARY_RE.search(lines[scan]) and not _CI_SECTION_ANCHOR_RE.search(
                    lines[scan]
                ):
                    end = scan
                    break
            ranges.append((idx, end))
        elif _CI_TRACEBACK_ANCHOR_RE.search(line):
            ranges.append((max(0, idx - 1), min(total_lines, idx + 30)))
        elif _CI_LINE_ANCHOR_RE.search(line):
            ranges.append((max(0, idx - 2), min(total_lines, idx + 5)))

    if not ranges:
        marker = "... [truncated]\n"
        marker_len = len(marker.encode("utf-8"))
        if max_bytes > marker_len:
            return marker + _tail_utf8(cleaned, max_bytes - marker_len)
        return _tail_utf8(cleaned, max_bytes)

    ranges.sort()
    merged: list[tuple[int, int]] = []
    for start, end in ranges:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    focused_blocks = ["\n".join(lines[start:end]) for start, end in merged]
    focused_text = "\n...\n".join(focused_blocks)
    covers_end = merged[-1][1] >= total_lines

    if covers_end and len(focused_text.encode("utf-8")) <= max_bytes:
        return focused_text

    tail_sep = "\n--- [tail] ---\n"
    tail_sep_bytes = len(tail_sep.encode("utf-8"))
    if max_bytes <= tail_sep_bytes + 32:
        return _truncate_utf8(focused_text, max_bytes)

    tail_budget = min(max(max_bytes // 3, 256), max_bytes - tail_sep_bytes - 32)
    focused_budget = max_bytes - tail_budget - tail_sep_bytes
    focused_part = _truncate_utf8(focused_text, focused_budget).rstrip()
    remaining_for_tail = max_bytes - len(focused_part.encode("utf-8")) - tail_sep_bytes
    tail_part = _tail_utf8(cleaned, max(0, remaining_for_tail)).strip()

    if not tail_part or focused_part.endswith(tail_part):
        return _truncate_utf8(focused_part, max_bytes)
    if not focused_part:
        return _truncate_utf8(tail_part, max_bytes)
    return _truncate_utf8(f"{focused_part}{tail_sep}{tail_part}", max_bytes)


__all__ = [
    "GitHostError",
    "HttpRequestFn",
    "HttpResponse",
    "_bound_ci_log",
    "_default_http_request",
    "_redact_ci_log",
    "_tail_utf8",
    "_truncate_utf8",
]
