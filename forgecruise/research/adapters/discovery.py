"""Thin Type A read-only `DiscoveryAdapter` with pinned citation & egress verification."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from forgecruise._safe_files import atomic_write_bytes_nofollow
from forgecruise.config import (
    ResearchBackendBinding,
    ResearchPolicyConfig,
    _has_control_chars,
)
from forgecruise.research.adapters import ExternalResearchAdapterBase
from forgecruise.research.audit import DiscoveryCitation, DiscoveryClaim
from forgecruise.research.exchange import (
    DEFAULT_MAX_JSON_BYTES,
    DEFAULT_MAX_WALK_DEPTH,
    ExchangeQuotaExceededError,
    ExchangeValidationError,
    SealedArtifactBundle,
    StagedExchangePaths,
    _open_regular_file_nofollow_bounded,
    compute_tree_manifest_sha,
    parse_untrusted_json_file,
)
from forgecruise.research.models import (
    DiscoveryTask,
    ExperimentTrial,
    ResearchArtifact,
    ResearchArtifactBundle,
    ResearchJob,
    ResearchProgress,
    ResearchRequest,
    canonical_json_bytes,
)
from forgecruise.research.process import (
    ResearchIsolationViolationError,
    ResearchLaunchError,
    validate_research_dispatch_isolation,
)
from forgecruise.workspace import _is_unsafe_repo_path

if TYPE_CHECKING:
    from forgecruise.store import RuntimeStore

_MAX_CITATIONS = 128
_MAX_CITATION_LINES = 128
_MAX_EXCERPT_BYTES = 8192

_LOCATION_RE = re.compile(r"^(?P<path>.+?):L?(?P<start>\d+)(?:-L?(?P<end>\d+))?$")

_FORBIDDEN_EGRESS_FLAGS: frozenset[str] = frozenset(
    {
        "--allow-network",
        "--online",
        "--web-search",
        "--fetch-urls",
        "--egress",
        "--internet",
        "--enable-network",
    }
)

_DENIED_EGRESS_VALUES: frozenset[str] = frozenset({"none", "deny", "denied", "off", "disabled"})


@dataclass(frozen=True)
class NormalizedDiscoveryCitation:
    """Verified, content-addressed citation anchored to a pinned file/line passage."""

    path: str
    start_line: int
    end_line: int
    passage_id: str
    excerpt: str


@dataclass(frozen=True)
class NormalizedDiscoveryReport:
    """Structured Type A discovery report normalized from an external read-only CLI."""

    source_set_sha: str
    rubric_sha: str
    decision_blocked: str
    hypotheses: tuple[str, ...]
    includes_status_quo: bool
    contradictions: tuple[str, ...]
    discriminating_test: str
    citations: tuple[NormalizedDiscoveryCitation, ...]

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "schema": "forgecruise.discovery.v1",
            "source_set_sha": self.source_set_sha,
            "rubric_sha": self.rubric_sha,
            "decision_blocked": self.decision_blocked,
            "hypotheses": list(self.hypotheses),
            "includes_status_quo": self.includes_status_quo,
            "contradictions": list(self.contradictions),
            "discriminating_test": self.discriminating_test,
            "citations": [
                {
                    "path": c.path,
                    "start_line": c.start_line,
                    "end_line": c.end_line,
                    "passage_id": c.passage_id,
                    "excerpt": c.excerpt,
                }
                for c in self.citations
            ],
        }

    def to_discovery_claim(self) -> DiscoveryClaim:
        return DiscoveryClaim(
            hypotheses=self.hypotheses,
            includes_status_quo=self.includes_status_quo,
            discriminating_test=self.discriminating_test,
            citations=tuple(
                DiscoveryCitation(
                    path=c.path,
                    start_line=c.start_line,
                    end_line=c.end_line,
                    excerpt=c.excerpt,
                )
                for c in self.citations
            ),
        )


def validate_discovery_binding(
    binding: ResearchBackendBinding,
    *,
    policy: ResearchPolicyConfig,
    allow_egress: bool = False,
) -> None:
    """Enforce `isolated_container` & default-denied egress for Type A discovery fail-closed."""
    validate_research_dispatch_isolation(
        policy=policy,
        binding=binding,
        adapter_capability=binding.isolation_mode,
        executes_untrusted_code=True,
    )
    if allow_egress:
        return

    raw_net = binding.resource_limits.get("network")
    if raw_net is not None and str(raw_net).strip().lower() != "none":
        raise ResearchIsolationViolationError(
            f"DiscoveryAdapter enforces default-denied egress (network='none'), "
            f"refusing resource_limits.network={raw_net!r}."
        )
    raw_egress = binding.resource_limits.get("egress")
    if raw_egress is not None and str(raw_egress).strip().lower() not in _DENIED_EGRESS_VALUES:
        raise ResearchIsolationViolationError(
            f"DiscoveryAdapter enforces default-denied egress, refusing "
            f"resource_limits.egress={raw_egress!r}."
        )

    argv = list(binding.fixed_argv)
    for idx, tok in enumerate(argv):
        lowered = tok.strip().lower()
        flag_head = lowered.split("=", 1)[0]
        if flag_head in _FORBIDDEN_EGRESS_FLAGS:
            raise ResearchIsolationViolationError(
                f"DiscoveryAdapter enforces default-denied egress, refusing flag {tok!r}."
            )
        if lowered.startswith("--network="):
            net_val = lowered.split("=", 1)[1].strip()
            if net_val != "none":
                raise ResearchIsolationViolationError(
                    f"DiscoveryAdapter enforces default-denied egress, refusing {tok!r}."
                )
        elif lowered == "--network" and idx + 1 < len(argv):
            net_val = argv[idx + 1].strip().lower()
            if net_val != "none":
                raise ResearchIsolationViolationError(
                    "DiscoveryAdapter enforces default-denied egress, refusing "
                    f"'--network {argv[idx + 1]}'."
                )


def _normalize_citation_entry(
    raw: Any,
    *,
    idx: int,
    snapshot_dir: Path,
    resolved_root: Path,
    line_cache: dict[Path, list[str]],
) -> NormalizedDiscoveryCitation:
    if not isinstance(raw, Mapping):
        raise ExchangeValidationError(f"Discovery citation #{idx} must be a JSON object")

    raw_path = raw.get("path") or raw.get("file")
    raw_start = raw.get("start_line") if "start_line" in raw else raw.get("line")
    raw_end = raw.get("end_line")

    if raw_path is None and isinstance(raw.get("location"), str):
        match = _LOCATION_RE.match(raw["location"].strip())
        if match is None:
            raise ExchangeValidationError(
                f"Discovery citation #{idx} has unparseable location: {raw['location']!r}"
            )
        raw_path = match.group("path")
        raw_start = int(match.group("start"))
        raw_end = int(match.group("end")) if match.group("end") else raw_start

    if not isinstance(raw_path, str):
        raise ExchangeValidationError(f"Discovery citation #{idx} missing 'path'")
    cleaned_path = raw_path.strip().replace("\\", "/")
    while cleaned_path.startswith("./"):
        cleaned_path = cleaned_path[2:]
    if (
        not cleaned_path
        or cleaned_path.startswith("/")
        or "\\" in raw_path
        or _has_control_chars(cleaned_path)
        or _is_unsafe_repo_path(cleaned_path)
    ):
        raise ExchangeValidationError(
            f"Discovery citation #{idx} has unsafe or unpinned path: {raw_path!r}"
        )
    parts = PurePosixPath(cleaned_path).parts
    if not parts or any(p in {".", ".."} for p in parts):
        raise ExchangeValidationError(
            f"Discovery citation #{idx} path contains traversal segment: {raw_path!r}"
        )

    if isinstance(raw_start, bool) or not isinstance(raw_start, int) or raw_start < 1:
        raise ExchangeValidationError(
            f"Discovery citation #{idx} start_line must be an integer >= 1, got {raw_start!r}"
        )
    start_line = raw_start
    if raw_end is None:
        end_line = start_line
    elif isinstance(raw_end, bool) or not isinstance(raw_end, int) or raw_end < start_line:
        raise ExchangeValidationError(
            f"Discovery citation #{idx} end_line must be an integer >= start_line, got {raw_end!r}"
        )
    else:
        end_line = raw_end

    if end_line - start_line + 1 > _MAX_CITATION_LINES:
        raise ExchangeQuotaExceededError(f"Discovery citation #{idx} exceeds line span limit")

    cur = snapshot_dir
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise ExchangeValidationError(
                f"Discovery citation #{idx} traverses forbidden symlink: {cleaned_path!r}"
            )
    if not cur.exists():
        raise ExchangeValidationError(
            f"Discovery citation #{idx} references nonexistent file: {cleaned_path!r}"
        )
    real_target = cur.resolve(strict=True)
    st = os.lstat(real_target)
    if not real_target.is_relative_to(resolved_root) or not stat.S_ISREG(st.st_mode):
        raise ExchangeValidationError(
            f"Discovery citation #{idx} escapes snapshot or is non-regular: {cleaned_path!r}"
        )

    # Cache just the most recent source, even for reports citing many large files.
    if real_target not in line_cache:
        line_cache.clear()
        file_bytes = _open_regular_file_nofollow_bounded(
            real_target, max_bytes=DEFAULT_MAX_JSON_BYTES, reject_hardlinks=False
        )
        try:
            lines = file_bytes.decode("utf-8", errors="strict").splitlines()
        except UnicodeDecodeError as exc:
            raise ExchangeValidationError(
                f"Discovery citation #{idx} target {cleaned_path!r} is not UTF-8: {exc}"
            ) from exc

        line_cache[real_target] = lines
    lines = line_cache[real_target]
    if end_line > len(lines):
        raise ExchangeValidationError(
            f"Discovery citation #{idx} line range {start_line}..{end_line} out of bounds "
            f"for {cleaned_path!r} ({len(lines)} lines)"
        )

    passage = "\n".join(lines[start_line - 1 : end_line])
    raw_excerpt = raw.get("excerpt") if "excerpt" in raw else raw.get("quote")
    if raw_excerpt is not None:
        if not isinstance(raw_excerpt, str) or "\x00" in raw_excerpt or not raw_excerpt.strip():
            raise ExchangeValidationError(f"Discovery citation #{idx} has invalid or empty excerpt")
        expected_excerpt = raw_excerpt.strip()
        if expected_excerpt not in passage:
            raise ExchangeValidationError(
                f"Discovery citation #{idx} excerpt mismatch in {cleaned_path!r} "
                f"lines {start_line}..{end_line}"
            )
        normalized_excerpt = expected_excerpt
    else:
        normalized_excerpt = passage.strip()
        if not normalized_excerpt:
            raise ExchangeValidationError(
                f"Discovery citation #{idx} points to an empty passage in {cleaned_path!r}"
            )

    if len(normalized_excerpt.encode("utf-8")) > _MAX_EXCERPT_BYTES:
        raise ExchangeQuotaExceededError(f"Discovery citation #{idx} excerpt exceeds byte limit")
    passage_hash = hashlib.sha256(passage.encode("utf-8")).hexdigest()[:12]
    passage_id = f"{cleaned_path}:L{start_line}-L{end_line}#{passage_hash}"
    if "passage_id" in raw and raw["passage_id"] != passage_id:
        raise ExchangeValidationError(f"Discovery citation #{idx} passage_id mismatch")
    return NormalizedDiscoveryCitation(
        path=cleaned_path,
        start_line=start_line,
        end_line=end_line,
        passage_id=passage_id,
        excerpt=normalized_excerpt,
    )


def normalize_discovery_report(
    raw_obj: Any,
    *,
    snapshot_dir: Path,
    expected_source_set_sha: str,
    expected_rubric_sha: str,
    decision_blocked: str,
) -> NormalizedDiscoveryReport:
    """Validate and normalize untrusted Type A discovery output against `snapshot_dir`."""
    if not isinstance(raw_obj, Mapping):
        raise ExchangeValidationError("Discovery output root must be a JSON object")
    if raw_obj.get("finalist_patch_sha") is not None or raw_obj.get("patch") is not None:
        raise ExchangeValidationError(
            "Type A discovery output must never include finalist_patch_sha or code patches"
        )
    if "source_set_sha" in raw_obj:
        reported_src = raw_obj.get("source_set_sha")
        if not isinstance(reported_src, str) or reported_src.strip() != expected_source_set_sha:
            raise ExchangeValidationError(
                f"Discovery output source_set_sha ({reported_src!r}) does not match pinned "
                f"expected source_set_sha ({expected_source_set_sha})."
            )
    if "rubric_sha" in raw_obj:
        reported_rubric = raw_obj.get("rubric_sha")
        if not isinstance(reported_rubric, str) or reported_rubric.strip() != expected_rubric_sha:
            raise ExchangeValidationError(
                f"Discovery output rubric_sha ({reported_rubric!r}) does not match pinned "
                f"expected rubric_sha ({expected_rubric_sha})."
            )

    actual_source_sha = compute_tree_manifest_sha(snapshot_dir)
    if actual_source_sha != expected_source_set_sha:
        raise ExchangeValidationError(
            f"Type A source snapshot mutated or mismatched: expected {expected_source_set_sha}, "
            f"got {actual_source_sha}"
        )

    raw_hyps = raw_obj.get("hypotheses")
    if not isinstance(raw_hyps, list):
        raise ExchangeValidationError("Discovery output must include a 'hypotheses' list")
    hypotheses: list[str] = []
    for h in raw_hyps:
        if not isinstance(h, str) or "\x00" in h or not h.strip():
            raise ExchangeValidationError(f"Invalid hypothesis entry: {h!r}")
        hypotheses.append(h.strip())
    if len(hypotheses) < 2:
        raise ExchangeValidationError(
            f"Discovery output must present >= 2 competing hypotheses (got {len(hypotheses)})"
        )

    includes_status_quo = raw_obj.get("includes_status_quo")
    if includes_status_quo is not True:
        raise ExchangeValidationError(
            "Discovery output must explicitly set includes_status_quo=true"
        )

    raw_test = raw_obj.get("discriminating_test") or raw_obj.get("cheapest_discriminating_test")
    if not isinstance(raw_test, str) or "\x00" in raw_test or not raw_test.strip():
        raise ExchangeValidationError(
            "Discovery output must include a non-empty 'discriminating_test'"
        )
    discriminating_test = raw_test.strip()

    raw_contradictions = raw_obj.get("contradictions", [])
    if not isinstance(raw_contradictions, list):
        raise ExchangeValidationError("Discovery output 'contradictions' must be a list")
    contradictions: list[str] = []
    for item in raw_contradictions:
        if not isinstance(item, str) or "\x00" in item or not item.strip():
            raise ExchangeValidationError(f"Invalid contradiction entry: {item!r}")
        contradictions.append(item.strip())

    raw_citations = raw_obj.get("citations")
    if not isinstance(raw_citations, list) or not raw_citations:
        raise ExchangeValidationError("Discovery output must include at least one citation")

    if len(raw_citations) > _MAX_CITATIONS:
        raise ExchangeQuotaExceededError(f"Discovery report exceeds {_MAX_CITATIONS} citations")
    line_cache: dict[Path, list[str]] = {}
    resolved_root = snapshot_dir.resolve(strict=True)
    normalized_citations = tuple(
        _normalize_citation_entry(
            entry,
            idx=idx,
            snapshot_dir=snapshot_dir,
            resolved_root=resolved_root,
            line_cache=line_cache,
        )
        for idx, entry in enumerate(raw_citations)
    )

    return NormalizedDiscoveryReport(
        source_set_sha=expected_source_set_sha,
        rubric_sha=expected_rubric_sha,
        decision_blocked=decision_blocked,
        hypotheses=tuple(hypotheses),
        includes_status_quo=True,
        contradictions=tuple(contradictions),
        discriminating_test=discriminating_test,
        citations=normalized_citations,
    )


def extract_discovery_claim_from_bundle(
    sealed: SealedArtifactBundle,
) -> DiscoveryClaim | None:
    """Extract a `DiscoveryClaim` from a sealed Type A discovery evidence JSON artifact."""
    for artifact in sealed.bundle.files:
        if artifact.role == "evidence" and artifact.media_type == "application/json":
            blob_path = sealed.blob_paths.get(artifact.sha256)
            if blob_path is None:
                continue
            try:
                parsed = parse_untrusted_json_file(blob_path, max_bytes=DEFAULT_MAX_JSON_BYTES)
            except Exception:
                continue
            if (
                not isinstance(parsed, Mapping)
                or parsed.get("schema") != "forgecruise.discovery.v1"
            ):
                continue
            raw_hyps = parsed.get("hypotheses")
            raw_cits = parsed.get("citations")
            raw_test = parsed.get("discriminating_test")
            if (
                not isinstance(raw_hyps, list)
                or not isinstance(raw_cits, list)
                or not raw_cits
                or not isinstance(raw_test, str)
                or not raw_test.strip()
                or parsed.get("includes_status_quo") is not True
            ):
                return None
            hypotheses: list[str] = []
            for h in raw_hyps:
                if not isinstance(h, str) or not h.strip():
                    return None
                hypotheses.append(h.strip())
            citations: list[DiscoveryCitation] = []
            for c in raw_cits:
                if not isinstance(c, Mapping):
                    return None
                c_path = c.get("path")
                c_start = c.get("start_line")
                c_end = c.get("end_line")
                c_excerpt = c.get("excerpt")
                if (
                    not isinstance(c_path, str)
                    or not c_path.strip()
                    or isinstance(c_start, bool)
                    or not isinstance(c_start, int)
                    or c_start < 1
                    or isinstance(c_end, bool)
                    or not isinstance(c_end, int)
                    or c_end < c_start
                ):
                    return None
                if c_excerpt is not None and (
                    not isinstance(c_excerpt, str) or not c_excerpt.strip()
                ):
                    return None
                citations.append(
                    DiscoveryCitation(
                        path=c_path.strip(),
                        start_line=c_start,
                        end_line=c_end,
                        excerpt=c_excerpt.strip() if c_excerpt is not None else None,
                    )
                )
            return DiscoveryClaim(
                hypotheses=tuple(hypotheses),
                includes_status_quo=True,
                discriminating_test=raw_test.strip(),
                citations=tuple(citations),
            )
    return None


def _render_discovery_markdown(report: NormalizedDiscoveryReport, *, spec_id: str) -> str:
    lines = [
        f"# Discovery Dossier: {spec_id}",
        "",
        f"- **Decision Blocked**: {report.decision_blocked}",
        f"- **Pinned Source Set SHA-256**: `{report.source_set_sha}`",
        f"- **Pinned Rubric SHA-256**: `{report.rubric_sha}`",
        f"- **Includes Status Quo**: `{str(report.includes_status_quo).lower()}`",
        "- **Finalist Patch**: `none` (Type A read-only discovery)",
        "",
        "## Competing Hypotheses",
    ]
    for idx, hyp in enumerate(report.hypotheses, start=1):
        lines.append(f"{idx}. {hyp}")
    lines.extend(["", "## Contradictions & Open Tensions"])
    if report.contradictions:
        for item in report.contradictions:
            lines.append(f"- {item}")
    else:
        lines.append("- None recorded.")
    lines.extend(
        [
            "",
            "## Cheapest Discriminating Test",
            report.discriminating_test,
            "",
            "## Verified Citations",
        ]
    )
    for cit in report.citations:
        excerpt_one_line = cit.excerpt.replace("\n", " / ")[:200]
        lines.append(
            f"- `{cit.passage_id}` (`{cit.path}:{cit.start_line}-{cit.end_line}`): "
            f"`{excerpt_one_line}`"
        )
    return "\n".join(lines) + "\n"


class DiscoveryAdapter(ExternalResearchAdapterBase):
    """Thin Type A read-only discovery/literature adapter enforcing zero-patch & egress rules."""

    adapter_kind: str = "discovery"
    output_filenames: tuple[str, ...] = ("discovery_output.json", "discovery.json")

    def __init__(
        self,
        *,
        backend_name: str,
        binding: ResearchBackendBinding,
        policy: ResearchPolicyConfig,
        state_root: Path,
        store: RuntimeStore | None = None,
        exchange_paths: Mapping[str, StagedExchangePaths] | None = None,
        exchange_resolver: Callable[[ResearchRequest], StagedExchangePaths] | None = None,
        forbidden_host_roots: Sequence[Path] = (),
        docker_bin: str | None = None,
        allow_egress: bool = False,
        on_launch_intent_persisted: Callable[[ResearchJob], None] | None = None,
    ) -> None:
        self._allow_egress = bool(allow_egress)
        validate_discovery_binding(
            binding,
            policy=policy,
            allow_egress=self._allow_egress,
        )
        super().__init__(
            backend_name=backend_name,
            binding=binding,
            policy=policy,
            state_root=state_root,
            store=store,
            exchange_paths=exchange_paths,
            exchange_resolver=exchange_resolver,
            forbidden_host_roots=forbidden_host_roots,
            docker_bin=docker_bin,
            executes_untrusted_code=True,
            on_launch_intent_persisted=on_launch_intent_persisted,
        )

    def _validate_before_start(
        self,
        request: ResearchRequest,
        staged: StagedExchangePaths,
    ) -> None:
        validate_discovery_binding(
            self._binding,
            policy=self._policy,
            allow_egress=self._allow_egress,
        )
        task = request.contract.task
        if not isinstance(task, DiscoveryTask):
            raise ResearchLaunchError(
                f"DiscoveryAdapter supports Type A DiscoveryTask only, got mode={task.mode!r}."
            )
        if staged.snapshot_sha != task.source_set_sha:
            raise ResearchLaunchError(
                f"DiscoveryAdapter snapshot_sha ({staged.snapshot_sha}) does not match pinned "
                f"task.source_set_sha ({task.source_set_sha})."
            )
        committed_src = request.plan_commitments.get("source_set_sha")
        if committed_src is not None and committed_src != task.source_set_sha:
            raise ResearchLaunchError(
                "DiscoveryAdapter plan_commitments.source_set_sha conflicts with "
                "task.source_set_sha"
            )
        committed_rubric = request.plan_commitments.get("rubric_sha")
        if committed_rubric is not None and committed_rubric != task.rubric_sha:
            raise ResearchLaunchError(
                "DiscoveryAdapter plan_commitments.rubric_sha conflicts with task.rubric_sha"
            )

    def _prepare_scratch(
        self,
        request: ResearchRequest,
        staged: StagedExchangePaths,
    ) -> None:
        task = request.contract.task
        assert isinstance(task, DiscoveryTask)
        config_payload = {
            "adapter": self.adapter_kind,
            "attempt_id": request.attempt_id,
            "spec_id": request.spec_id,
            "decision_blocked": task.decision_blocked,
            "source_set_sha": task.source_set_sha,
            "rubric_sha": task.rubric_sha,
            "read_only": True,
            "allow_egress": self._allow_egress,
            "output_relpath": self.output_filenames[0],
        }
        # Worker-readable config in scratch/; authoritative metadata strictly in controller state!
        self._write_scratch_json(staged.scratch_dir, "discovery_config.json", config_payload)
        self._write_controller_meta(
            request.attempt_id,
            {**config_payload, "bundle_materialized": False},
        )

    def _load_meta(self, record: Mapping[str, Any]) -> dict[str, Any]:
        return self._read_controller_meta(str(record["attempt_id"]))

    def _find_discovery_output(self, record: Mapping[str, Any]) -> Path | None:
        scratch_dir = Path(str(record["scratch_dir"]))
        out_dir = Path(str(record["out_dir"]))
        for base in (scratch_dir, out_dir):
            for fname in self.output_filenames:
                candidate = base / fname
                if candidate.exists() or candidate.is_symlink():
                    return candidate
        return None

    def _translate_events(
        self,
        record: dict[str, Any],
        *,
        after_seq: int,
    ) -> Sequence[ResearchProgress | ExperimentTrial] | None:
        meta = self._load_meta(record)
        if meta.get("bundle_materialized") is True:
            return None
        return ()

    def _assert_zero_patches(self, scratch_dir: Path, out_dir: Path) -> None:
        def check_dir(base: Path, depth: int) -> None:
            if depth > DEFAULT_MAX_WALK_DEPTH:
                raise ExchangeQuotaExceededError("Discovery output directory nesting too deep")
            if base.is_symlink():
                raise ExchangeValidationError(f"Symlink forbidden in Discovery output: {base}")
            with os.scandir(base) as entries:
                for entry in entries:
                    if entry.name.lower().endswith((".patch", ".diff")):
                        raise ExchangeValidationError(
                            f"Type A DiscoveryAdapter forbids patch/diff artifacts: {entry.name!r}"
                        )
                    if entry.is_dir(follow_symlinks=False):
                        check_dir(Path(entry.path), depth + 1)

        check_dir(scratch_dir, 0)
        check_dir(out_dir, 0)

    def _materialize_out_bundle(self, record: dict[str, Any]) -> None:
        out_dir = Path(str(record["out_dir"]))
        scratch_dir = Path(str(record["scratch_dir"]))
        in_dir = Path(str(record["in_dir"]))
        snapshot_dir = in_dir / "snapshot"

        meta = self._load_meta(record)
        self._assert_zero_patches(scratch_dir, out_dir)

        # Always confirm read-only zero-mutation invariant on pinned snapshot.
        actual_source_sha = compute_tree_manifest_sha(snapshot_dir)
        expected_source_sha = str(meta["source_set_sha"])
        if actual_source_sha != expected_source_sha:
            raise ExchangeValidationError(
                f"Discovery snapshot modified or mismatched: expected {expected_source_sha}, "
                f"got {actual_source_sha}"
            )

        if meta.get("bundle_materialized") is True:
            return

        blobs_dir = self._prepare_output(out_dir, meta)

        output_path = self._find_discovery_output(record)
        if output_path is None:
            raise ExchangeValidationError("Discovery run did not produce discovery_output.json.")
        output_limit = int(record["max_output_bytes"])
        max_bytes = min(output_limit, DEFAULT_MAX_JSON_BYTES)
        raw_obj = parse_untrusted_json_file(output_path, max_bytes=max_bytes)
        normalized = normalize_discovery_report(
            raw_obj,
            snapshot_dir=snapshot_dir,
            expected_source_set_sha=expected_source_sha,
            expected_rubric_sha=str(meta["rubric_sha"]),
            decision_blocked=str(meta["decision_blocked"]),
        )

        json_bytes = canonical_json_bytes(normalized.to_json_dict())
        if len(json_bytes) > max_bytes:
            raise ExchangeQuotaExceededError("Normalized Discovery JSON exceeds byte limit")
        report_md = _render_discovery_markdown(normalized, spec_id=str(meta["spec_id"]))
        report_bytes = report_md.encode("utf-8")
        if len(report_bytes) + len(json_bytes) > output_limit:
            raise ExchangeQuotaExceededError("Discovery reports exceed output byte limit")
        json_sha = hashlib.sha256(json_bytes).hexdigest()
        atomic_write_bytes_nofollow(
            blobs_dir / json_sha,
            json_bytes,
            state_dir=out_dir,
            file_mode=0o600,
            sync_dir=True,
        )

        report_sha = hashlib.sha256(report_bytes).hexdigest()
        atomic_write_bytes_nofollow(
            blobs_dir / report_sha,
            report_bytes,
            state_dir=out_dir,
            file_mode=0o600,
            sync_dir=True,
        )

        progress_ev = ResearchProgress(
            attempt_id=str(record["attempt_id"]),
            seq=1,
            substate="collecting",
            completed_trials=0,
            wall_seconds_used=0,
            message=(
                f"Discovery dossier normalized with {len(normalized.citations)} verified "
                f"citation(s) and {len(normalized.hypotheses)} competing hypotheses."
            ),
            recorded_at=record["finished_at"] or record["started_at"],
        )
        events_bytes = canonical_json_bytes(progress_ev) + b"\n"
        journal_sha = hashlib.sha256(events_bytes).hexdigest()

        artifacts = (
            ResearchArtifact(
                path=f"blobs/{report_sha}",
                sha256=report_sha,
                size_bytes=len(report_bytes),
                media_type="text/markdown",
                role="report",
            ),
            ResearchArtifact(
                path=f"blobs/{json_sha}",
                sha256=json_sha,
                size_bytes=len(json_bytes),
                media_type="application/json",
                role="evidence",
            ),
        )
        bundle = ResearchArtifactBundle(
            request_sha=str(record["request_sha"]),
            journal_sha=journal_sha,
            final_seq=1,
            files=artifacts,
            trials=(),
            report_sha=report_sha,
            finalist_patch_sha=None,
        )
        self._publish_bundle(out_dir, meta, events_bytes, bundle)
