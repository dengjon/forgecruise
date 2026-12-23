"""Shared runner exceptions, timeout formatting, and UTF-8 prompt budget utilities."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]

JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)

MAX_REVIEW_DIFF_BYTES = 48 * 1024
MAX_CLI_PROMPT_BYTES = 96 * 1024
DEFAULT_CODING_TIMEOUT_SEC = 1800
DEFAULT_REVIEW_TIMEOUT_SEC = 900


class RunnerExecutionError(RuntimeError):
    """Raised when `codex exec` fails or emits an unparseable response."""


class RunnerTimeoutError(RunnerExecutionError):
    """Raised when a coding or review runner invocation times out."""

    def __init__(
        self,
        message: str,
        *,
        timeout_sec: int,
        elapsed_ms: int,
        partial_output: str = "",
    ) -> None:
        super().__init__(message)
        self.timeout_sec = timeout_sec
        self.elapsed_ms = elapsed_ms
        self.partial_output = partial_output


def _decode_stream_excerpt(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace").strip()
    return raw.strip()


def _format_timeout_partial_output(
    stdout: str | bytes | None,
    stderr: str | bytes | None,
    *,
    max_chars: int = 2400,
) -> str:
    parts = [
        text for text in (_decode_stream_excerpt(stdout), _decode_stream_excerpt(stderr)) if text
    ]
    combined = "\n".join(parts).strip()
    if len(combined) <= max_chars:
        return combined
    return f"{combined[:max_chars]}\n... [truncated]"


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _truncate_utf8_bytes(text: str, max_bytes: int) -> tuple[str, bool, int]:
    """Truncate `text` to at most `max_bytes` UTF-8 bytes without splitting multi-byte chars.

    Returns `(truncated_text, was_truncated, omitted_bytes)` and prefers cutting on a
    newline boundary when available.
    """
    encoded = text.encode("utf-8")
    total_bytes = len(encoded)
    if max_bytes <= 0:
        return "", total_bytes > 0, total_bytes
    if total_bytes <= max_bytes:
        return text, False, 0

    decoded = encoded[:max_bytes].decode("utf-8", errors="ignore")
    kept_bytes = _utf8_len(decoded)
    next_is_newline = kept_bytes < total_bytes and encoded[kept_bytes : kept_bytes + 1] == b"\n"
    if not next_is_newline and not decoded.endswith("\n"):
        last_nl = decoded.rfind("\n")
        if last_nl > 0:
            decoded = decoded[:last_nl]
            kept_bytes = _utf8_len(decoded)

    omitted_bytes = total_bytes - kept_bytes
    return decoded, True, omitted_bytes


def _truncate_section_with_note(
    raw_text: str,
    max_section_bytes: int,
    note_fn: Callable[[int, int], str],
) -> tuple[str, str | None]:
    total_bytes = _utf8_len(raw_text)
    if total_bytes <= max_section_bytes:
        return raw_text, None

    worst_note_bytes = _utf8_len(note_fn(total_bytes, total_bytes)) + 1
    body_budget = max(0, max_section_bytes - worst_note_bytes)
    truncated, _was_truncated, omitted_bytes = _truncate_utf8_bytes(raw_text, body_budget)
    return truncated, note_fn(omitted_bytes, total_bytes)


def _hard_bound_preserving_footer(prompt: str, footer: str, max_prompt_bytes: int) -> str:
    if _utf8_len(prompt) <= max_prompt_bytes:
        return prompt
    sep_footer = f"\n\n{footer}"
    footer_bytes = _utf8_len(sep_footer)
    if max_prompt_bytes <= footer_bytes:
        truncated_footer, _, _ = _truncate_utf8_bytes(footer, max_prompt_bytes)
        return truncated_footer
    prefix_budget = max_prompt_bytes - footer_bytes
    prefix = prompt[: -len(sep_footer)] if prompt.endswith(sep_footer) else prompt
    truncated_prefix, _, _ = _truncate_utf8_bytes(prefix, prefix_budget)
    return f"{truncated_prefix}{sep_footer}"


def _spec_truncation_note(omitted_bytes: int, total_bytes: int) -> str:
    return (
        f"[Spec truncated: omitted {omitted_bytes} of {total_bytes} UTF-8 bytes "
        "to stay within CLI argument limits.]"
    )


def _verify_truncation_note(omitted_bytes: int, total_bytes: int) -> str:
    return (
        f"[Verification output truncated: omitted {omitted_bytes} of {total_bytes} UTF-8 bytes "
        "to stay within CLI argument limits. Re-run verify_cmd in the worktree for full logs.]"
    )


def _continuation_truncation_note(omitted_bytes: int, total_bytes: int) -> str:
    return (
        f"[Continuation context truncated: omitted {omitted_bytes} of {total_bytes} UTF-8 bytes "
        "to stay within CLI argument limits. Inspect `git status` and `git diff` in the worktree.]"
    )


def _poc_reproducer_truncation_note(omitted_bytes: int, total_bytes: int) -> str:
    return (
        f"[Confirmed PoC reproducer truncated: omitted {omitted_bytes} of {total_bytes} UTF-8 "
        "bytes to stay within CLI argument limits.]"
    )


def _allocate_section_budgets(totals: list[int], remaining: int) -> list[int]:
    """Distribute `remaining` bytes fairly across sections via water-filling."""
    budgets = [0] * len(totals)
    active = list(range(len(totals)))
    left = max(0, remaining)
    while active and left > 0:
        share = left // len(active)
        settled = [idx for idx in active if totals[idx] <= share]
        if settled:
            for idx in settled:
                budgets[idx] = totals[idx]
                left -= totals[idx]
            active = [idx for idx in active if idx not in settled]
        else:
            rem = left % len(active)
            for pos, idx in enumerate(active):
                budgets[idx] = share + (1 if pos < rem else 0)
            left = 0
            break
    return budgets
