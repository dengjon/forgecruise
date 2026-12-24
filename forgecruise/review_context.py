"""Standalone AST/multi-language semantic diff slicer, caller-context pack, and risk profiler.

This module is intentionally pure and self-contained:
- Zero subprocess or raw `git` execution (all file reads go through `ContextFileReader`).
- Zero mandatory third-party parser dependencies (uses Python stdlib `ast`, deterministic
  multi-language symbol/brace scanning, and an optional `tree-sitter` hook).
- Strict Pydantic (`extra="forbid"`) models and exact UTF-8 byte accounting.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_MAX_CHUNK_BYTES = 16_384
DEFAULT_MAX_CONTEXT_BYTES = 12_288
DEFAULT_MAX_FILE_READ_BYTES = 256 * 1024
DEFAULT_MAX_SCAN_FILES = 200
DEFAULT_MAX_CALLER_REFS = 40
DEFAULT_MAX_CALLERS_PER_SYMBOL = 10
DEFAULT_MAX_EXCERPT_BYTES = 240

_BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".whl",
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".dll",
        ".exe",
        ".bin",
        ".o",
        ".a",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".wasm",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".mp3",
        ".mp4",
        ".wav",
        ".mov",
    }
)

_DOC_EXTENSIONS: frozenset[str] = frozenset({".md", ".markdown", ".rst", ".txt", ".adoc"})
_DOC_BASENAMES: frozenset[str] = frozenset(
    {"license", "copying", "notice", "authors", "changelog", "contributing"}
)
_UI_STYLE_EXTENSIONS: frozenset[str] = frozenset(
    {".css", ".scss", ".sass", ".less", ".styl", ".svg"}
)

_TS_JS_EXTENSIONS: frozenset[str] = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
_GO_EXTENSIONS: frozenset[str] = frozenset({".go"})
_RUST_EXTENSIONS: frozenset[str] = frozenset({".rs"})
_CPP_EXTENSIONS: frozenset[str] = frozenset({".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp"})
_BRACE_LANG_EXTENSIONS: frozenset[str] = (
    _TS_JS_EXTENSIONS | _GO_EXTENSIONS | _RUST_EXTENSIONS | _CPP_EXTENSIONS
)
_CODE_EXTENSIONS: frozenset[str] = frozenset({".py", ".pyi"}) | _BRACE_LANG_EXTENSIONS

_GIT_SIMPLE_ESCAPES: dict[str, int] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": ord("\\"),
    '"': ord('"'),
}

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: ?(.*))?$")
_INDEX_MODE_RE = re.compile(r"^index [0-9a-fA-F]+\.\.[0-9a-fA-F]+\s+([0-7]{6})$")
_TS_DECL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?"
    r"(function\*?|class|interface|type|enum)\s+([A-Za-z_$][\w$]*)"
)
_TS_CONST_FN_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*"
    r"(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=>"
)
_TS_METHOD_RE = re.compile(
    r"^\s*(?:public\s+|private\s+|protected\s+|static\s+|readonly\s+|override\s+|async\s+|get\s+|set\s+)*"
    r"([A-Za-z_$][\w$]*)\s*(?:<[^>{;]*>)?\s*\([^)]*\)\s*(?::[^{;]+)?\{"
)
_GO_FUNC_RE = re.compile(
    r"^\s*func\s+(?:\(\s*[A-Za-z_]\w*\s+\*?([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*\)\s+)?"
    r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\("
)
_GO_TYPE_RE = re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*(struct|interface)\b")
_RUST_DECL_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?"
    r'(?:extern\s+"[^"]*"\s+)?(fn|struct|enum|trait|impl)\s+(?:<[^>]*>\s*)?'
    r"([A-Za-z_][\w:]*)"
)
_CPP_TYPE_RE = re.compile(
    r"^\s*(?:template\s*<[^>]*>\s*)?(class|struct|namespace|enum(?:\s+class)?)\s+"
    r"([A-Za-z_]\w*)"
)
_CPP_FUNC_RE = re.compile(
    r"^\s*(?:template\s*<[^>]*>\s*)?(?:(?:inline|static|virtual|constexpr|extern|explicit)\s+)*"
    r"(?:[\w:<>&*\s]+?\s+)?([A-Za-z_~][\w:~]*)\s*\([^;]*\)\s*"
    r"(?:const\s*)?(?:noexcept(?:\([^)]*\))?\s*)?(?:override\s*)?(?:final\s*)?(?:->[^{;]+)?\{"
)
_CONTROL_KEYWORDS: frozenset[str] = frozenset(
    {
        "if",
        "else",
        "for",
        "while",
        "switch",
        "catch",
        "do",
        "try",
        "return",
        "sizeof",
        "typeof",
        "match",
        "loop",
        "case",
        "default",
        "new",
        "delete",
    }
)


# ---------------------------------------------------------------------------
# Strict Pydantic domain models & read-only file reader protocol
# ---------------------------------------------------------------------------


class ReviewLens(StrEnum):
    """Deterministic review specialist lenses dispatched by risk profile."""

    CORE_CORRECTNESS = "core_correctness"
    SECURITY_BOUNDARY = "security_boundary"
    CONCURRENCY_STATE_MACHINE = "concurrency_state_machine"
    CONTRACT_SCHEMA_COMPAT = "contract_schema_compat"


class ContextManifestItem(BaseModel):
    """Pinned per-file diff manifest entry used for risk classification and context lookup."""

    model_config = ConfigDict(extra="forbid")

    path: str
    change_kind: str = "M"
    old_mode: str | None = None
    new_mode: str | None = None
    byte_size: int = 0
    is_binary: bool = False
    old_path: str | None = None

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        norm = _normalize_rel_path(value)
        if not norm:
            raise ValueError("Manifest path must be non-empty")
        return norm

    @field_validator("old_path")
    @classmethod
    def _validate_old_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_rel_path(value)

    @field_validator("byte_size")
    @classmethod
    def _validate_byte_size(cls, value: int) -> int:
        if value < 0:
            raise ValueError("byte_size must be non-negative")
        return value


class SemanticChunk(BaseModel):
    """A semantically aligned diff chunk with exact UTF-8 byte offsets into the source diff."""

    model_config = ConfigDict(extra="forbid")

    file_path: str
    start_line: int
    end_line: int
    symbol_name: str | None = None
    symbol_kind: str | None = None
    enclosing_signature: str | None = None
    diff_text: str
    byte_length: int
    source_byte_start: int
    source_byte_end: int

    @model_validator(mode="after")
    def _validate_invariants(self) -> SemanticChunk:
        if self.start_line < 0 or self.end_line < self.start_line:
            raise ValueError(
                f"Invalid line span [{self.start_line}, {self.end_line}] for {self.file_path}"
            )
        if self.source_byte_start < 0 or self.source_byte_end < self.source_byte_start:
            raise ValueError(
                f"Invalid byte interval [{self.source_byte_start}, {self.source_byte_end})"
            )
        actual_bytes = len(self.diff_text.encode("utf-8"))
        if self.byte_length != actual_bytes:
            raise ValueError(
                f"byte_length ({self.byte_length}) does not match UTF-8 length ({actual_bytes})"
            )
        return self


class SignatureDelta(BaseModel):
    """Before/after public API signature change for a modified symbol."""

    model_config = ConfigDict(extra="forbid")

    file_path: str
    symbol_name: str
    symbol_kind: str
    before_signature: str | None = None
    after_signature: str | None = None
    change_kind: str


class CallerReference(BaseModel):
    """A bounded direct caller, subclass, or import site referencing a changed symbol."""

    model_config = ConfigDict(extra="forbid")

    caller_path: str
    line: int
    enclosing_symbol: str | None = None
    target_symbol: str
    excerpt: str

    @field_validator("line")
    @classmethod
    def _validate_line(cls, value: int) -> int:
        if value < 1:
            raise ValueError("CallerReference.line must be >= 1")
        return value


class CrossModuleInterfacePack(BaseModel):
    """Localized signature deltas, cross-module caller references, and explicit unresolved edges."""

    model_config = ConfigDict(extra="forbid")

    signature_deltas: list[SignatureDelta] = Field(default_factory=list)
    caller_references: list[CallerReference] = Field(default_factory=list)
    unresolved_edges: list[str] = Field(default_factory=list)
    rendered_markdown: str = ""
    byte_size: int = 0

    @model_validator(mode="after")
    def _validate_byte_size(self) -> CrossModuleInterfacePack:
        actual = len(self.rendered_markdown.encode("utf-8"))
        if self.byte_size != actual:
            raise ValueError(
                f"byte_size ({self.byte_size}) does not match rendered_markdown UTF-8 ({actual})"
            )
        return self


class ReviewContextPack(BaseModel):
    """Combined semantic diff chunks, cross-module interface context, and risk lens profile."""

    model_config = ConfigDict(extra="forbid")

    chunks: list[SemanticChunk] = Field(default_factory=list)
    interface_pack: CrossModuleInterfacePack
    risk_lenses: list[ReviewLens] = Field(default_factory=list)
    risk_reasons: dict[str, list[str]] = Field(default_factory=dict)
    inline_context_included: bool = True
    total_bytes: int = 0
    truncated: bool = False


@runtime_checkable
class ContextFileReader(Protocol):
    """Read-only repository file reader protocol.

    Callers supply an isolated, hook-disabled sandbox reader (or `InMemoryContextFileReader`
    in unit tests). This module never executes `subprocess` or `git`.
    """

    def list_paths(self) -> Sequence[str]:
        """List tracked repository-relative POSIX file paths."""
        ...

    def read_text(
        self,
        rel_path: str,
        *,
        max_bytes: int = DEFAULT_MAX_FILE_READ_BYTES,
    ) -> str | None:
        """Read UTF-8 text for `rel_path`, returning `None` if missing, binary, or oversized."""
        ...


class InMemoryContextFileReader:
    """Pure in-memory `ContextFileReader` implementation for deterministic unit testing."""

    def __init__(self, files: Mapping[str, str | bytes]) -> None:
        normalized: dict[str, str | bytes] = {}
        for raw_path, content in files.items():
            norm = _normalize_rel_path(raw_path)
            if norm and not _is_unsafe_rel_path(norm):
                normalized[norm] = content
        self._files = normalized
        self._sorted_paths = tuple(sorted(normalized))

    def list_paths(self) -> Sequence[str]:
        return self._sorted_paths

    def read_text(
        self,
        rel_path: str,
        *,
        max_bytes: int = DEFAULT_MAX_FILE_READ_BYTES,
    ) -> str | None:
        norm = _normalize_rel_path(rel_path)
        if not norm or _is_unsafe_rel_path(norm) or max_bytes <= 0:
            return None
        content = self._files.get(norm)
        if content is None:
            return None
        if isinstance(content, bytes):
            if len(content) > max_bytes or b"\x00" in content[:8192]:
                return None
            try:
                return content.decode("utf-8")
            except UnicodeDecodeError:
                return None
        if "\x00" in content[:8192]:
            return None
        if len(content.encode("utf-8")) > max_bytes:
            return None
        return content


@dataclass(frozen=True)
class SymbolSpan:
    """Resolved symbol span in 1-indexed source lines."""

    symbol_name: str
    symbol_kind: str
    signature: str
    start_line: int
    end_line: int
    is_public: bool = True


@runtime_checkable
class SymbolSpanExtractor(Protocol):
    """Optional external symbol extractor hook (for example, backed by `tree-sitter`)."""

    def __call__(self, file_path: str, source: str) -> Sequence[SymbolSpan] | None: ...


# ---------------------------------------------------------------------------
# Path, UTF-8, and unified diff helpers
# ---------------------------------------------------------------------------


def _normalize_rel_path(path: str | None) -> str | None:
    if path is None:
        return None
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned or None


def _is_unsafe_rel_path(path: str) -> bool:
    if path.startswith("/"):
        return True
    parts = PurePosixPath(path).parts
    return ".." in parts


def _utf8_prefix_end(raw: bytes, limit: int) -> int:
    """Return the largest byte index <= `limit` that lands on a UTF-8 codepoint boundary."""
    if limit <= 0:
        return 0
    if limit >= len(raw):
        return len(raw)
    idx = limit
    # Back up over trailing UTF-8 continuation bytes (10xxxxxx).
    while idx > 0 and (raw[idx] & 0xC0) == 0x80:
        idx -= 1
    return idx


def _truncate_utf8(text: str, max_bytes: int, *, suffix: str = "") -> tuple[str, bool]:
    """Truncate `text` to at most `max_bytes` UTF-8 bytes without splitting codepoints."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False
    if max_bytes <= 0:
        return "", True
    suffix_raw = suffix.encode("utf-8")
    if suffix and len(suffix_raw) <= max_bytes:
        cut = _utf8_prefix_end(raw, max_bytes - len(suffix_raw))
        return raw[:cut].decode("utf-8") + suffix, True
    cut = _utf8_prefix_end(raw, max_bytes)
    return raw[:cut].decode("utf-8"), True


