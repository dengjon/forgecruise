"""Unit tests for standalone AST/multi-language semantic slicer, caller pack, and risk profiler."""

from __future__ import annotations

import ast
import difflib
from pathlib import Path

import pytest
from forgecruise import review_context
from forgecruise.review_context import (
    CallerReference,
    ContextFileReader,
    ContextManifestItem,
    CrossModuleInterfacePack,
    InMemoryContextFileReader,
    ReviewContextPack,
    ReviewLens,
    SemanticChunk,
    SignatureDelta,
    SymbolSpan,
    build_cross_module_interface_pack,
    build_review_context_pack,
    chunk_diff_semantically,
    classify_review_risk_lenses,
    extract_manifest_from_diff,
)
from pydantic import ValidationError


def _make_git_diff(path: str, before: str, after: str, *, context_lines: int = 3) -> str:
    """Build a realistic `diff --git` unified diff between `before` and `after`."""
    before_lines = before.splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    unified = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=context_lines,
        )
    )
    if not unified:
        return ""
    header = f"diff --git a/{path} b/{path}\n"
    return header + "".join(unified)


def _assert_exact_byte_partition(diff_text: str, chunks: list[SemanticChunk]) -> None:
    raw = diff_text.encode("utf-8")
    assert chunks, "Expected non-empty chunks for non-empty diff"
    assert chunks[0].source_byte_start == 0
    assert chunks[-1].source_byte_end == len(raw)
    reconstructed = bytearray()
    for idx, ch in enumerate(chunks):
        if idx > 0:
            assert ch.source_byte_start == chunks[idx - 1].source_byte_end
        slice_bytes = raw[ch.source_byte_start : ch.source_byte_end]
        assert slice_bytes.decode("utf-8") == ch.diff_text
        assert ch.byte_length == len(slice_bytes)
        reconstructed.extend(slice_bytes)
    assert bytes(reconstructed) == raw


# ---------------------------------------------------------------------------
# 1. Strict Pydantic models, protocol compliance, and zero-subprocess purity
# ---------------------------------------------------------------------------


def test_models_enforce_extra_forbid_and_invariants() -> None:
    with pytest.raises(ValidationError):
        ContextManifestItem(path="a.py", unexpected="nope")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        SemanticChunk(
            file_path="a.py",
            start_line=1,
            end_line=2,
            diff_text="abc",
            byte_length=99,  # mismatch
            source_byte_start=0,
            source_byte_end=3,
        )

    with pytest.raises(ValidationError):
        CallerReference(
            caller_path="b.py",
            line=0,
            target_symbol="foo",
            excerpt="foo()",
        )

    with pytest.raises(ValidationError):
        CrossModuleInterfacePack(rendered_markdown="hello", byte_size=999)

    with pytest.raises(ValidationError):
        SignatureDelta(
            file_path="a.py",
            symbol_name="foo",
            symbol_kind="function",
            change_kind="modified",
            extra_field=1,  # type: ignore[call-arg]
        )


def test_in_memory_reader_safety_and_zero_subprocess_purity() -> None:
    reader = InMemoryContextFileReader(
        {
            "./pkg/app.py": "def ok():\n    return 1\n",
            "pkg/binary.bin": b"\x89PNG\r\n\x1a\n\x00\x00",
            "pkg/bad_utf8.py": b"\xff\xfe\xfd",
            "pkg/big.py": "x" * 500,
            "../escape.py": "nope",
            "/abs/escape.py": "nope",
        }
    )
    assert isinstance(reader, ContextFileReader)
    assert list(reader.list_paths()) == [
        "pkg/app.py",
        "pkg/bad_utf8.py",
        "pkg/big.py",
        "pkg/binary.bin",
    ]
    assert reader.read_text("pkg/app.py") == "def ok():\n    return 1\n"
    assert reader.read_text("./pkg/app.py") == "def ok():\n    return 1\n"
    assert reader.read_text("pkg/binary.bin") is None
    assert reader.read_text("pkg/bad_utf8.py") is None
    assert reader.read_text("pkg/big.py", max_bytes=100) is None
    assert reader.read_text("../escape.py") is None
    assert reader.read_text("/abs/escape.py") is None

    # Verify forgecruise/review_context.py never imports subprocess or os.
    mod_path = Path(review_context.__file__)
    tree = ast.parse(mod_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".", 1)[0])
    assert "subprocess" not in imported
    assert "os" not in imported


# ---------------------------------------------------------------------------
# 2. Python AST semantic slicing
# ---------------------------------------------------------------------------


def test_python_ast_slicing_coalesces_same_function_and_separates_distinct_symbols() -> None:
    before = """\
def compute_total(items: list[int], tax_rate: float = 0.1) -> float:
    subtotal = 0
    for item in items:
        subtotal += item
    a = 1
    b = 2
    c = 3
    d = 4
    e = 5
    f = 6
    g = 7
    tax = subtotal * tax_rate
    return float(subtotal + tax)


class OrderProcessor:
    @staticmethod
    async def dispatch_order(order_id: str) -> bool:
        if not order_id:
            return False
        return True
"""
    after = """\
def compute_total(items: list[int], tax_rate: float = 0.1) -> float:
    subtotal = 0
    for item in items:
        subtotal += max(0, item)
    a = 1
    b = 2
    c = 3
    d = 4
    e = 5
    f = 6
    g = 7
    tax = round(subtotal * tax_rate, 2)
    return float(subtotal + tax)


class OrderProcessor:
    @staticmethod
    async def dispatch_order(order_id: str, *, strict: bool = False) -> bool:
        if not order_id:
            return False
        return bool(order_id.strip()) if strict else True
"""
    diff = _make_git_diff("billing/orders.py", before, after, context_lines=2)
    # Confirm diff actually has 2 separate hunks inside compute_total + 1 in dispatch_order.
    assert diff.count("@@ ") == 3

    reader = InMemoryContextFileReader({"billing/orders.py": after})
    chunks = chunk_diff_semantically(diff, file_reader=reader, max_chunk_bytes=8192)
    _assert_exact_byte_partition(diff, chunks)

    # Two hunks in compute_total coalesced into 1 chunk; dispatch_order is chunk 2.
    assert len(chunks) == 2

    c0, c1 = chunks
    assert c0.file_path == "billing/orders.py"
    assert c0.symbol_name == "compute_total"
    assert c0.symbol_kind == "function"
    assert c0.enclosing_signature == (
        "def compute_total(items: list[int], tax_rate: float=0.1) -> float"
    )
    assert c0.start_line == 1
    assert c0.end_line == 13
    assert c0.diff_text.count("@@ ") == 2

    assert c1.symbol_name == "OrderProcessor.dispatch_order"
    assert c1.symbol_kind == "async_method"
    assert c1.enclosing_signature == (
        "async def dispatch_order(order_id: str, *, strict: bool=False) -> bool"
    )
    # Start line includes @staticmethod decorator (line 17).
    assert c1.start_line == 17
    assert c1.end_line == 21


def test_python_syntax_error_and_top_level_code_fall_back_gracefully() -> None:
    broken_after = "def broken(x:\n    return x + 2\n"
    diff = (
        "diff --git a/broken.py b/broken.py\n"
        "--- a/broken.py\n"
        "+++ b/broken.py\n"
        "@@ -1,2 +1,2 @@ def broken(x:\n"
        " def broken(x:\n"
        "-    return x + 1\n"
        "+    return x + 2\n"
    )
    reader = InMemoryContextFileReader({"broken.py": broken_after})
    chunks = chunk_diff_semantically(diff, file_reader=reader)
    _assert_exact_byte_partition(diff, chunks)
    assert len(chunks) == 1
    assert chunks[0].file_path == "broken.py"
    assert chunks[0].start_line == 1
    assert chunks[0].end_line == 2

    # Top-level constants with no enclosing class/def.
    top_before = "TIMEOUT = 10\nRETRIES = 2\n"
    top_after = "TIMEOUT = 30\nRETRIES = 2\n"
    top_diff = _make_git_diff("settings.py", top_before, top_after)
    top_chunks = chunk_diff_semantically(
        top_diff, file_reader=InMemoryContextFileReader({"settings.py": top_after})
    )
    _assert_exact_byte_partition(top_diff, top_chunks)
    assert len(top_chunks) == 1
    assert top_chunks[0].symbol_name is None
    assert top_chunks[0].symbol_kind is None


# ---------------------------------------------------------------------------
# 3. Multi-language slicing (TS/JS/Go/Rust/C++), optional hook, UTF-8 safety
# ---------------------------------------------------------------------------