def _unescape_git_c_quoted(inner: str) -> str:
    raw = bytearray()
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            if (
                i + 3 < n
                and "0" <= nxt <= "3"
                and "0" <= inner[i + 2] <= "7"
                and "0" <= inner[i + 3] <= "7"
            ):
                raw.append(int(inner[i + 1 : i + 4], 8))
                i += 4
                continue
            if nxt in _GIT_SIMPLE_ESCAPES:
                raw.append(_GIT_SIMPLE_ESCAPES[nxt])
                i += 2
                continue
            raw.extend(nxt.encode("utf-8"))
            i += 2
            continue
        raw.extend(ch.encode("utf-8"))
        i += 1
    return raw.decode("utf-8", errors="replace")


def _consume_quoted_token(text: str, start: int) -> tuple[str, int] | None:
    if start >= len(text) or text[start] != '"':
        return None
    i = start + 1
    n = len(text)
    while i < n:
        if text[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if text[i] == '"':
            return _unescape_git_c_quoted(text[start + 1 : i]), i + 1
        i += 1
    return None


def _unquote_diff_path(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        return _unescape_git_c_quoted(cleaned[1:-1])
    return cleaned


def _strip_ab_prefix(raw: str, prefix: str) -> str:
    unquoted = _unquote_diff_path(raw)
    if unquoted.startswith(prefix):
        return unquoted[len(prefix) :]
    return unquoted


def _strip_diff_header_timestamp(candidate: str) -> str:
    if candidate.startswith('"'):
        parsed = _consume_quoted_token(candidate, 0)
        if parsed is not None:
            return f'"{candidate[1 : parsed[1] - 1]}"'
    if "\t" in candidate:
        return candidate.split("\t", 1)[0]
    return candidate


def _parse_diff_git_header(line: str) -> tuple[str | None, str | None]:
    rest = line[len("diff --git ") :]
    if not rest:
        return None, None

    if rest.startswith('"'):
        parsed_first = _consume_quoted_token(rest, 0)
        if parsed_first is None:
            return None, None
        raw_a, pos = parsed_first
        a_path = raw_a[2:] if raw_a.startswith("a/") else raw_a
        if pos >= len(rest) or rest[pos] != " ":
            return a_path, None
        second_str = rest[pos + 1 :]
        if second_str.startswith('"'):
            parsed_second = _consume_quoted_token(second_str, 0)
            if parsed_second is None:
                return a_path, None
            raw_b = parsed_second[0]
        else:
            raw_b = second_str
        b_path = raw_b[2:] if raw_b.startswith("b/") else raw_b
        return a_path, b_path

    if rest.startswith("a/") and rest.endswith('"'):
        marker = ' "b/'
        idx = rest.rfind(marker)
        if idx != -1:
            a_path = rest[2:idx]
            parsed_second = _consume_quoted_token(rest, idx + 1)
            if parsed_second is not None:
                raw_b = parsed_second[0]
                b_path = raw_b[2:] if raw_b.startswith("b/") else raw_b
                return a_path, b_path

    if rest.startswith("a/"):
        split_positions: list[int] = []
        search_from = 2
        while True:
            pos = rest.find(" b/", search_from)
            if pos == -1:
                break
            split_positions.append(pos)
            search_from = pos + 1
        if split_positions:
            for pos in split_positions:
                left = rest[2:pos]
                right = rest[pos + 3 :]
                if left == right:
                    return left, right
            pos = split_positions[-1]
            return rest[2:pos], rest[pos + 3 :]

    return None, None


@dataclass(frozen=True)
class _ByteLine:
    text: str
    byte_start: int
    byte_end: int


def _split_lines_with_byte_offsets(text: str) -> list[_ByteLine]:
    """Split `text` strictly on `\\n` while recording exact UTF-8 byte offsets."""
    lines: list[_ByteLine] = []
    pos = 0
    byte_cursor = 0
    n = len(text)
    while pos < n:
        nl = text.find("\n", pos)
        if nl == -1:
            segment = text[pos:]
            pos = n
        else:
            segment = text[pos : nl + 1]
            pos = nl + 1
        seg_bytes = len(segment.encode("utf-8"))
        lines.append(
            _ByteLine(text=segment, byte_start=byte_cursor, byte_end=byte_cursor + seg_bytes)
        )
        byte_cursor += seg_bytes
    return lines


@dataclass(frozen=True)
class _ParsedHunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header_context: str
    lines: list[_ByteLine]
    changed_new_lines: tuple[int, ...]
    start_line: int
    end_line: int
    byte_start: int
    byte_end: int


@dataclass(frozen=True)
class _ParsedFileDiff:
    file_path: str
    old_path: str | None
    change_kind: str
    old_mode: str | None
    new_mode: str | None
    is_binary: bool
    header_lines: list[_ByteLine]
    hunks: list[_ParsedHunk]
    byte_start: int
    byte_end: int


def _parse_file_section_metadata(
    header_lines: Sequence[_ByteLine],
) -> tuple[str, str | None, str, str | None, str | None, bool]:
    rename_from: str | None = None
    rename_to: str | None = None
    plus_path: str | None = None
    minus_path: str | None = None
    header_a: str | None = None
    header_b: str | None = None
    old_mode: str | None = None
    new_mode: str | None = None
    index_mode: str | None = None
    is_new = False
    is_deleted = False
    is_binary = False

    for bl in header_lines:
        line = bl.text.rstrip("\r\n")
        if line.startswith("diff --git "):
            header_a, header_b = _parse_diff_git_header(line)
        elif line.startswith("rename from "):
            rename_from = _unquote_diff_path(line[len("rename from ") :])
        elif line.startswith("rename to "):
            rename_to = _unquote_diff_path(line[len("rename to ") :])
        elif line.startswith("new file mode "):
            is_new = True
            new_mode = line[len("new file mode ") :].strip()
        elif line.startswith("deleted file mode "):
            is_deleted = True
            old_mode = line[len("deleted file mode ") :].strip()
        elif line.startswith("old mode "):
            old_mode = line[len("old mode ") :].strip()
        elif line.startswith("new mode "):
            new_mode = line[len("new mode ") :].strip()
        elif line.startswith("index "):
            idx_match = _INDEX_MODE_RE.match(line)
            if idx_match is not None:
                index_mode = idx_match.group(1)
        elif line.startswith("Binary files ") or line == "GIT binary patch":
            is_binary = True
        elif line.startswith("+++ "):
            candidate = _strip_diff_header_timestamp(line[4:].strip())
            if candidate == "/dev/null":
                is_deleted = True
            else:
                plus_path = _strip_ab_prefix(candidate, "b/")
        elif line.startswith("--- "):
            candidate = _strip_diff_header_timestamp(line[4:].strip())
            if candidate == "/dev/null":
                is_new = True
            else:
                minus_path = _strip_ab_prefix(candidate, "a/")

    if index_mode is not None:
        if old_mode is None and not is_new:
            old_mode = index_mode
        if new_mode is None and not is_deleted:
            new_mode = index_mode

    file_path = "(unknown)"
    for resolved in (rename_to, plus_path, header_b, minus_path, header_a):
        norm = _normalize_rel_path(resolved)
        if norm:
            file_path = norm
            break

    old_path_norm: str | None = None
    for candidate_old in (rename_from, minus_path, header_a):
        norm_old = _normalize_rel_path(candidate_old)
        if norm_old and norm_old != file_path:
            old_path_norm = norm_old
            break

    if rename_to is not None or (old_path_norm is not None and old_path_norm != file_path):
        change_kind = "R"
    elif is_new:
        change_kind = "A"
    elif is_deleted:
        change_kind = "D"
    else:
        change_kind = "M"

    return file_path, old_path_norm, change_kind, old_mode, new_mode, is_binary


def _parse_single_hunk(hunk_lines: list[_ByteLine]) -> _ParsedHunk:
    header_str = hunk_lines[0].text.rstrip("\r\n")
    match = _HUNK_HEADER_RE.match(header_str)
    if match is None:
        return _ParsedHunk(
            old_start=1,
            old_count=0,
            new_start=1,
            new_count=0,
            header_context="",
            lines=hunk_lines,
            changed_new_lines=(),
            start_line=1,
            end_line=1,
            byte_start=hunk_lines[0].byte_start,
            byte_end=hunk_lines[-1].byte_end,
        )

    old_start = int(match.group(1))
    old_count = int(match.group(2)) if match.group(2) is not None else 1
    new_start = int(match.group(3))
    new_count = int(match.group(4)) if match.group(4) is not None else 1
    header_context = (match.group(5) or "").strip()

    cur_new = new_start
    changed_new: list[int] = []
    for bl in hunk_lines[1:]:
        raw_line = bl.text
        if raw_line.startswith("\\"):
            continue
        if raw_line.startswith("+"):
            changed_new.append(max(1, cur_new))
            cur_new += 1
        elif raw_line.startswith("-"):
            changed_new.append(max(1, cur_new))
        else:
            cur_new += 1

    if new_count > 0:
        start_line = max(1, new_start)
        end_line = max(start_line, new_start + new_count - 1)
    elif changed_new:
        start_line = min(changed_new)
        end_line = max(changed_new)
    else:
        start_line = max(0, new_start)
        end_line = start_line

    return _ParsedHunk(
        old_start=old_start,
        old_count=old_count,
        new_start=new_start,
        new_count=new_count,
        header_context=header_context,
        lines=hunk_lines,
        changed_new_lines=tuple(changed_new),
        start_line=start_line,
        end_line=end_line,
        byte_start=hunk_lines[0].byte_start,
        byte_end=hunk_lines[-1].byte_end,
    )


def _parse_unified_diff(diff_text: str) -> list[_ParsedFileDiff]:
    """Parse a multi-file unified diff into structured sections with exact UTF-8 byte offsets."""
    if not diff_text or not diff_text.strip():
        return []

    byte_lines = _split_lines_with_byte_offsets(diff_text)
    has_diff_git = any(bl.text.startswith("diff --git ") for bl in byte_lines)

    raw_sections: list[list[_ByteLine]] = []
    current: list[_ByteLine] = []
    for idx, bl in enumerate(byte_lines):
        if has_diff_git:
            is_boundary = bl.text.startswith("diff --git ")
        else:
            is_boundary = (
                bl.text.startswith("--- ")
                and idx + 1 < len(byte_lines)
                and byte_lines[idx + 1].text.startswith("+++ ")
            )
        if is_boundary and current:
            # Attach leading preamble (before the first diff --git) onto the first section.
            has_real_header = any(line.text.startswith(("diff --git ", "--- ")) for line in current)
            if has_real_header:
                raw_sections.append(current)
                current = [bl]
            else:
                current.append(bl)
        else:
            current.append(bl)
    if current:
        raw_sections.append(current)

    parsed_files: list[_ParsedFileDiff] = []
    for section_lines in raw_sections:
        header_lines: list[_ByteLine] = []
        hunk_groups: list[list[_ByteLine]] = []
        current_hunk: list[_ByteLine] | None = None

        for bl in section_lines:
            if bl.text.startswith("@@ "):
                if current_hunk is not None:
                    hunk_groups.append(current_hunk)
                current_hunk = [bl]
            elif current_hunk is not None:
                current_hunk.append(bl)
            else:
                header_lines.append(bl)
        if current_hunk is not None:
            hunk_groups.append(current_hunk)

        file_path, old_path, change_kind, old_mode, new_mode, is_binary = (
            _parse_file_section_metadata(header_lines)
        )
        hunks = [_parse_single_hunk(group) for group in hunk_groups]
        parsed_files.append(
            _ParsedFileDiff(
                file_path=file_path,
                old_path=old_path,
                change_kind=change_kind,
                old_mode=old_mode,
                new_mode=new_mode,
                is_binary=is_binary,
                header_lines=header_lines,
                hunks=hunks,
                byte_start=section_lines[0].byte_start,
                byte_end=section_lines[-1].byte_end,
            )
        )
    return parsed_files


def extract_manifest_from_diff(diff_text: str) -> list[ContextManifestItem]:
    """Derive a deterministic list of `ContextManifestItem` records from a unified diff."""
    items: list[ContextManifestItem] = []
    for section in _parse_unified_diff(diff_text):
        items.append(
            ContextManifestItem(
                path=section.file_path,
                change_kind=section.change_kind,
                old_mode=section.old_mode,
                new_mode=section.new_mode,
                byte_size=section.byte_end - section.byte_start,
                is_binary=section.is_binary,
                old_path=section.old_path,
            )
        )
    return items


# ---------------------------------------------------------------------------
# Python AST & multi-language symbol/brace extraction
# ---------------------------------------------------------------------------


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _format_py_func_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_str = ast.unparse(node.args)
    ret_str = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return _collapse_ws(f"{prefix} {node.name}({args_str}){ret_str}")


def _classify_py_class_kind(node: ast.ClassDef) -> str:
    for base in node.bases:
        base_str = ast.unparse(base)
        leaf = base_str.split("[", 1)[0].rsplit(".", 1)[-1]
        if leaf == "Protocol":
            return "protocol"
        if leaf == "BaseModel":
            return "pydantic_model"
    return "class"


def _is_dataclass_decorated(node: ast.ClassDef) -> bool:
    for dec in node.decorator_list:
        dec_str = ast.unparse(dec).split("(", 1)[0].rsplit(".", 1)[-1]
        if dec_str == "dataclass":
            return True
    return False


def _format_py_class_signature(node: ast.ClassDef, class_kind: str) -> str:
    base_parts = [ast.unparse(base) for base in node.bases]
    for kw in node.keywords:
        if kw.arg:
            base_parts.append(f"{kw.arg}={ast.unparse(kw.value)}")
    header = f"class {node.name}({', '.join(base_parts)})" if base_parts else f"class {node.name}"

    include_fields = class_kind in {"pydantic_model", "protocol"} or _is_dataclass_decorated(node)
    if not include_fields:
        return _collapse_ws(header)

    fields: list[str] = []
    for stmt in node.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            fname = stmt.target.id
            if fname.startswith("_") or fname == "model_config":
                continue
            ann = ast.unparse(stmt.annotation)
            if ann.startswith("ClassVar") or ".ClassVar" in ann:
                continue
            if stmt.value is not None:
                default_val = _collapse_ws(ast.unparse(stmt.value))
                if len(default_val) > 48:
                    default_val = default_val[:45] + "..."
                fields.append(f"{fname}: {ann} = {default_val}")
            else:
                fields.append(f"{fname}: {ann}")
    if fields:
        return _collapse_ws(f"{header} {{ {'; '.join(fields)} }}")
    return _collapse_ws(header)


def _node_start_line(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    lines = [node.lineno]
    lines.extend(dec.lineno for dec in node.decorator_list)
    return min(lines)


def _extract_python_symbol_spans(source: str) -> list[SymbolSpan] | None:
    """Extract Python class/function/method symbol spans via stdlib `ast`."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None

    spans: list[SymbolSpan] = []

    def _visit(
        body: Sequence[ast.stmt],
        class_stack: tuple[str, ...],
        parent_public: bool,
        inside_function: bool,
    ) -> None:
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                qual_name = ".".join((*class_stack, stmt.name))
                class_kind = _classify_py_class_kind(stmt)
                is_pub = parent_public and not inside_function and not stmt.name.startswith("_")
                spans.append(
                    SymbolSpan(
                        symbol_name=qual_name,
                        symbol_kind=class_kind,
                        signature=_format_py_class_signature(stmt, class_kind),
                        start_line=_node_start_line(stmt),
                        end_line=stmt.end_lineno or stmt.lineno,
                        is_public=is_pub,
                    )
                )
                _visit(stmt.body, (*class_stack, stmt.name), is_pub, inside_function)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_async = isinstance(stmt, ast.AsyncFunctionDef)
                if class_stack:
                    qual_name = ".".join((*class_stack, stmt.name))
                    kind = "async_method" if is_async else "method"
                    is_pub = (
                        parent_public
                        and not inside_function
                        and (not stmt.name.startswith("_") or stmt.name in {"__init__", "__call__"})
                    )
                else:
                    qual_name = stmt.name
                    kind = "async_function" if is_async else "function"
                    is_pub = parent_public and not inside_function and not stmt.name.startswith("_")
                spans.append(
                    SymbolSpan(
                        symbol_name=qual_name,
                        symbol_kind=kind,
                        signature=_format_py_func_signature(stmt),
                        start_line=_node_start_line(stmt),
                        end_line=stmt.end_lineno or stmt.lineno,
                        is_public=is_pub,
                    )
                )
                _visit(stmt.body, class_stack, False, True)

    _visit(tree.body, (), True, False)
    return spans


def _strip_comments_and_strings_preserving_lines(source: str, ext: str) -> list[str]:
    """Return per-line code skeletons with strings and comments replaced by spaces."""
    allow_single_string = ext in _TS_JS_EXTENSIONS
    allow_backtick = ext in (_TS_JS_EXTENSIONS | _GO_EXTENSIONS)
    out: list[str] = []
    n = len(source)
    i = 0
    in_block_comment = False
    in_backtick = False

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if in_block_comment:
            if ch == "*" and nxt == "/":
                out.append("  ")
                i += 2
                in_block_comment = False
            elif ch == "\n":
                out.append("\n")
                i += 1
            else:
                out.append(" ")
                i += 1
            continue

        if in_backtick:
            if ch == "\\" and ext in _TS_JS_EXTENSIONS and i + 1 < n:
                out.append("  ")
                i += 2
            elif ch == "`":
                out.append(" ")
                i += 1
                in_backtick = False
            elif ch == "\n":
                out.append("\n")
                i += 1
            else:
                out.append(" ")
                i += 1
            continue

        if ch == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue

        if ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            in_block_comment = True
            continue

        if ch == '"':
            out.append(" ")
            i += 1
            while i < n:
                c2 = source[i]
                if c2 == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                    continue
                if c2 == '"':
                    out.append(" ")
                    i += 1
                    break
                if c2 == "\n":
                    out.append("\n")
                    i += 1
                    break
                out.append(" ")
                i += 1
            continue

        if ch == "`" and allow_backtick:
            out.append(" ")
            i += 1
            in_backtick = True
            continue

        if ch == "'":
            if allow_single_string:
                out.append(" ")
                i += 1
                while i < n:
                    c2 = source[i]
                    if c2 == "\\" and i + 1 < n:
                        out.append("  ")
                        i += 2
                        continue
                    if c2 == "'":
                        out.append(" ")
                        i += 1
                        break
                    if c2 == "\n":
                        out.append("\n")
                        i += 1
                        break
                    out.append(" ")
                    i += 1
                continue
            # C/C++/Rust/Go char literal like 'a' or '\n' (avoids Rust lifetimes like 'a)
            if i + 2 < n and source[i + 1] != "\\" and source[i + 2] == "'":
                out.append("   ")
                i += 3
                continue
            if i + 3 < n and source[i + 1] == "\\" and source[i + 3] == "'":
                out.append("    ")
                i += 4
                continue

        out.append(ch)
        i += 1

    return "".join(out).split("\n")


def _match_brace_lang_declaration(
    line: str,
    ext: str,
    inside_class: str | None,
) -> tuple[str, str, bool] | None:
    """Match a TS/JS/Go/Rust/C++ symbol declaration line -> (symbol_name, kind, is_public)."""
    stripped = line.strip()
    if not stripped or stripped.startswith(("//", "/*", "*", "#")):
        return None

    if ext in _TS_JS_EXTENSIONS:
        m = _TS_DECL_RE.match(line)
        if m:
            raw_kind, name = m.group(1), m.group(2)
            kind = "function" if raw_kind.startswith("function") else raw_kind
            is_pub = "export" in stripped.split(raw_kind, 1)[0] and not name.startswith("_")
            return name, kind, is_pub
        m_const = _TS_CONST_FN_RE.match(line)
        if m_const:
            name = m_const.group(1)
            is_pub = stripped.startswith("export ") and not name.startswith("_")
            return name, "function", is_pub
        if inside_class is not None:
            m_method = _TS_METHOD_RE.match(line)
            if m_method:
                name = m_method.group(1)
                if name not in _CONTROL_KEYWORDS:
                    is_pub = not stripped.startswith("private ") and not name.startswith("_")
                    return f"{inside_class}.{name}", "method", is_pub
        return None

    if ext in _GO_EXTENSIONS:
        m_fn = _GO_FUNC_RE.match(line)
        if m_fn:
            recv_type, name = m_fn.group(1), m_fn.group(2)
            qual = f"{recv_type}.{name}" if recv_type else name
            kind = "method" if recv_type else "function"
            is_pub = bool(name) and name[0].isupper()
            return qual, kind, is_pub
        m_type = _GO_TYPE_RE.match(line)
        if m_type:
            name, kind = m_type.group(1), m_type.group(2)
            return name, kind, bool(name) and name[0].isupper()
        return None

    if ext in _RUST_EXTENSIONS:
        m_rs = _RUST_DECL_RE.match(line)
        if m_rs:
            kind_raw, name = m_rs.group(1), m_rs.group(2)
            kind = "function" if kind_raw == "fn" else kind_raw
            is_pub = stripped.startswith("pub")
            if inside_class and kind == "function":
                return f"{inside_class}.{name}", "method", is_pub
            return name, kind, is_pub
        return None

    if ext in _CPP_EXTENSIONS:
        m_type = _CPP_TYPE_RE.match(line)
        if m_type:
            raw_kind, name = m_type.group(1), m_type.group(2)
            kind = "enum" if raw_kind.startswith("enum") else raw_kind
            return name, kind, not name.startswith("_")
        m_fn = _CPP_FUNC_RE.match(line)
        if m_fn:
            name = m_fn.group(1)
            leaf = name.rsplit("::", 1)[-1]
            if leaf not in _CONTROL_KEYWORDS:
                is_pub = "static " not in stripped.split(name, 1)[0] and not leaf.startswith("_")
                qual = f"{inside_class}.{name}" if inside_class and "::" not in name else name
                kind = "method" if (inside_class or "::" in name) else "function"
                return qual, kind, is_pub
        return None

    return None


def _extract_brace_lang_symbol_spans(file_path: str, source: str) -> list[SymbolSpan]:
    """Deterministic symbol/brace span extractor for TS/JS/Go/Rust/C++ without native deps."""
    ext = PurePosixPath(file_path).suffix.lower()
    if ext not in _BRACE_LANG_EXTENSIONS:
        return []

    raw_lines = source.split("\n")
    skeleton_lines = _strip_comments_and_strings_preserving_lines(source, ext)
    total_lines = len(raw_lines)

    spans: list[SymbolSpan] = []
    # Stack items: (symbol_name, kind, is_public, start_line, open_depth, signature, brace_line)
    active_blocks: list[tuple[str, str, bool, int, int, str, int]] = []
    depth = 0

    for idx in range(total_lines):
        lineno = idx + 1
        raw_line = raw_lines[idx]
        skel = skeleton_lines[idx] if idx < len(skeleton_lines) else ""

        enclosing_container: str | None = None
        for item in reversed(active_blocks):
            if item[1] in {"class", "struct", "interface", "impl", "trait", "namespace"}:
                enclosing_container = item[0]
                break

        decl = _match_brace_lang_declaration(raw_line, ext, enclosing_container)
        opens = skel.count("{")
        closes = skel.count("}")

        if decl is not None:
            sym_name, sym_kind, is_pub = decl
            sig_lines = [raw_line.strip()]
            has_open_brace = opens > 0
            # Look ahead briefly for multi-line signatures ending with `{`.
            look_end = min(total_lines, idx + 5)
            brace_line_idx = idx
            if not has_open_brace and not raw_line.rstrip().endswith(";"):
                for j in range(idx + 1, look_end):
                    sig_lines.append(raw_lines[j].strip())
                    if "{" in (skeleton_lines[j] if j < len(skeleton_lines) else ""):
                        has_open_brace = True
                        brace_line_idx = j
                        break
                    if raw_lines[j].rstrip().endswith(";"):
                        break

            sig_text = _collapse_ws(" ".join(sig_lines))
            if "{" in sig_text:
                sig_text = sig_text.split("{", 1)[0].strip()

            if has_open_brace:
                if brace_line_idx == idx:
                    # Brace opens on this line.
                    entry_depth = depth
                    depth = max(0, depth + opens - closes)
                    if depth <= entry_depth:
                        # Single-line `{ ... }` definition.
                        spans.append(
                            SymbolSpan(
                                symbol_name=sym_name,
                                symbol_kind=sym_kind,
                                signature=sig_text,
                                start_line=lineno,
                                end_line=lineno,
                                is_public=is_pub,
                            )
                        )
                    else:
                        active_blocks.append(
                            (sym_name, sym_kind, is_pub, lineno, entry_depth, sig_text, lineno)
                        )
                else:
                    # Multi-line signature: brace opens on `brace_line_idx + 1`.
                    active_blocks.append(
                        (
                            sym_name,
                            sym_kind,
                            is_pub,
                            lineno,
                            depth,
                            sig_text,
                            brace_line_idx + 1,
                        )
                    )
                    depth = max(0, depth + opens - closes)
                continue
            elif sym_kind in {"type", "interface", "struct", "enum"}:
                spans.append(
                    SymbolSpan(
                        symbol_name=sym_name,
                        symbol_kind=sym_kind,
                        signature=sig_text.rstrip(";").strip(),
                        start_line=lineno,
                        end_line=lineno,
                        is_public=is_pub,
                    )
                )

        depth = max(0, depth + opens - closes)
        while active_blocks and lineno >= active_blocks[-1][6] and depth <= active_blocks[-1][4]:
            sym_name, sym_kind, is_pub, start_ln, _, sig_text, _ = active_blocks.pop()
            spans.append(
                SymbolSpan(
                    symbol_name=sym_name,
                    symbol_kind=sym_kind,
                    signature=sig_text,
                    start_line=start_ln,
                    end_line=lineno,
                    is_public=is_pub,
                )
            )

    # Close any unclosed blocks gracefully at EOF (syntax error / truncated file resilience).
    while active_blocks:
        sym_name, sym_kind, is_pub, start_ln, _, sig_text, _ = active_blocks.pop()
        spans.append(
            SymbolSpan(
                symbol_name=sym_name,
                symbol_kind=sym_kind,
                signature=sig_text,
                start_line=start_ln,
                end_line=max(start_ln, total_lines),
                is_public=is_pub,
            )
        )

    spans.sort(key=lambda sp: (sp.start_line, -(sp.end_line - sp.start_line), sp.symbol_name))
    return spans


def _try_optional_tree_sitter_spans(file_path: str, source: str) -> list[SymbolSpan] | None:
    """Attempt optional `tree_sitter` extraction if installed; return `None` if unavailable."""
    if importlib.util.find_spec("tree_sitter") is None:
        return None
    ext = PurePosixPath(file_path).suffix.lower()
    lang_module_map = {
        ".ts": ("tree_sitter_typescript", "language_typescript"),
        ".tsx": ("tree_sitter_typescript", "language_tsx"),
        ".js": ("tree_sitter_javascript", "language"),
        ".jsx": ("tree_sitter_javascript", "language"),
        ".go": ("tree_sitter_go", "language"),
        ".rs": ("tree_sitter_rust", "language"),
        ".c": ("tree_sitter_c", "language"),
        ".cpp": ("tree_sitter_cpp", "language"),
        ".cc": ("tree_sitter_cpp", "language"),
        ".hpp": ("tree_sitter_cpp", "language"),
    }
    entry = lang_module_map.get(ext)
    if entry is None or importlib.util.find_spec(entry[0]) is None:
        return None

    try:
        ts = importlib.import_module("tree_sitter")
        lang_mod = importlib.import_module(entry[0])
        lang_fn = getattr(lang_mod, entry[1])
        language = ts.Language(lang_fn())
        parser = ts.Parser(language)
        raw_bytes = source.encode("utf-8")
        tree = parser.parse(raw_bytes)
    except Exception:
        return None

    symbol_node_types = {
        "function_declaration": "function",
        "function_definition": "function",
        "function_item": "function",
        "method_declaration": "method",
        "method_definition": "method",
        "class_declaration": "class",
        "class_specifier": "class",
        "interface_declaration": "interface",
        "struct_item": "struct",
        "struct_specifier": "struct",
        "trait_item": "trait",
        "impl_item": "impl",
        "type_declaration": "type",
    }
    lines = source.split("\n")
    spans: list[SymbolSpan] = []

    def _walk(node: Any) -> None:
        node_type = getattr(node, "type", "")
        if node_type in symbol_node_types:
            start_pt = getattr(node, "start_point", (0, 0))
            end_pt = getattr(node, "end_point", start_pt)
            start_row = int(start_pt[0]) + 1
            end_row = int(end_pt[0]) + 1
            child_by_field = getattr(node, "child_by_field_name", None)
            name_node = child_by_field("name") if callable(child_by_field) else None
            if name_node is not None:
                name_bytes = raw_bytes[name_node.start_byte : name_node.end_byte]
                sym_name = name_bytes.decode("utf-8", errors="replace").strip()
            else:
                sym_name = lines[start_row - 1].strip()[:60]
            sig = _collapse_ws(lines[start_row - 1].split("{", 1)[0])
            if sym_name:
                spans.append(
                    SymbolSpan(
                        symbol_name=sym_name,
                        symbol_kind=symbol_node_types[node_type],
                        signature=sig,
                        start_line=start_row,
                        end_line=max(start_row, end_row),
                        is_public=not sym_name.startswith("_"),
                    )
                )
        for child in getattr(node, "children", ()):
            _walk(child)

    _walk(tree.root_node)
    return spans or None


def _extract_symbol_spans(
    file_path: str,
    source: str | None,
    *,
    tree_sitter_extractor: SymbolSpanExtractor | None = None,
) -> list[SymbolSpan]:
    if not source:
        return []
    ext = PurePosixPath(file_path).suffix.lower()
    if ext in {".py", ".pyi"}:
        py_spans = _extract_python_symbol_spans(source)
        return py_spans if py_spans is not None else []
    if ext in _BRACE_LANG_EXTENSIONS:
        if tree_sitter_extractor is not None:
            custom = tree_sitter_extractor(file_path, source)
            if custom is not None:
                return list(custom)
        ts_spans = _try_optional_tree_sitter_spans(file_path, source)
        if ts_spans is not None:
            return ts_spans
        return _extract_brace_lang_symbol_spans(file_path, source)
    return []


def _parse_hunk_context_hint(header_context: str) -> tuple[str | None, str | None, str | None]:
    """Extract fallback symbol metadata from a unified diff `@@ ... @@ <context>` suffix."""
    ctx = header_context.strip()
    if not ctx:
        return None, None, None
    py_match = re.match(r"^(async\s+def|def|class)\s+([A-Za-z_]\w*)", ctx)
    if py_match:
        raw_kind, name = py_match.group(1), py_match.group(2)
        kind = (
            "async_function"
            if raw_kind.startswith("async")
            else ("function" if raw_kind == "def" else "class")
        )
        return name, kind, _collapse_ws(ctx.rstrip(":"))
    generic_match = re.match(
        r"^(?:export\s+)?(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?"
        r"(func|fn|function|class|struct|interface|trait|impl)\s+([A-Za-z_]\w*)",
        ctx,
    )
    if generic_match:
        raw_kind, name = generic_match.group(1), generic_match.group(2)
        kind = "function" if raw_kind in {"func", "fn", "function"} else raw_kind
        return name, kind, _collapse_ws(ctx.split("{", 1)[0])
    return None, None, None


def _resolve_enclosing_symbol(
    hunk: _ParsedHunk,
    spans: Sequence[SymbolSpan],
) -> SymbolSpan | None:
    """Find the tightest enclosing symbol covering all modified lines of `hunk`."""
    if not spans:
        return None
    if hunk.changed_new_lines:
        target_start = min(hunk.changed_new_lines)
        target_end = max(hunk.changed_new_lines)
    else:
        target_start = hunk.start_line
        target_end = hunk.end_line

    covering = [sp for sp in spans if sp.start_line <= target_start and sp.end_line >= target_end]
    if covering:
        covering.sort(key=lambda sp: (sp.end_line - sp.start_line, -sp.start_line, sp.symbol_name))
        return covering[0]
    return None


# ---------------------------------------------------------------------------
# Semantic diff chunker with exact UTF-8 byte intervals
# ---------------------------------------------------------------------------


def _split_byte_lines_to_chunks(
    file_path: str,
    lines: Sequence[_ByteLine],
    *,
    start_line: int,
    end_line: int,
    symbol_name: str | None,
    symbol_kind: str | None,
    enclosing_signature: str | None,
    max_chunk_bytes: int,
) -> list[SemanticChunk]:
    """Emit one or more `SemanticChunk`s strictly <= `max_chunk_bytes` with exact UTF-8 offsets."""
    if not lines:
        return []

    total_bytes = lines[-1].byte_end - lines[0].byte_start
    if total_bytes <= max_chunk_bytes:
        text = "".join(bl.text for bl in lines)
        return [
            SemanticChunk(
                file_path=file_path,
                start_line=start_line,
                end_line=end_line,
                symbol_name=symbol_name,
                symbol_kind=symbol_kind,
                enclosing_signature=enclosing_signature,
                diff_text=text,
                byte_length=total_bytes,
                source_byte_start=lines[0].byte_start,
                source_byte_end=lines[-1].byte_end,
            )
        ]

    chunks: list[SemanticChunk] = []
    acc: list[_ByteLine] = []
    acc_bytes = 0

    def _flush() -> None:
        nonlocal acc, acc_bytes
        if not acc:
            return
        text = "".join(item.text for item in acc)
        chunks.append(
            SemanticChunk(
                file_path=file_path,
                start_line=start_line,
                end_line=end_line,
                symbol_name=symbol_name,
                symbol_kind=symbol_kind,
                enclosing_signature=enclosing_signature,
                diff_text=text,
                byte_length=acc_bytes,
                source_byte_start=acc[0].byte_start,
                source_byte_end=acc[-1].byte_end,
            )
        )
        acc = []
        acc_bytes = 0

    for bl in lines:
        line_len = bl.byte_end - bl.byte_start
        if line_len > max_chunk_bytes:
            _flush()
            raw = bl.text.encode("utf-8")
            offset = 0
            while offset < len(raw):
                remaining = raw[offset:]
                cut = _utf8_prefix_end(remaining, max_chunk_bytes)
                if cut == 0:
                    # Single multi-byte character exceeds tiny cap: advance one full codepoint.
                    ch_bytes = remaining.decode("utf-8")[0].encode("utf-8")
                    cut = len(ch_bytes)
                piece = remaining[:cut]
                piece_text = piece.decode("utf-8")
                chunks.append(
                    SemanticChunk(
                        file_path=file_path,
                        start_line=start_line,
                        end_line=end_line,
                        symbol_name=symbol_name,
                        symbol_kind=symbol_kind,
                        enclosing_signature=enclosing_signature,
                        diff_text=piece_text,
                        byte_length=cut,
                        source_byte_start=bl.byte_start + offset,
                        source_byte_end=bl.byte_start + offset + cut,
                    )
                )
                offset += cut
            continue

        if acc and acc_bytes + line_len > max_chunk_bytes:
            _flush()
        acc.append(bl)
        acc_bytes += line_len

    _flush()
    return chunks


def chunk_diff_semantically(
    diff_text: str,
    *,
    file_reader: ContextFileReader | None = None,
    max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
    tree_sitter_extractor: SymbolSpanExtractor | None = None,
) -> list[SemanticChunk]:
    """Slice a unified diff along AST/symbol boundaries with exact UTF-8 source byte intervals.

    Guarantees:
    - Python `.py` hunks align onto complete enclosing `class`/`def`/`async def` boundaries
      via stdlib `ast` (falling back gracefully on syntax errors or top-level code).
    - TS/JS/Go/Rust/C++ hunks align onto deterministic symbol/brace boundaries (with optional
      `tree-sitter` hook).
    - Every emitted chunk respects `max_chunk_bytes` in UTF-8 bytes without splitting multi-byte
      characters and covers exact contiguous `[source_byte_start, source_byte_end)` intervals of
      `diff_text.encode("utf-8")`.
    """
    if max_chunk_bytes < 1:
        raise ValueError("max_chunk_bytes must be >= 1")
    if not diff_text or not diff_text.strip():
        return []

    parsed_files = _parse_unified_diff(diff_text)
    chunks: list[SemanticChunk] = []

    for section in parsed_files:
        if not section.hunks:
            chunks.extend(
                _split_byte_lines_to_chunks(
                    section.file_path,
                    section.header_lines,
                    start_line=0,
                    end_line=0,
                    symbol_name=None,
                    symbol_kind=None,
                    enclosing_signature=None,
                    max_chunk_bytes=max_chunk_bytes,
                )
            )
            continue

        source_text: str | None = None
        if file_reader is not None and not section.is_binary and section.change_kind != "D":
            source_text = file_reader.read_text(section.file_path)
        spans = _extract_symbol_spans(
            section.file_path,
            source_text,
            tree_sitter_extractor=tree_sitter_extractor,
        )

        # Resolve enclosing symbol metadata for each hunk.
        hunk_symbols: list[
            tuple[_ParsedHunk, SymbolSpan | None, str | None, str | None, str | None]
        ] = []
        for hunk in section.hunks:
            span = _resolve_enclosing_symbol(hunk, spans)
            if span is not None:
                hunk_symbols.append(
                    (hunk, span, span.symbol_name, span.symbol_kind, span.signature)
                )
            else:
                hint_name, hint_kind, hint_sig = _parse_hunk_context_hint(hunk.header_context)
                hunk_symbols.append((hunk, None, hint_name, hint_kind, hint_sig))

        # Coalesce consecutive hunks belonging to the SAME enclosing symbol when within budget.
        pending_header = list(section.header_lines)
        idx = 0
        while idx < len(hunk_symbols):
            first_hunk, first_span, sym_name, sym_kind, sym_sig = hunk_symbols[idx]
            group_lines: list[_ByteLine] = []
            if pending_header:
                group_lines.extend(pending_header)
                pending_header = []
            group_lines.extend(first_hunk.lines)

            group_start_line = (
                first_span.start_line if first_span is not None else first_hunk.start_line
            )
            group_end_line = first_span.end_line if first_span is not None else first_hunk.end_line
            group_bytes = group_lines[-1].byte_end - group_lines[0].byte_start

            next_idx = idx + 1
            while next_idx < len(hunk_symbols) and sym_name is not None:
                cand_hunk, cand_span, cand_name, cand_kind, _ = hunk_symbols[next_idx]
                same_symbol = (
                    cand_name == sym_name
                    and cand_kind == sym_kind
                    and (
                        first_span is None
                        or cand_span is None
                        or (
                            first_span.start_line == cand_span.start_line
                            and first_span.end_line == cand_span.end_line
                        )
                    )
                )
                if not same_symbol:
                    break
                cand_bytes = cand_hunk.byte_end - cand_hunk.byte_start
                if group_bytes + cand_bytes > max_chunk_bytes:
                    break
                group_lines.extend(cand_hunk.lines)
                group_bytes += cand_bytes
                if cand_span is None:
                    group_start_line = min(group_start_line, cand_hunk.start_line)
                    group_end_line = max(group_end_line, cand_hunk.end_line)
                next_idx += 1

            chunks.extend(
                _split_byte_lines_to_chunks(
                    section.file_path,
                    group_lines,
                    start_line=group_start_line,
                    end_line=group_end_line,
                    symbol_name=sym_name,
                    symbol_kind=sym_kind,
                    enclosing_signature=sym_sig,
                    max_chunk_bytes=max_chunk_bytes,
                )
            )
            idx = next_idx

    return chunks


# ---------------------------------------------------------------------------
# Signature delta extraction & cross-module caller discovery
# ---------------------------------------------------------------------------


def _reconstruct_before_text(after_text: str, section: _ParsedFileDiff) -> str | None:
    """Reconstruct pre-change file text by reversing unified diff hunks against `after_text`."""
    if not section.hunks:
        return after_text
    after_lines = after_text.splitlines(keepends=True)
    reconstructed: list[str] = []
    after_cursor = 0  # 0-based index into after_lines

    for hunk in section.hunks:
        target_idx = max(0, hunk.new_start - 1) if hunk.new_count > 0 else max(0, hunk.new_start)
        if target_idx < after_cursor or target_idx > len(after_lines):
            return None
        reconstructed.extend(after_lines[after_cursor:target_idx])

        pos = target_idx
        for bl in hunk.lines[1:]:
            raw = bl.text
            if raw.startswith("\\"):
                continue
            if raw.startswith(" "):
                reconstructed.append(raw[1:])
                pos += 1
            elif raw.startswith("-"):
                reconstructed.append(raw[1:])
            elif raw.startswith("+"):
                pos += 1
        after_cursor = pos

    if after_cursor <= len(after_lines):
        reconstructed.extend(after_lines[after_cursor:])
    return "".join(reconstructed)


def _extract_public_signatures(
    file_path: str,
    source: str | None,
) -> dict[tuple[str, str], str]:
    """Return mapping of `(symbol_name, symbol_kind) -> canonical_signature` for public symbols."""
    if not source:
        return {}
    spans = _extract_symbol_spans(file_path, source)
    result: dict[tuple[str, str], str] = {}
    for sp in spans:
        if sp.is_public:
            result[(sp.symbol_name, sp.symbol_kind)] = sp.signature
    return result


def _extract_signature_deltas_for_diff(
    parsed_files: Sequence[_ParsedFileDiff],
    *,
    file_reader: ContextFileReader | None,
    before_reader: ContextFileReader | None,
    max_file_bytes: int,
) -> list[SignatureDelta]:
    deltas: list[SignatureDelta] = []
    for section in parsed_files:
        if section.is_binary:
            continue
        ext = PurePosixPath(section.file_path).suffix.lower()
        if ext not in _CODE_EXTENSIONS:
            continue

        after_text: str | None = None
        if file_reader is not None and section.change_kind != "D":
            after_text = file_reader.read_text(section.file_path, max_bytes=max_file_bytes)

        before_text: str | None = None
        lookup_before_path = section.old_path or section.file_path
        if before_reader is not None and section.change_kind != "A":
            before_text = before_reader.read_text(lookup_before_path, max_bytes=max_file_bytes)
        elif section.change_kind != "A":
            if after_text is not None:
                before_text = _reconstruct_before_text(after_text, section)
            elif section.change_kind == "D":
                removed_lines = [
                    bl.text[1:]
                    for hunk in section.hunks
                    for bl in hunk.lines[1:]
                    if bl.text.startswith("-")
                ]
                before_text = "".join(removed_lines) if removed_lines else None

        before_sigs = _extract_public_signatures(lookup_before_path, before_text)
        after_sigs = _extract_public_signatures(section.file_path, after_text)

        # Match symbols by symbol_name even if symbol_kind changed (e.g. class -> pydantic_model).
        before_by_name: dict[str, tuple[str, str]] = {
            name: (kind, sig) for (name, kind), sig in before_sigs.items()
        }
        after_by_name: dict[str, tuple[str, str]] = {
            name: (kind, sig) for (name, kind), sig in after_sigs.items()
        }
        all_names = sorted(set(before_by_name) | set(after_by_name))
        for sym_name in all_names:
            b_entry = before_by_name.get(sym_name)
            a_entry = after_by_name.get(sym_name)
            if b_entry is None and a_entry is not None:
                deltas.append(
                    SignatureDelta(
                        file_path=section.file_path,
                        symbol_name=sym_name,
                        symbol_kind=a_entry[0],
                        before_signature=None,
                        after_signature=a_entry[1],
                        change_kind="added",
                    )
                )
            elif b_entry is not None and a_entry is None:
                deltas.append(
                    SignatureDelta(
                        file_path=section.file_path,
                        symbol_name=sym_name,
                        symbol_kind=b_entry[0],
                        before_signature=b_entry[1],
                        after_signature=None,
                        change_kind="removed",
                    )
                )
            elif (
                b_entry is not None
                and a_entry is not None
                and (b_entry[0] != a_entry[0] or b_entry[1] != a_entry[1])
            ):
                deltas.append(
                    SignatureDelta(
                        file_path=section.file_path,
                        symbol_name=sym_name,
                        symbol_kind=a_entry[0],
                        before_signature=b_entry[1],
                        after_signature=a_entry[1],
                        change_kind="modified",
                    )
                )

    deltas.sort(key=lambda d: (d.file_path, d.symbol_name, d.symbol_kind))
    return deltas


def _lookup_key_for_delta(delta: SignatureDelta) -> tuple[str, str]:
    """Return `(lookup_identifier, display_target_symbol)` for caller discovery."""
    if "." in delta.symbol_name:
        owner, member = delta.symbol_name.rsplit(".", 1)
        if member == "__init__":
            return owner.rsplit(".", 1)[-1], owner
        return member, delta.symbol_name
    return delta.symbol_name, delta.symbol_name


def _make_excerpt(lines: Sequence[str], line_no: int) -> str:
    idx = max(0, min(line_no - 1, len(lines) - 1))
    snippet = lines[idx].strip()
    # Include continuation line when an opening paren/bracket is unclosed on the call line.
    if idx + 1 < len(lines) and snippet.count("(") > snippet.count(")"):
        snippet = f"{snippet} {lines[idx + 1].strip()}"
    truncated, _ = _truncate_utf8(snippet, DEFAULT_MAX_EXCERPT_BYTES, suffix="...")
    return truncated


def _scan_python_callers_and_dynamic_edges(
    caller_path: str,
    source: str,
    target_map: Mapping[str, list[tuple[str, str]]],
    *,
    defining_files_by_id: Mapping[str, set[str]],
) -> tuple[list[CallerReference], list[str]]:
    """Scan a Python file via stdlib `ast` for direct callers/imports and dynamic edges."""
    refs: list[CallerReference] = []
    unresolved: list[str] = []
    lines = source.splitlines()
    if not lines:
        return refs, unresolved

    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return _scan_regex_callers_and_dynamic_edges(
            caller_path, source, target_map, defining_files_by_id=defining_files_by_id
        )

    seen_ref_keys: set[tuple[str, int, str]] = set()
    target_ids = set(target_map)

    def _add_ref(line_no: int, enclosing: str | None, ident: str) -> None:
        if caller_path in defining_files_by_id.get(ident, ()):
            return
        for def_file, display_target in target_map[ident]:
            if def_file == caller_path:
                continue
            key = (caller_path, line_no, display_target)
            if key in seen_ref_keys:
                continue
            seen_ref_keys.add(key)
            refs.append(
                CallerReference(
                    caller_path=caller_path,
                    line=line_no,
                    enclosing_symbol=enclosing,
                    target_symbol=display_target,
                    excerpt=_make_excerpt(lines, line_no),
                )
            )

    def _walk(node: ast.AST, scope_stack: tuple[str, ...]) -> None:
        enclosing = ".".join(scope_stack) if scope_stack else None

        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in target_ids:
                    _add_ref(node.lineno, enclosing, alias.name)
        elif isinstance(node, ast.ClassDef):
            for base in node.bases:
                base_id = (
                    base.id
                    if isinstance(base, ast.Name)
                    else (base.attr if isinstance(base, ast.Attribute) else None)
                )
                if base_id and base_id in target_ids:
                    _add_ref(node.lineno, enclosing, base_id)
            next_scope = (*scope_stack, node.name)
            for child in node.body:
                _walk(child, next_scope)
            return
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            next_scope = (*scope_stack, node.name)
            for child in node.body:
                _walk(child, next_scope)
            return
        elif isinstance(node, ast.Call):
            func = node.func
            call_ident: str | None = None
            if isinstance(func, ast.Name):
                call_ident = func.id
                if func.id in {"getattr", "setattr", "delattr"}:
                    unresolved.append(
                        f"dynamic_{func.id}: {caller_path}:{node.lineno} "
                        f"({_collapse_ws(ast.unparse(node))[:80]})"
                    )
                elif func.id == "__import__":
                    unresolved.append(
                        f"dynamic_import: {caller_path}:{node.lineno} "
                        f"({_collapse_ws(ast.unparse(node))[:80]})"
                    )
            elif isinstance(func, ast.Attribute):
                call_ident = func.attr
                if func.attr == "import_module":
                    unresolved.append(
                        f"dynamic_import: {caller_path}:{node.lineno} "
                        f"({_collapse_ws(ast.unparse(node))[:80]})"
                    )
            elif isinstance(func, ast.Subscript):
                # Dynamic callback registry / dispatch table call: handlers[key](...)
                unresolved.append(
                    f"callback_registry: {caller_path}:{node.lineno} "
                    f"({_collapse_ws(ast.unparse(func))[:80]}(...))"
                )

            if call_ident and call_ident in target_ids:
                _add_ref(node.lineno, enclosing, call_ident)
                has_kwargs = any(kw.arg is None for kw in node.keywords)
                has_starargs = any(isinstance(arg, ast.Starred) for arg in node.args)
                if has_kwargs or has_starargs:
                    unresolved.append(
                        f"kwargs_forwarding: {caller_path}:{node.lineno} "
                        f"({_collapse_ws(ast.unparse(node))[:80]})"
                    )
            else:
                # Check if a changed symbol is passed as a dynamic callback reference.
                for arg in node.args:
                    if (
                        isinstance(arg, ast.Name)
                        and arg.id in target_ids
                        and caller_path not in defining_files_by_id.get(arg.id, ())
                    ):
                        unresolved.append(
                            f"callback_reference: {caller_path}:{node.lineno} "
                            f"({arg.id} passed to {_collapse_ws(ast.unparse(func))[:60]})"
                        )
                for kw in node.keywords:
                    if (
                        isinstance(kw.value, ast.Name)
                        and kw.value.id in target_ids
                        and caller_path not in defining_files_by_id.get(kw.value.id, ())
                    ):
                        unresolved.append(
                            f"callback_reference: {caller_path}:{node.lineno} "
                            f"({kw.value.id} passed to {_collapse_ws(ast.unparse(func))[:60]})"
                        )
        elif isinstance(node, ast.Dict):
            for val in node.values:
                if (
                    isinstance(val, ast.Name)
                    and val.id in target_ids
                    and caller_path not in defining_files_by_id.get(val.id, ())
                ):
                    unresolved.append(
                        f"callback_registry: {caller_path}:{val.lineno} "
                        f"({val.id} stored in dispatch dict)"
                    )

        for sub_node in ast.iter_child_nodes(node):
            _walk(sub_node, scope_stack)

    _walk(tree, ())
    return refs, unresolved


def _scan_regex_callers_and_dynamic_edges(
    caller_path: str,
    source: str,
    target_map: Mapping[str, list[tuple[str, str]]],
    *,
    defining_files_by_id: Mapping[str, set[str]],
) -> tuple[list[CallerReference], list[str]]:
    """Fallback deterministic caller & dynamic-dispatch scanner for non-Python / broken files."""
    refs: list[CallerReference] = []
    unresolved: list[str] = []
    lines = source.splitlines()
    if not lines or not target_map:
        return refs, unresolved

    spans = _extract_brace_lang_symbol_spans(caller_path, source)
    idents_pattern = "|".join(
        re.escape(ident) for ident in sorted(target_map, key=len, reverse=True)
    )
    call_or_import_re = re.compile(rf"\b({idents_pattern})\s*\(")
    import_re = re.compile(rf"^\s*(?:import|from|use|#include)\b.*\b({idents_pattern})\b")
    dynamic_re = re.compile(r"\b(?:getattr|Reflect\.apply|eval)\s*\(|\[[^\]]+\]\s*\(")
    seen_keys: set[tuple[str, int, str]] = set()

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("//", "#", "/*", "*")):
            continue

        if dynamic_re.search(line):
            unresolved.append(f"dynamic_dispatch: {caller_path}:{idx} ({stripped[:80]})")

        matched_idents: set[str] = set()
        for m in call_or_import_re.finditer(line):
            matched_idents.add(m.group(1))
        m_imp = import_re.match(line)
        if m_imp:
            matched_idents.add(m_imp.group(1))

        if not matched_idents:
            continue

        enclosing: str | None = None
        covering = [sp for sp in spans if sp.start_line <= idx <= sp.end_line]
        if covering:
            covering.sort(key=lambda sp: sp.end_line - sp.start_line)
            enclosing = covering[0].symbol_name

        for ident in sorted(matched_idents):
            if caller_path in defining_files_by_id.get(ident, ()):
                continue
            for def_file, display_target in target_map[ident]:
                if def_file == caller_path:
                    continue
                key = (caller_path, idx, display_target)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                refs.append(
                    CallerReference(
                        caller_path=caller_path,
                        line=idx,
                        enclosing_symbol=enclosing,
                        target_symbol=display_target,
                        excerpt=_make_excerpt(lines, idx),
                    )
                )

    return refs, unresolved


def _render_interface_pack_markdown(
    *,
    signature_deltas: Sequence[SignatureDelta],
    caller_references: Sequence[CallerReference],
    unresolved_edges: Sequence[str],
    include_inline_excerpts: bool,
    max_context_bytes: int,
) -> tuple[str, bool]:
    """Render `CrossModuleInterfacePack.rendered_markdown` strictly within `max_context_bytes`."""
    if not signature_deltas and not caller_references and not unresolved_edges:
        return "", False

    lines: list[str] = []
    if signature_deltas:
        lines.append("## Signature Deltas" if include_inline_excerpts else "## Signature Index")
        for delta in signature_deltas:
            if include_inline_excerpts:
                lines.append(
                    f"- `{delta.file_path}` `{delta.symbol_name}` "
                    f"({delta.symbol_kind}, {delta.change_kind})"
                )
                if delta.before_signature is not None:
                    lines.append(f"  - before: `{delta.before_signature}`")
                if delta.after_signature is not None:
                    lines.append(f"  - after: `{delta.after_signature}`")
            else:
                lines.append(
                    f"- `{delta.file_path}` :: `{delta.symbol_name}` "
                    f"[{delta.symbol_kind}:{delta.change_kind}]"
                )
        lines.append("")

    if caller_references:
        lines.append(
            "## Direct Callers & Imports" if include_inline_excerpts else "## Caller Index"
        )
        for ref in caller_references:
            scope_part = f" ({ref.enclosing_symbol})" if ref.enclosing_symbol else ""
            if include_inline_excerpts:
                lines.append(
                    f"- `{ref.caller_path}:{ref.line}`{scope_part} -> `{ref.target_symbol}`"
                )
                lines.append(f"  ```text\n  {ref.excerpt}\n  ```")
            else:
                lines.append(
                    f"- `{ref.caller_path}:{ref.line}`{scope_part} -> `{ref.target_symbol}`"
                )
        lines.append("")

    if unresolved_edges:
        lines.append("## Unresolved Edges")
        for edge in unresolved_edges:
            lines.append(f"- {edge}")
        lines.append("")

    rendered = "\n".join(lines).rstrip() + "\n"
    return _truncate_utf8(rendered, max_context_bytes, suffix="\n...(truncated)\n")


def _build_cross_module_interface_pack_internal(
    diff_text: str,
    *,
    file_reader: ContextFileReader | None = None,
    before_reader: ContextFileReader | None = None,
    include_inline_excerpts: bool = True,
    max_context_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
    max_scan_files: int = DEFAULT_MAX_SCAN_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_READ_BYTES,
    max_caller_refs: int = DEFAULT_MAX_CALLER_REFS,
    max_callers_per_symbol: int = DEFAULT_MAX_CALLERS_PER_SYMBOL,
) -> tuple[CrossModuleInterfacePack, bool]:
    if max_context_bytes < 0:
        raise ValueError("max_context_bytes must be >= 0")

    parsed_files = _parse_unified_diff(diff_text)
    signature_deltas = _extract_signature_deltas_for_diff(
        parsed_files,
        file_reader=file_reader,
        before_reader=before_reader,
        max_file_bytes=max_file_bytes,
    )

    caller_references: list[CallerReference] = []
    unresolved_edges: list[str] = []

    if file_reader is not None and signature_deltas:
        # Prioritize modified/removed deltas first for caller lookups.
        ordered_deltas = sorted(
            signature_deltas,
            key=lambda d: (
                0 if d.change_kind in {"modified", "removed"} else 1,
                d.file_path,
                d.symbol_name,
            ),
        )
        target_map: dict[str, list[tuple[str, str]]] = {}
        defining_files_by_id: dict[str, set[str]] = {}
        for delta in ordered_deltas:
            ident, display = _lookup_key_for_delta(delta)
            if len(ident) < 2:
                continue
            target_map.setdefault(ident, []).append((delta.file_path, display))
            defining_files_by_id.setdefault(ident, set()).add(delta.file_path)

        changed_dirs = {str(PurePosixPath(section.file_path).parent) for section in parsed_files}
        all_tracked = [
            norm
            for raw in file_reader.list_paths()
            if (norm := _normalize_rel_path(raw)) is not None
            and not _is_unsafe_rel_path(norm)
            and PurePosixPath(norm).suffix.lower() not in _BINARY_EXTENSIONS
            and PurePosixPath(norm).suffix.lower() in _CODE_EXTENSIONS
        ]
        # Deterministic ordering favoring nearby directories first.
        all_tracked.sort(
            key=lambda p: (0 if str(PurePosixPath(p).parent) in changed_dirs else 1, p)
        )

        effective_scan_cap = max(0, max_scan_files)
        if len(all_tracked) > effective_scan_cap:
            unresolved_edges.append(
                f"scan_cap_reached: scanned {effective_scan_cap}/{len(all_tracked)} code files"
            )
        scan_paths = all_tracked[:effective_scan_cap]

        per_symbol_counts: dict[str, int] = {}
        caller_cap_hit = False
        for rel_path in scan_paths:
            text = file_reader.read_text(rel_path, max_bytes=max_file_bytes)
            if text is None:
                continue
            ext = PurePosixPath(rel_path).suffix.lower()
            if ext in {".py", ".pyi"}:
                file_refs, file_unresolved = _scan_python_callers_and_dynamic_edges(
                    rel_path,
                    text,
                    target_map,
                    defining_files_by_id=defining_files_by_id,
                )
            else:
                file_refs, file_unresolved = _scan_regex_callers_and_dynamic_edges(
                    rel_path,
                    text,
                    target_map,
                    defining_files_by_id=defining_files_by_id,
                )
            unresolved_edges.extend(file_unresolved)
            for ref in file_refs:
                sym_count = per_symbol_counts.get(ref.target_symbol, 0)
                if sym_count >= max_callers_per_symbol:
                    caller_cap_hit = True
                    continue
                if len(caller_references) >= max_caller_refs:
                    caller_cap_hit = True
                    break
                caller_references.append(ref)
                per_symbol_counts[ref.target_symbol] = sym_count + 1

        if caller_cap_hit:
            unresolved_edges.append(
                f"caller_cap_reached: capped caller references at {len(caller_references)}"
            )

    caller_references.sort(key=lambda r: (r.caller_path, r.line, r.target_symbol))
    deduped_unresolved = sorted(set(unresolved_edges))

    rendered_md, md_truncated = _render_interface_pack_markdown(
        signature_deltas=signature_deltas,
        caller_references=caller_references,
        unresolved_edges=deduped_unresolved,
        include_inline_excerpts=include_inline_excerpts,
        max_context_bytes=max_context_bytes,
    )
    pack = CrossModuleInterfacePack(
        signature_deltas=signature_deltas,
        caller_references=caller_references,
        unresolved_edges=deduped_unresolved,
        rendered_markdown=rendered_md,
        byte_size=len(rendered_md.encode("utf-8")),
    )
    return pack, md_truncated


def build_cross_module_interface_pack(
    diff_text: str,
    *,
    file_reader: ContextFileReader | None = None,
    before_reader: ContextFileReader | None = None,
    include_inline_excerpts: bool = True,
    max_context_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
    max_scan_files: int = DEFAULT_MAX_SCAN_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_READ_BYTES,
    max_caller_refs: int = DEFAULT_MAX_CALLER_REFS,
    max_callers_per_symbol: int = DEFAULT_MAX_CALLERS_PER_SYMBOL,
) -> CrossModuleInterfacePack:
    """Extract signature deltas, direct cross-module callers, and explicit unresolved edges."""
    pack, _ = _build_cross_module_interface_pack_internal(
        diff_text,
        file_reader=file_reader,
        before_reader=before_reader,
        include_inline_excerpts=include_inline_excerpts,
        max_context_bytes=max_context_bytes,
        max_scan_files=max_scan_files,
        max_file_bytes=max_file_bytes,
        max_caller_refs=max_caller_refs,
        max_callers_per_symbol=max_callers_per_symbol,
    )
    return pack


# ---------------------------------------------------------------------------
# Deterministic zero-LLM risk lens profiler
# ---------------------------------------------------------------------------

_SECURITY_PATH_RE = re.compile(
    r"(?:^|/)(?:\.github|\.forgecruise)(?:/|$)|"
    r"(?:^|/|_)(?:auth|oauth|jwt|token|secret|credential|redact|sanitiz|sandbox|security|"
    r"permission|rbac|acl|crypto|tls|ssl|cert|webhook|ingestor|workspace|path_guard|safe_files)",
    re.IGNORECASE,
)

_CONCURRENCY_PATH_RE = re.compile(
    r"(?:^|/|_)(?:scheduler|merge_queue|reconcil|convergence|handoff|daemon|lock|lease|"
    r"queue|worker|state_machine|concurrency|solo_store|store|hub)(?:\.|/|_|$)",
    re.IGNORECASE,
)

_CONTRACT_PATH_RE = re.compile(
    r"(?:^|/)(?:models|ports|schemas|contracts|projections)\.py$|"
    r"(?:^|/)schema\.d\.ts$|"
    r"(?:^|/)openapi\.(?:json|ya?ml)$|"
    r"(?:^|/)(?:migrations|alembic)/|"
    r"\.(?:proto|graphql|avsc)$|"
    r"(?:^|/)api/[^/]+\.py$",
    re.IGNORECASE,
)

_SECURITY_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "subprocess/shell/git execution",
        re.compile(
            r"\b(?:subprocess\.|os\.system|os\.popen|shlex\.|create_subprocess|Popen\(|"
            r"shell\s*=\s*True|core\.hooksPath|run_git|_run_git)\b|"
            r"""\[\s*['"](?:git|/usr/bin/git)['"]"""
        ),
    ),
    (
        "auth/token/secret handling",
        re.compile(
            r"\b(?:Authorization|Bearer\s|api_key|api_token|access_token|secret_key|"
            r"private_key|hmac\.|compare_digest|redact|mask_secret|verify_signature|GITHUB_TOKEN)\b"
        ),
    ),
    (
        "path guard / symlink handling",
        re.compile(
            r"\b(?:symlink|is_symlink|realpath|O_NOFOLLOW|allowed_paths|protected_paths|"
            r"path_boundary|validate_relative_repo_path)\b"
        ),
    ),
    (
        "HTTP header / redirect / XSS boundary",
        re.compile(
            r"\b(?:allow_redirects|follow_redirects|X-Forwarded|Set-Cookie|"
            r"Access-Control-Allow|dangerouslySetInnerHTML|innerHTML)\b"
        ),
    ),
    (
        "YAML/SQL/serialization parsing",
        re.compile(
            r"\b(?:yaml\.(?:safe_|unsafe_)?load|pickle\.|marshal\.|eval\(|exec\()\b|"
            r"""\.execute\(\s*(?:f['"]|['"][^'"]*%(?:s|\())"""
        ),
    ),
)

_CONCURRENCY_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "lock/semaphore primitive",
        re.compile(
            r"\b(?:flock|ProcessFileLock|RLock|Semaphore|threading\.Lock|asyncio\.Lock|"
            r"asyncio\.Queue|ThreadPoolExecutor|ProcessPoolExecutor)\b|\bLock\("
        ),
    ),
    (
        "SQLite transaction/CAS/lease",
        re.compile(
            r"\b(?:BEGIN\s+IMMEDIATE|BEGIN\s+EXCLUSIVE|PRAGMA\s+busy_timeout|"
            r"PRAGMA\s+journal_mode|compare_and_swap|lease|heartbeat|fence_token|"
            r"reconcil(?:e|er|iation))\b"
        ),
    ),
    (
        "queue/scheduler/SSE/retry state machine",
        re.compile(
            r"\b(?:merge_queue|text/event-stream|EventSource|sse_queue|circuit_breaker|"
            r"stop_event|backoff|retry_loop|recovery_loop|transition_state|scheduler)\b"
        ),
    ),
)