def test_multilang_brace_slicing_ts_go_rust_cpp_and_optional_hook() -> None:
    ts_before = """\
export function formatLabel(
  name: string,
  count: number,
): string {
  // comment with unmatched { brace
  const sample = "string with } brace";
  return `${name}: ${count}`;
}

export class Panel {
  render(title: string): string {
    return title.trim();
  }
}
"""
    ts_after = """\
export function formatLabel(
  name: string,
  count: number,
): string {
  // comment with unmatched { brace
  const sample = "string with } brace";
  return `${name} (${count})`;
}

export class Panel {
  render(title: string): string {
    return title.trim().toUpperCase();
  }
}
"""
    go_before = """\
package store

func ComputeHash(input string) string {
    return input
}
"""
    go_after = """\
package store

func ComputeHash(input string) string {
    return "sha:" + input
}
"""
    rs_before = """\
pub fn parse_token<'a>(input: &'a str) -> &'a str {
    let quote = '{';
    let _ = quote;
    input
}
"""
    rs_after = """\
pub fn parse_token<'a>(input: &'a str) -> &'a str {
    let quote = '{';
    let _ = quote;
    input.trim()
}
"""
    cpp_before = """\
class Engine {
public:
    int step(int delta) {
        return delta + 1;
    }
};
"""
    cpp_after = """\
class Engine {
public:
    int step(int delta) {
        return delta + 2;
    }
};
"""

    combined_diff = (
        _make_git_diff("web/ui.ts", ts_before, ts_after, context_lines=1)
        + _make_git_diff("pkg/hash.go", go_before, go_after, context_lines=1)
        + _make_git_diff("src/parser.rs", rs_before, rs_after, context_lines=1)
        + _make_git_diff("native/engine.cpp", cpp_before, cpp_after, context_lines=1)
    )
    reader = InMemoryContextFileReader(
        {
            "web/ui.ts": ts_after,
            "pkg/hash.go": go_after,
            "src/parser.rs": rs_after,
            "native/engine.cpp": cpp_after,
        }
    )
    chunks = chunk_diff_semantically(combined_diff, file_reader=reader)
    _assert_exact_byte_partition(combined_diff, chunks)

    by_file = {(c.file_path, c.symbol_name): c for c in chunks}
    assert ("web/ui.ts", "formatLabel") in by_file
    assert by_file[("web/ui.ts", "formatLabel")].start_line == 1
    assert by_file[("web/ui.ts", "formatLabel")].end_line == 8
    assert ("web/ui.ts", "Panel.render") in by_file
    assert ("pkg/hash.go", "ComputeHash") in by_file
    assert ("src/parser.rs", "parse_token") in by_file
    assert ("native/engine.cpp", "Engine.step") in by_file

    # Verify optional tree-sitter hook overrides brace parser cleanly.
    hook_calls: list[str] = []

    def custom_extractor(file_path: str, source: str) -> list[SymbolSpan] | None:
        hook_calls.append(file_path)
        if file_path == "pkg/hash.go":
            return [
                SymbolSpan(
                    symbol_name="CustomTSHash",
                    symbol_kind="function",
                    signature="func ComputeHash(input string) string",
                    start_line=3,
                    end_line=5,
                )
            ]
        return None

    go_diff = _make_git_diff("pkg/hash.go", go_before, go_after)
    hooked = chunk_diff_semantically(
        go_diff,
        file_reader=reader,
        tree_sitter_extractor=custom_extractor,
    )
    assert hook_calls == ["pkg/hash.go"]
    assert hooked[0].symbol_name == "CustomTSHash"


def test_multibyte_utf8_chunk_splitting_and_binary_header_only_diff() -> None:
    before = "def greet() -> str:\n    return 'hello'\n"
    after = "def greet() -> str:\n    return '你好世界🚀🔥こんにちは世界🚀🔥测试边界切分'\n"
    diff = _make_git_diff("i18n/greet.py", before, after)
    reader = InMemoryContextFileReader({"i18n/greet.py": after})

    # Force tight UTF-8 cap smaller than the multi-byte diff line itself.
    chunks = chunk_diff_semantically(diff, file_reader=reader, max_chunk_bytes=32)
    _assert_exact_byte_partition(diff, chunks)
    assert len(chunks) > 2
    for ch in chunks:
        assert ch.byte_length <= 32
        # Valid UTF-8 round-trip guaranteed.
        assert ch.diff_text.encode("utf-8").decode("utf-8") == ch.diff_text

    # Binary header-only diff produces exact byte coverage without crashing.
    bin_diff = (
        "diff --git a/assets/logo.png b/assets/logo.png\n"
        "index 1111111..2222222 100644\n"
        "Binary files a/assets/logo.png and b/assets/logo.png differ\n"
    )
    bin_chunks = chunk_diff_semantically(bin_diff)
    _assert_exact_byte_partition(bin_diff, bin_chunks)
    assert len(bin_chunks) == 1
    assert bin_chunks[0].file_path == "assets/logo.png"
    assert bin_chunks[0].start_line == 0
    assert bin_chunks[0].end_line == 0


# ---------------------------------------------------------------------------
# 4. Signature deltas, cross-module callers, unresolved edges, and rendering
# ---------------------------------------------------------------------------


def test_signature_deltas_cross_file_callers_and_unresolved_edges() -> None:
    api_before = """\
from typing import Protocol
from pydantic import BaseModel


class PaymentPayload(BaseModel):
    order_id: str
    amount_cents: int


class BillingPort(Protocol):
    def charge(self, payload: PaymentPayload) -> bool:
        ...


def settle_invoice(invoice_id: str, amount: int) -> bool:
    return amount > 0
"""
    api_after = """\
from typing import Protocol
from pydantic import BaseModel


class PaymentPayload(BaseModel):
    order_id: str
    amount_cents: int
    currency: str


class BillingPort(Protocol):
    def charge(self, payload: PaymentPayload, *, idempotency_key: str) -> bool:
        ...


def settle_invoice(invoice_id: str, amount: int, currency: str) -> bool:
    return amount > 0 and bool(currency)
"""
    caller_untouched = """\
from billing.api import PaymentPayload, settle_invoice


def run_checkout(inv_id: str) -> bool:
    payload = PaymentPayload(order_id=inv_id, amount_cents=500)
    return settle_invoice(payload.order_id, payload.amount_cents)
"""
    dynamic_dispatch_file = """\
from billing.api import settle_invoice


HANDLERS = {"settle": settle_invoice}


def forward_call(**kwargs):
    return settle_invoice(**kwargs)


def invoke_dynamic(service, method_name: str, payload):
    fn = getattr(service, method_name)
    return fn(payload)


def dispatch_from_table(kind: str, *args):
    return HANDLERS[kind](*args)
"""

    diff = _make_git_diff("billing/api.py", api_before, api_after)
    after_reader = InMemoryContextFileReader(
        {
            "billing/api.py": api_after,
            "billing/checkout.py": caller_untouched,
            "billing/dispatch.py": dynamic_dispatch_file,
            "assets/icon.png": b"\x89PNG\x00\x01",
        }
    )

    # Without explicit before_reader: reconstructs pre-change text from diff automatically.
    pack = build_cross_module_interface_pack(
        diff,
        file_reader=after_reader,
        include_inline_excerpts=True,
        max_context_bytes=8192,
    )

    delta_map = {d.symbol_name: d for d in pack.signature_deltas}
    assert set(delta_map) >= {"PaymentPayload", "BillingPort.charge", "settle_invoice"}
    assert delta_map["PaymentPayload"].symbol_kind == "pydantic_model"
    assert delta_map["PaymentPayload"].change_kind == "modified"
    assert "currency: str" in (delta_map["PaymentPayload"].after_signature or "")
    assert "currency: str" not in (delta_map["PaymentPayload"].before_signature or "")

    assert delta_map["BillingPort.charge"].symbol_kind == "method"
    assert "idempotency_key: str" in (delta_map["BillingPort.charge"].after_signature or "")

    assert delta_map["settle_invoice"].change_kind == "modified"
    assert "currency: str" in (delta_map["settle_invoice"].after_signature or "")

    # Untouched cross-file caller in billing/checkout.py must be discovered.
    checkout_refs = [r for r in pack.caller_references if r.caller_path == "billing/checkout.py"]
    assert any(
        r.target_symbol == "settle_invoice" and r.enclosing_symbol == "run_checkout"
        for r in checkout_refs
    )
    assert any(
        r.target_symbol == "PaymentPayload" and r.enclosing_symbol == "run_checkout"
        for r in checkout_refs
    )

    # Dynamic/unresolvable edges must be explicitly tagged.
    joined_edges = "\n".join(pack.unresolved_edges)
    assert "dynamic_getattr:" in joined_edges
    assert "kwargs_forwarding:" in joined_edges
    assert "callback_registry:" in joined_edges

    # Inline markdown includes before/after signatures and fenced caller excerpt.
    assert "```text" in pack.rendered_markdown
    assert "settle_invoice(payload.order_id, payload.amount_cents)" in pack.rendered_markdown
    assert pack.byte_size == len(pack.rendered_markdown.encode("utf-8"))