_CONTRACT_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Pydantic/schema model contract",
        re.compile(
            r"\b(?:BaseModel|ConfigDict|extra\s*=\s*['\"]forbid['\"]|field_validator|"
            r"model_validator|TypeAdapter|model_json_schema)\b"
        ),
    ),
    (
        "Protocol/adapter interface",
        re.compile(r"\b(?:Protocol|runtime_checkable|abstractmethod)\b"),
    ),
    (
        "SQLite schema/migration DDL",
        re.compile(
            r"\b(?:PRAGMA\s+user_version|SCHEMA_VERSION|CREATE\s+TABLE|ALTER\s+TABLE|DROP\s+TABLE)\b"
        ),
    ),
    (
        "OpenAPI/CLI JSON contract",
        re.compile(
            r"\b(?:response_model\s*=|openapi_schema|export_openapi|FastAPI\(|APIRouter\(|"
            r"json_output|output_json)\b|--json\b"
        ),
    ),
)


_SENSITIVE_FILE_MODES: frozenset[str] = frozenset({"100755", "120000"})


def _is_trivial_doc_or_ui_style_path(path: str) -> bool:
    norm = (_normalize_rel_path(path) or "").lower()
    if not norm:
        return True
    if norm.startswith((".github/", ".forgecruise/")):
        return False
    p = PurePosixPath(norm)
    ext = p.suffix.lower()
    stem = p.stem.lower()
    if ext in _DOC_EXTENSIONS or ext in _UI_STYLE_EXTENSIONS:
        return True
    return p.name.lower() in _DOC_BASENAMES or stem in _DOC_BASENAMES