def test_tool_less_vs_tool_capable_rendering_and_tight_byte_caps() -> None:
    before = "def calculate_fee(amount: int) -> int:\n    return amount\n"
    after = "def calculate_fee(amount: int, tier: str) -> int:\n    return amount\n"
    caller = (
        "from fees import calculate_fee\n\n"
        "def charge_user(total: int) -> int:\n"
        "    # 你好世界🚀 multi-byte comment near caller\n"
        "    return calculate_fee(total)\n"
    )
    diff = _make_git_diff("fees.py", before, after)
    reader = InMemoryContextFileReader(
        {
            "fees.py": after,
            "service.py": caller,
            "extra_a.py": "def noop_a(): pass\n",
            "extra_b.py": "def noop_b(): pass\n",
        }
    )

    inline_pack = build_review_context_pack(
        diff,
        file_reader=reader,
        include_inline_excerpts=True,
        max_context_bytes=4096,
    )
    compact_pack = build_review_context_pack(
        diff,
        file_reader=reader,
        include_inline_excerpts=False,
        max_context_bytes=4096,
    )

    assert isinstance(inline_pack, ReviewContextPack)
    assert inline_pack.inline_context_included is True
    assert compact_pack.inline_context_included is False

    # Tool-capable compact index omits inline code blocks and is smaller.
    assert "```text" in inline_pack.interface_pack.rendered_markdown
    assert "```text" not in compact_pack.interface_pack.rendered_markdown
    assert "service.py:5" in compact_pack.interface_pack.rendered_markdown
    assert compact_pack.interface_pack.byte_size < inline_pack.interface_pack.byte_size

    # Tight UTF-8 byte cap truncates cleanly without splitting multi-byte chars.
    tight_cap = 140
    tight_pack = build_review_context_pack(
        diff,
        file_reader=reader,
        include_inline_excerpts=True,
        max_context_bytes=tight_cap,
        max_scan_files=2,
    )
    assert tight_pack.interface_pack.byte_size <= tight_cap
    assert len(tight_pack.interface_pack.rendered_markdown.encode("utf-8")) <= tight_cap
    assert tight_pack.truncated is True
    assert any(
        edge.startswith("scan_cap_reached:") for edge in tight_pack.interface_pack.unresolved_edges
    )


# ---------------------------------------------------------------------------
# 5. Deterministic zero-LLM risk lens profiler
# ---------------------------------------------------------------------------


def test_risk_classifier_returns_zero_lenses_for_docs_and_pure_ui_styling() -> None:
    doc_diff = (
        "diff --git a/docs/architecture.md b/docs/architecture.md\n"
        "--- a/docs/architecture.md\n"
        "+++ b/docs/architecture.md\n"
        "@@ -1,2 +1,3 @@\n"
        " # Notes\n"
        "+Mentions subprocess.run, flock, BEGIN IMMEDIATE, and BaseModel in prose.\n"
    )
    ui_diff = (
        "diff --git a/web/src/styles/theme.css b/web/src/styles/theme.css\n"
        "--- a/web/src/styles/theme.css\n"
        "+++ b/web/src/styles/theme.css\n"
        "@@ -1,2 +1,3 @@\n"
        " .btn {\n"
        "+  padding: 8px 12px;\n"
        " }\n"
        "diff --git a/web/src/components/Badge.tsx b/web/src/components/Badge.tsx\n"
        "--- a/web/src/components/Badge.tsx\n"
        "+++ b/web/src/components/Badge.tsx\n"
        "@@ -1,3 +1,3 @@\n"
        " export function Badge({ label }: { label: string }) {\n"
        '-  return <span className="text-sm">{label}</span>;\n'
        '+  return <span className="text-xs font-semibold">{label}</span>;\n'
        " }\n"
    )

    doc_manifest = extract_manifest_from_diff(doc_diff)
    doc_lenses, doc_reasons = classify_review_risk_lenses(doc_manifest, diff_text=doc_diff)
    assert doc_lenses == []
    assert doc_reasons == {}

    ui_manifest = extract_manifest_from_diff(ui_diff)
    ui_lenses, ui_reasons = classify_review_risk_lenses(ui_manifest, diff_text=ui_diff)
    assert ui_lenses == []
    assert ui_reasons == {}


def test_risk_classifier_detects_security_concurrency_and_contract_lenses_with_reasons() -> None:
    # 1. Security boundary (workflow + subprocess + symlink + mode bit)
    sec_manifest = [
        ContextManifestItem(
            path=".github/workflows/release.yml",
            change_kind="M",
        ),
        ContextManifestItem(
            path="scripts/helper.sh",
            change_kind="M",
            old_mode="100644",
            new_mode="100755",
        ),
    ]
    sec_diff = (
        "diff --git a/scripts/helper.sh b/scripts/helper.sh\n"
        "old mode 100644\n"
        "new mode 100755\n"
        "--- a/scripts/helper.sh\n"
        "+++ b/scripts/helper.sh\n"
        "@@ -1 +1,2 @@\n"
        " #!/usr/bin/env bash\n"
        "+curl -H 'Authorization: Bearer token' https://example.com\n"
    )
    sec_lenses, sec_reasons = classify_review_risk_lenses(sec_manifest, diff_text=sec_diff)
    assert sec_lenses == [ReviewLens.SECURITY_BOUNDARY]
    assert ReviewLens.SECURITY_BOUNDARY.value in sec_reasons
    assert any(".github/workflows/release.yml" in r for r in sec_reasons["security_boundary"])
    assert any("mode_change:" in r for r in sec_reasons["security_boundary"])

    # 2. Concurrency & state machine
    conc_manifest = [ContextManifestItem(path="forgecruise/engine/merge_queue.py")]
    conc_diff = (
        "diff --git a/forgecruise/engine/merge_queue.py b/forgecruise/engine/merge_queue.py\n"
        "--- a/forgecruise/engine/merge_queue.py\n"
        "+++ b/forgecruise/engine/merge_queue.py\n"
        "@@ -10,2 +10,4 @@\n"
        " def claim_next(conn):\n"
        "+    conn.execute('BEGIN IMMEDIATE')\n"
        "+    flock(fd, LOCK_EX)\n"
        "     return None\n"
    )
    conc_lenses, conc_reasons = classify_review_risk_lenses(conc_manifest, diff_text=conc_diff)
    assert conc_lenses == [ReviewLens.CONCURRENCY_STATE_MACHINE]
    assert len(conc_reasons["concurrency_state_machine"]) >= 2

    # 3. Contract & schema compatibility
    schema_manifest = [
        ContextManifestItem(path="forgecruise/models.py"),
        ContextManifestItem(path="web/src/api/schema.d.ts"),
    ]
    schema_diff = (
        "diff --git a/forgecruise/models.py b/forgecruise/models.py\n"
        "--- a/forgecruise/models.py\n"
        "+++ b/forgecruise/models.py\n"
        "@@ -1,3 +1,4 @@\n"
        " class SpecContract(BaseModel):\n"
        "     id: str\n"
        "+    priority: int = 0\n"
    )
    schema_lenses, schema_reasons = classify_review_risk_lenses(
        schema_manifest,
        diff_text=schema_diff,
        signature_deltas=[
            SignatureDelta(
                file_path="forgecruise/models.py",
                symbol_name="SpecContract",
                symbol_kind="pydantic_model",
                before_signature="class SpecContract(BaseModel) { id: str }",
                after_signature="class SpecContract(BaseModel) { id: str; priority: int = 0 }",
                change_kind="modified",
            )
        ],
    )
    assert schema_lenses == [ReviewLens.CONTRACT_SCHEMA_COMPAT]
    assert any("signature_delta:" in r for r in schema_reasons["contract_schema_compat"])

    # 4. Multi-risk diff with optional CORE_CORRECTNESS prepended
    multi_manifest = [
        ContextManifestItem(path="forgecruise/workspace.py"),
        ContextManifestItem(path="forgecruise/ports.py"),
        ContextManifestItem(path="forgecruise/scheduler.py"),
    ]
    multi_lenses, multi_reasons = classify_review_risk_lenses(
        multi_manifest,
        symbols=["PRAGMA user_version", "subprocess.run", "RLock"],
        include_core_lens=True,
    )
    assert multi_lenses == [
        ReviewLens.CORE_CORRECTNESS,
        ReviewLens.SECURITY_BOUNDARY,
        ReviewLens.CONCURRENCY_STATE_MACHINE,
        ReviewLens.CONTRACT_SCHEMA_COMPAT,
    ]
    assert set(multi_reasons) == {lens.value for lens in multi_lenses}