def classify_review_risk_lenses(
    manifest: Sequence[ContextManifestItem],
    *,
    diff_text: str = "",
    chunks: Sequence[SemanticChunk] = (),
    signature_deltas: Sequence[SignatureDelta] = (),
    symbols: Sequence[str] = (),
    include_core_lens: bool = False,
) -> tuple[list[ReviewLens], dict[str, list[str]]]:
    """Deterministically classify manifest paths, diff hunks, and symbols into risk lenses.

    Returns `(risk_lenses, risk_reasons)` with zero LLM calls. Trivial documentation and
    pure UI styling changes return strictly `([], {})` (unless `include_core_lens=True`).
    """
    reasons: dict[ReviewLens, list[str]] = {
        ReviewLens.SECURITY_BOUNDARY: [],
        ReviewLens.CONCURRENCY_STATE_MACHINE: [],
        ReviewLens.CONTRACT_SCHEMA_COMPAT: [],
    }

    parsed_sections = _parse_unified_diff(diff_text) if diff_text.strip() else []
    section_by_path: dict[str, _ParsedFileDiff] = {}
    for section in parsed_sections:
        section_by_path.setdefault(section.file_path, section)

    resolved_manifest = list(manifest)
    if not resolved_manifest and parsed_sections:
        resolved_manifest = [
            ContextManifestItem(
                path=section.file_path,
                change_kind=section.change_kind,
                old_mode=section.old_mode,
                new_mode=section.new_mode,
                byte_size=section.byte_end - section.byte_start,
                is_binary=section.is_binary,
                old_path=section.old_path,
            )
            for section in parsed_sections
        ]
    if not resolved_manifest and chunks:
        seen_paths: set[str] = set()
        for ch in chunks:
            if ch.file_path not in seen_paths:
                seen_paths.add(ch.file_path)
                resolved_manifest.append(ContextManifestItem(path=ch.file_path))

    def _record(lens: ReviewLens, reason: str) -> None:
        bucket = reasons[lens]
        if reason not in bucket:
            bucket.append(reason)

    def _record_path_matches(candidate_path: str, *, prefix: str = "path") -> None:
        if _SECURITY_PATH_RE.search(candidate_path):
            _record(ReviewLens.SECURITY_BOUNDARY, f"{prefix}: {candidate_path}")
        if _CONCURRENCY_PATH_RE.search(candidate_path):
            _record(ReviewLens.CONCURRENCY_STATE_MACHINE, f"{prefix}: {candidate_path}")
        if _CONTRACT_PATH_RE.search(candidate_path):
            _record(ReviewLens.CONTRACT_SCHEMA_COMPAT, f"{prefix}: {candidate_path}")

    # 1. Inspect manifest paths, old_path renames, and symlink/executable mode changes.
    non_trivial_paths: set[str] = set()
    for item in resolved_manifest:
        matched_section = section_by_path.get(item.path)
        effective_old_path = item.old_path or (
            matched_section.old_path if matched_section is not None else None
        )
        if item.old_mode is not None or item.new_mode is not None:
            effective_old_mode = item.old_mode.strip() if item.old_mode else None
            effective_new_mode = item.new_mode.strip() if item.new_mode else None
        elif matched_section is not None:
            effective_old_mode = matched_section.old_mode
            effective_new_mode = matched_section.new_mode
        else:
            effective_old_mode = None
            effective_new_mode = None

        path_is_trivial = _is_trivial_doc_or_ui_style_path(item.path)
        old_path_is_trivial = (
            True if not effective_old_path else _is_trivial_doc_or_ui_style_path(effective_old_path)
        )

        mode_is_risky = False
        if effective_old_mode != effective_new_mode and (
            effective_old_mode in _SENSITIVE_FILE_MODES
            or effective_new_mode in _SENSITIVE_FILE_MODES
        ):
            mode_is_risky = True
            old_m = effective_old_mode or "none"
            new_m = effective_new_mode or "none"
            _record(
                ReviewLens.SECURITY_BOUNDARY,
                f"mode_change: {item.path} ({old_m} -> {new_m})",
            )
        elif effective_old_mode == "120000" or effective_new_mode == "120000":
            mode_is_risky = True
            _record(
                ReviewLens.SECURITY_BOUNDARY,
                f"symlink_mode: {item.path} (120000)",
            )
        elif path_is_trivial and (effective_old_mode == "100755" or effective_new_mode == "100755"):
            mode_is_risky = True
            _record(
                ReviewLens.SECURITY_BOUNDARY,
                f"executable_mode: {item.path} (100755)",
            )

        if path_is_trivial and old_path_is_trivial and not mode_is_risky:
            continue

        non_trivial_paths.add(item.path)
        if not path_is_trivial:
            _record_path_matches(item.path, prefix="path")
        if effective_old_path and not old_path_is_trivial:
            non_trivial_paths.add(effective_old_path)
            _record_path_matches(effective_old_path, prefix="old_path")

    # Short-circuit if manifest is present and every touched file is trivial doc/UI styling.
    if resolved_manifest and not non_trivial_paths:
        if include_core_lens:
            return [ReviewLens.CORE_CORRECTNESS], {
                ReviewLens.CORE_CORRECTNESS.value: ["baseline correctness lens requested"]
            }
        return [], {}

    def _should_skip_trivial(
        file_path: str,
        *,
        old_path: str | None = None,
        old_mode: str | None = None,
        new_mode: str | None = None,
    ) -> bool:
        if file_path in non_trivial_paths or (old_path and old_path in non_trivial_paths):
            return False
        if not _is_trivial_doc_or_ui_style_path(file_path):
            return False
        if old_path and not _is_trivial_doc_or_ui_style_path(old_path):
            return False
        return not (old_mode in _SENSITIVE_FILE_MODES or new_mode in _SENSITIVE_FILE_MODES)

    # 2. Build text corpora per non-trivial file for token matching.
    file_texts: dict[str, list[str]] = {}
    if parsed_sections:
        for section in parsed_sections:
            if _should_skip_trivial(
                section.file_path,
                old_path=section.old_path,
                old_mode=section.old_mode,
                new_mode=section.new_mode,
            ):
                continue
            hunk_body = "".join(bl.text for hunk in section.hunks for bl in hunk.lines)
            if hunk_body:
                file_texts.setdefault(section.file_path, []).append(hunk_body)
    elif chunks:
        for ch in chunks:
            if _should_skip_trivial(ch.file_path):
                continue
            file_texts.setdefault(ch.file_path, []).append(ch.diff_text)

    if symbols:
        file_texts.setdefault("(symbols)", []).append("\n".join(symbols))

    for ch in chunks:
        if _should_skip_trivial(ch.file_path):
            continue
        sym_parts = [p for p in (ch.symbol_name, ch.enclosing_signature) if p]
        if sym_parts:
            file_texts.setdefault(ch.file_path, []).append(" ".join(sym_parts))

    for file_path, parts in sorted(file_texts.items()):
        corpus = "\n".join(parts)
        for label, pattern in _SECURITY_TOKEN_PATTERNS:
            if pattern.search(corpus):
                _record(ReviewLens.SECURITY_BOUNDARY, f"{label}: {file_path}")
        for label, pattern in _CONCURRENCY_TOKEN_PATTERNS:
            if pattern.search(corpus):
                _record(ReviewLens.CONCURRENCY_STATE_MACHINE, f"{label}: {file_path}")
        for label, pattern in _CONTRACT_TOKEN_PATTERNS:
            if pattern.search(corpus):
                _record(ReviewLens.CONTRACT_SCHEMA_COMPAT, f"{label}: {file_path}")

    # 3. Inspect signature deltas for explicit schema/interface contract breaks.
    for delta in signature_deltas:
        if _should_skip_trivial(delta.file_path):
            continue
        if delta.symbol_kind in {"pydantic_model", "protocol", "interface"}:
            _record(
                ReviewLens.CONTRACT_SCHEMA_COMPAT,
                f"signature_delta: {delta.change_kind} {delta.symbol_kind} "
                f"{delta.symbol_name} in {delta.file_path}",
            )
        elif delta.change_kind in {"modified", "removed"} and _CONTRACT_PATH_RE.search(
            delta.file_path
        ):
            _record(
                ReviewLens.CONTRACT_SCHEMA_COMPAT,
                f"signature_delta: {delta.change_kind} {delta.symbol_name} in {delta.file_path}",
            )

    matched_lenses: list[ReviewLens] = []
    matched_reasons: dict[str, list[str]] = {}
    if include_core_lens:
        matched_lenses.append(ReviewLens.CORE_CORRECTNESS)
        matched_reasons[ReviewLens.CORE_CORRECTNESS.value] = ["baseline correctness lens requested"]

    for lens in (
        ReviewLens.SECURITY_BOUNDARY,
        ReviewLens.CONCURRENCY_STATE_MACHINE,
        ReviewLens.CONTRACT_SCHEMA_COMPAT,
    ):
        if reasons[lens]:
            matched_lenses.append(lens)
            matched_reasons[lens.value] = reasons[lens]

    return matched_lenses, matched_reasons