def test_edge_cases_empty_diff_c_quoted_paths_before_reader_and_ts_callers() -> None:
    # 1. Empty / whitespace diff produces clean zero-byte pack.
    empty_pack = build_review_context_pack("   \n")
    assert empty_pack.chunks == []
    assert empty_pack.interface_pack.signature_deltas == []
    assert empty_pack.interface_pack.caller_references == []
    assert empty_pack.interface_pack.unresolved_edges == []
    assert empty_pack.risk_lenses == []
    assert empty_pack.risk_reasons == {}
    assert empty_pack.total_bytes == 0
    assert empty_pack.truncated is False

    # 2. C-quoted path with spaces and UTF-8 octal escape decodes cleanly with exact bytes.
    quoted_diff = (
        'diff --git "a/dir with spaces/caf\\303\\251.py" "b/dir with spaces/caf\\303\\251.py"\n'
        '--- "a/dir with spaces/caf\\303\\251.py"\n'
        '+++ "b/dir with spaces/caf\\303\\251.py"\n'
        "@@ -1,2 +1,2 @@\n"
        " def brew() -> str:\n"
        "-    return 'old'\n"
        "+    return 'new'\n"
    )
    quoted_reader = InMemoryContextFileReader(
        {"dir with spaces/café.py": "def brew() -> str:\n    return 'new'\n"}
    )
    quoted_chunks = chunk_diff_semantically(quoted_diff, file_reader=quoted_reader)
    _assert_exact_byte_partition(quoted_diff, quoted_chunks)
    assert quoted_chunks[0].file_path == "dir with spaces/café.py"
    assert quoted_chunks[0].symbol_name == "brew"

    # 3. Explicit before_reader tracks removed & added symbols across TS files + callers.
    ts_before = "export function fetchOrders(id: string): Promise<void> {\n  return;\n}\n"
    ts_after = (
        "export function fetchOrders(id: string, limit: number): Promise<void> {\n"
        "  return;\n"
        "}\n"
        "export function cancelOrder(id: string): void {\n"
        "  return;\n"
        "}\n"
    )
    ts_caller = (
        "import { fetchOrders } from './orders';\n\n"
        "export function loadDashboard(userId: string) {\n"
        "  return fetchOrders(userId);\n"
        "}\n"
    )
    ts_diff = _make_git_diff("web/orders.ts", ts_before, ts_after)
    before_reader = InMemoryContextFileReader({"web/orders.ts": ts_before})
    after_reader = InMemoryContextFileReader(
        {
            "web/orders.ts": ts_after,
            "web/dashboard.ts": ts_caller,
        }
    )
    ts_pack = build_cross_module_interface_pack(
        ts_diff,
        file_reader=after_reader,
        before_reader=before_reader,
        include_inline_excerpts=True,
    )
    ts_deltas = {d.symbol_name: d for d in ts_pack.signature_deltas}
    assert ts_deltas["fetchOrders"].change_kind == "modified"
    assert ts_deltas["cancelOrder"].change_kind == "added"
    assert any(
        r.caller_path == "web/dashboard.ts"
        and r.target_symbol == "fetchOrders"
        and r.enclosing_symbol == "loadDashboard"
        for r in ts_pack.caller_references
    )

    # 4. Multi-method single hunk inside one class maps to enclosing class.
    cls_before = (
        "class Calc:\n    def a(self):\n        return 1\n    def b(self):\n        return 2\n"
    )
    cls_after = (
        "class Calc:\n    def a(self):\n        return 10\n    def b(self):\n        return 20\n"
    )
    cls_diff = _make_git_diff("calc.py", cls_before, cls_after)
    cls_chunks = chunk_diff_semantically(
        cls_diff, file_reader=InMemoryContextFileReader({"calc.py": cls_after})
    )
    _assert_exact_byte_partition(cls_diff, cls_chunks)
    assert len(cls_chunks) == 1
    assert cls_chunks[0].symbol_name == "Calc"
    assert cls_chunks[0].symbol_kind == "class"
    assert cls_chunks[0].start_line == 1
    assert cls_chunks[0].end_line == 5


def test_risk_classifier_catches_modes_and_sensitive_renames_on_trivial_paths() -> None:
    # 1. New Git symlink under a doc extension must trigger SECURITY_BOUNDARY.
    symlink_diff = (
        "diff --git a/docs/leak.md b/docs/leak.md\n"
        "new file mode 120000\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/docs/leak.md\n"
        "@@ -0,0 +1 @@\n"
        "+../../.env\n"
    )
    sym_manifest = extract_manifest_from_diff(symlink_diff)
    sym_lenses, sym_reasons = classify_review_risk_lenses(sym_manifest, diff_text=symlink_diff)
    assert sym_lenses == [ReviewLens.SECURITY_BOUNDARY]
    assert any(
        "mode_change: docs/leak.md (none -> 120000)" in r for r in sym_reasons["security_boundary"]
    )

    # 2. Retargeting an existing symlink under a doc extension (index ... 120000).
    retarget_diff = (
        "diff --git a/docs/link.md b/docs/link.md\n"
        "index 1111111..2222222 120000\n"
        "--- a/docs/link.md\n"
        "+++ b/docs/link.md\n"
        "@@ -1 +1 @@\n"
        "-README.md\n"
        "+/etc/passwd\n"
    )
    retarget_lenses, retarget_reasons = classify_review_risk_lenses([], diff_text=retarget_diff)
    assert retarget_lenses == [ReviewLens.SECURITY_BOUNDARY]
    assert any(
        "symlink_mode: docs/link.md (120000)" in r for r in retarget_reasons["security_boundary"]
    )

    # 3. Executable mode transition on a UI style file must trigger SECURITY_BOUNDARY.
    exec_manifest = [
        ContextManifestItem(
            path="web/src/styles/theme.css",
            change_kind="M",
            old_mode="100644",
            new_mode="100755",
        )
    ]
    exec_lenses, exec_reasons = classify_review_risk_lenses(exec_manifest)
    assert exec_lenses == [ReviewLens.SECURITY_BOUNDARY]
    assert any(
        "mode_change: web/src/styles/theme.css (100644 -> 100755)" in r
        for r in exec_reasons["security_boundary"]
    )

    # 4. Renaming a security-sensitive file (.github/workflows/ci.yml) to a doc path.
    sec_rename_diff = (
        "diff --git a/.github/workflows/ci.yml b/docs/old_ci.md\n"
        "similarity index 100%\n"
        "rename from .github/workflows/ci.yml\n"
        "rename to docs/old_ci.md\n"
    )
    sec_rename_manifest = extract_manifest_from_diff(sec_rename_diff)
    sec_rename_lenses, sec_rename_reasons = classify_review_risk_lenses(
        sec_rename_manifest, diff_text=sec_rename_diff
    )
    assert sec_rename_lenses == [ReviewLens.SECURITY_BOUNDARY]
    assert any(
        "old_path: .github/workflows/ci.yml" in r for r in sec_rename_reasons["security_boundary"]
    )

    # 5. Renaming a contract-sensitive file (forgecruise/models.py) to a doc path.
    contract_rename_manifest = [
        ContextManifestItem(
            path="docs/old_models.md",
            old_path="forgecruise/models.py",
            change_kind="R",
        )
    ]
    contract_lenses, contract_reasons = classify_review_risk_lenses(contract_rename_manifest)
    assert contract_lenses == [ReviewLens.CONTRACT_SCHEMA_COMPAT]
    assert any(
        "old_path: forgecruise/models.py" in r for r in contract_reasons["contract_schema_compat"]
    )

    # 6. Renaming a neutral code file with risky diff body to a doc path still scans hunks.
    code_to_doc_diff = (
        "diff --git a/billing/runner.py b/docs/old_runner.md\n"
        "similarity index 80%\n"
        "rename from billing/runner.py\n"
        "rename to docs/old_runner.md\n"
        "--- a/billing/runner.py\n"
        "+++ b/docs/old_runner.md\n"
        "@@ -1,2 +1,3 @@\n"
        " def run():\n"
        "+    subprocess.run(['git', 'status'])\n"
        "     return True\n"
    )
    code_to_doc_lenses, code_to_doc_reasons = classify_review_risk_lenses(
        [], diff_text=code_to_doc_diff
    )
    assert code_to_doc_lenses == [ReviewLens.SECURITY_BOUNDARY]
    assert any(
        "subprocess/shell/git execution: docs/old_runner.md" in r
        for r in code_to_doc_reasons["security_boundary"]
    )

    # 7. Renaming a plain doc file to another doc file with normal mode stays trivial.
    benign_rename_diff = (
        "diff --git a/docs/security.md b/docs/security_notes.md\n"
        "similarity index 100%\n"
        "rename from docs/security.md\n"
        "rename to docs/security_notes.md\n"
        "index 1111111..1111111 100644\n"
    )
    benign_lenses, benign_reasons = classify_review_risk_lenses([], diff_text=benign_rename_diff)
    assert benign_lenses == []
    assert benign_reasons == {}