# ---------------------------------------------------------------------------
# End-to-end context pack builder
# ---------------------------------------------------------------------------


def build_review_context_pack(
    diff_text: str,
    *,
    manifest: Sequence[ContextManifestItem] | None = None,
    file_reader: ContextFileReader | None = None,
    before_reader: ContextFileReader | None = None,
    max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
    max_context_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
    include_inline_excerpts: bool = True,
    max_scan_files: int = DEFAULT_MAX_SCAN_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_READ_BYTES,
    max_caller_refs: int = DEFAULT_MAX_CALLER_REFS,
    max_callers_per_symbol: int = DEFAULT_MAX_CALLERS_PER_SYMBOL,
    tree_sitter_extractor: SymbolSpanExtractor | None = None,
    include_core_lens: bool = False,
) -> ReviewContextPack:
    """Assemble semantic chunks, cross-module interface context, and deterministic risk lenses."""
    resolved_manifest = (
        list(manifest) if manifest is not None else extract_manifest_from_diff(diff_text)
    )
    chunks = chunk_diff_semantically(
        diff_text,
        file_reader=file_reader,
        max_chunk_bytes=max_chunk_bytes,
        tree_sitter_extractor=tree_sitter_extractor,
    )
    interface_pack, md_truncated = _build_cross_module_interface_pack_internal(
        diff_text,
        file_reader=file_reader,
        before_reader=before_reader,
        include_inline_excerpts=include_inline_excerpts,
        max_context_bytes=max_context_bytes,
        max_scan_files=max_scan_files,
        max_file_bytes=max_file_bytes,
        max_caller_refs=max_caller_refs,
        max_callers_per_symbol=max_callers_per_symbol,
    )
    risk_lenses, risk_reasons = classify_review_risk_lenses(
        resolved_manifest,
        diff_text=diff_text,
        chunks=chunks,
        signature_deltas=interface_pack.signature_deltas,
        include_core_lens=include_core_lens,
    )
    total_bytes = sum(c.byte_length for c in chunks) + interface_pack.byte_size
    truncated = md_truncated or any(
        edge.startswith(("scan_cap_reached:", "caller_cap_reached:"))
        for edge in interface_pack.unresolved_edges
    )
    return ReviewContextPack(
        chunks=chunks,
        interface_pack=interface_pack,
        risk_lenses=risk_lenses,
        risk_reasons=risk_reasons,
        inline_context_included=include_inline_excerpts,
        total_bytes=total_bytes,
        truncated=truncated,
    )
