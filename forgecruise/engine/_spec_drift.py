"""Strictly read-only, offline, promisor-safe pre-coding Spec drift probe and formatter."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from forgecruise.models import AllowedPathsMode, RunPhase, SpecContract
from forgecruise.projections import redact_text
from forgecruise.runners._protocol import (
    MAX_DRIFT_CONTEXT_BYTES,
    _format_bounded_untrusted_text,
    _prompt_path,
    _prompt_token,
)
from forgecruise.workspace import (
    _display_path,
    _normalize_repo_rel_path,
    _run_git_hardened,
    match_repo_path_rule,
)

if TYPE_CHECKING:
    from forgecruise.store import RuntimeStore

AllowedPathDriftStatus = Literal[
    "exists",
    "touched_upstream",
    "renamed",
    "deleted_upstream",
    "missing_or_new",
    "unknown",
]

_DRIFT_STATUSES: frozenset[str] = frozenset(
    {"renamed", "deleted_upstream", "touched_upstream", "missing_or_new"}
)
_FULL_HEX_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")
_STATUS_TOKEN_RE = re.compile(r"^[AMDRCTUXB][0-9]*$")

DEFAULT_MAX_WALL_SEC = 5.0
DEFAULT_MAX_GIT_CALLS = 32
DEFAULT_LOOKBACK_COMMITS = 20
_DIFF_RENAME_LIMIT = 500
_MAX_RECORDED_ITEM_PATHS = 20
_MAX_RECORDED_DEP_FILES = 20
_MAX_PROMPT_ITEM_PATHS = 5
_MAX_PROMPT_DEP_FILES = 8
_MAX_PROMPT_WARNINGS = 5
_MAX_PROMPT_NOTES = 4


@dataclass(frozen=True)
class NameStatusEntry:
    """Single parsed entry from `git diff --name-status -M -z`."""

    status: str
    code: str
    path: str
    new_path: str | None = None


@dataclass
class AllowedPathDriftItem:
    """Read-only status of one declared `allowed_paths` rule at pinned `base_sha`."""

    rule: str
    status: AllowedPathDriftStatus
    renamed_to: list[str] = field(default_factory=list)
    touched_files: list[str] = field(default_factory=list)


@dataclass
class UpstreamMergeSummary:
    """Verified merged `depends_on` summary present in `base_sha` ancestry."""

    spec_id: str
    title: str
    merge_sha: str | None
    changed_files: list[str] = field(default_factory=list)
    changed_files_total: int = 0


@dataclass
class SpecDriftReport:
    """Deterministic read-only drift probe result (internal & CLI JSON only)."""

    status: Literal["ok", "unavailable"]
    spec_id: str
    target_branch: str
    base_sha: str | None
    baseline_sha: str | None
    baseline_source: Literal["recent_window", "unknown"]
    history_incomplete: bool
    has_drift: bool
    upstream_merges: list[UpstreamMergeSummary] = field(default_factory=list)
    path_statuses: list[AllowedPathDriftItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self, *, redact: bool = False) -> dict[str, Any]:
        """Serialize report to a plain JSON-safe dictionary, optionally redacting secrets."""
        raw = asdict(self)
        if not redact:
            return raw
        return _redact_drift_dict(raw)


def _redact_drift_dict(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": payload["status"],
        "spec_id": redact_text(str(payload["spec_id"])),
        "target_branch": redact_text(str(payload["target_branch"])),
        "base_sha": payload["base_sha"],
        "baseline_sha": payload["baseline_sha"],
        "baseline_source": payload["baseline_source"],
        "history_incomplete": bool(payload["history_incomplete"]),
        "has_drift": bool(payload["has_drift"]),
        "upstream_merges": [
            {
                "spec_id": redact_text(str(item["spec_id"])),
                "title": redact_text(str(item["title"])),
                "merge_sha": item["merge_sha"],
                "changed_files": [redact_text(str(p)) for p in item["changed_files"]],
                "changed_files_total": int(item["changed_files_total"]),
            }
            for item in payload["upstream_merges"]
        ],
        "path_statuses": [
            {
                "rule": redact_text(str(item["rule"])),
                "status": item["status"],
                "renamed_to": [redact_text(str(p)) for p in item["renamed_to"]],
                "touched_files": [redact_text(str(p)) for p in item["touched_files"]],
            }
            for item in payload["path_statuses"]
        ],
        "warnings": [redact_text(str(w)) for w in payload["warnings"]],
        "notes": [redact_text(str(n)) for n in payload["notes"]],
    }


def _is_valid_full_sha(value: str | None) -> bool:
    """Return True iff `value` is a strict 40-character hexadecimal Git OID."""
    return isinstance(value, str) and bool(_FULL_HEX_SHA_RE.fullmatch(value))


def _is_valid_branch_token(branch: str) -> bool:
    if not branch or branch != branch.strip():
        return False
    if branch.startswith("-") or "\x00" in branch or ".." in branch:
        return False
    return not any(ch.isspace() for ch in branch)


def parse_name_status_renames_z(raw_stdout: str) -> list[NameStatusEntry]:
    """Parse NUL-delimited `git diff --name-status -M -z` output fail-closed.

    - `R*` and `C*` statuses consume 3 tokens: `(status, old_path, new_path)`.
    - All other recognized statuses (`A`, `M`, `D`, `T`, `U`, `X`, `B`) consume 2 tokens.
    - Raises `ValueError` on truncated, malformed, or unrecognized token streams.
    """
    if raw_stdout == "":
        return []
    if not raw_stdout.endswith("\x00"):
        raise ValueError("Truncated git diff --name-status -z stream (missing trailing NUL)")

    tokens = raw_stdout[:-1].split("\x00")
    entries: list[NameStatusEntry] = []
    idx = 0
    total = len(tokens)
    while idx < total:
        status = tokens[idx]
        if not status or not _STATUS_TOKEN_RE.fullmatch(status):
            raise ValueError(f"Malformed git diff --name-status status token: {status!r}")
        code = status[0]
        if code in {"R", "C"}:
            if idx + 2 >= total:
                raise ValueError(
                    f"Truncated git diff --name-status -z record for status {status!r}"
                )
            old_path = tokens[idx + 1]
            new_path = tokens[idx + 2]
            if not old_path or not new_path:
                raise ValueError(f"Empty path in git diff --name-status -z record for {status!r}")
            entries.append(
                NameStatusEntry(status=status, code=code, path=old_path, new_path=new_path)
            )
            idx += 3
        else:
            if idx + 1 >= total:
                raise ValueError(
                    f"Truncated git diff --name-status -z record for status {status!r}"
                )
            path = tokens[idx + 1]
            if not path:
                raise ValueError(f"Empty path in git diff --name-status -z record for {status!r}")
            entries.append(NameStatusEntry(status=status, code=code, path=path, new_path=None))
            idx += 2

    return entries


class _BudgetExceededError(RuntimeError):
    """Internal signal when the drift probe exhausts its Git call or wall-clock budget."""


class _GitProbeRunner:
    """Budgeted, hook-disabled, offline Git subprocess wrapper for drift probing."""

    def __init__(
        self,
        repo_root: Path,
        *,
        git_bin: str = "git",
        max_wall_sec: float = DEFAULT_MAX_WALL_SEC,
        max_calls: int = DEFAULT_MAX_GIT_CALLS,
    ) -> None:
        self.repo_root = repo_root
        self.git_bin = git_bin
        self.max_wall_sec = max(0.0, max_wall_sec)
        self.max_calls = max(0, max_calls)
        self.deadline = time.monotonic() + self.max_wall_sec
        self.calls_used = 0
        self.budget_exceeded = False

    def run(
        self,
        args: list[str],
        *,
        literal_pathspecs: bool = True,
    ) -> tuple[int, str, str]:
        remaining = self.deadline - time.monotonic()
        if self.calls_used >= self.max_calls or remaining <= 0.0:
            self.budget_exceeded = True
            raise _BudgetExceededError("Drift probe Git call/time budget exhausted")
        self.calls_used += 1
        proc = _run_git_hardened(
            args,
            cwd=self.repo_root,
            git_bin=self.git_bin,
            check=False,
            timeout_sec=remaining,
            literal_pathspecs=literal_pathspecs,
        )
        if (proc.returncode == 124 and "timed out" in proc.stderr.lower()) or (
            time.monotonic() >= self.deadline
        ):
            self.budget_exceeded = True
        return proc.returncode, proc.stdout, proc.stderr


def _unavailable_report(
    spec: SpecContract,
    *,
    note: str,
    base_sha: str | None = None,
) -> SpecDriftReport:
    return SpecDriftReport(
        status="unavailable",
        spec_id=spec.id,
        target_branch=spec.target_branch,
        base_sha=base_sha,
        baseline_sha=None,
        baseline_source="unknown",
        history_incomplete=True,
        has_drift=False,
        upstream_merges=[],
        path_statuses=[],
        warnings=[],
        notes=[note],
    )


def _verify_exact_git_root(
    target_repo: Path,
    *,
    runner: _GitProbeRunner,
) -> tuple[Path | None, str | None]:
    """Confirm `target_repo` exists and is the exact Git repository/worktree root."""
    if not target_repo.exists() or not target_repo.is_dir():
        return None, f"Target repository directory does not exist: {target_repo}"
    if not (target_repo / ".git").exists():
        return None, f"Target directory is not a Git repository root (missing .git): {target_repo}"

    resolved = target_repo.resolve()
    runner.repo_root = resolved
    try:
        rc, stdout, _stderr = runner.run(["rev-parse", "--show-toplevel"])
    except _BudgetExceededError:
        return None, "Drift probe budget exceeded before verifying Git repository root."
    if rc != 0 or not stdout.strip():
        return None, f"Target directory is not a valid Git repository: {resolved}"

    top_level = Path(stdout.strip()).resolve()
    if top_level != resolved:
        return None, (
            f"Target directory {resolved} is not the exact Git root (top-level is {top_level})."
        )
    return resolved, None


def _resolve_base_commit(
    runner: _GitProbeRunner,
    *,
    target_branch: str,
    pinned_base_sha: str | None,
    refs_only: bool,
) -> tuple[str | None, str | None]:
    """Resolve a full OID, skipping object verification in partial clones."""
    if pinned_base_sha is not None:
        if not _is_valid_full_sha(pinned_base_sha):
            return None, f"Invalid pinned base_sha format: {pinned_base_sha!r}"
        if refs_only:
            return pinned_base_sha.lower(), None
        try:
            rc, stdout, _stderr = runner.run(
                ["rev-parse", "--verify", f"{pinned_base_sha}^{{commit}}"]
            )
        except _BudgetExceededError:
            return None, "Drift probe budget exceeded while verifying base_sha."
        verified = stdout.strip()
        if rc != 0 or not _is_valid_full_sha(verified):
            return None, f"Pinned base_sha {pinned_base_sha[:12]} does not resolve to a commit."
        return verified.lower(), None

    if not _is_valid_branch_token(target_branch):
        return None, f"Invalid target_branch refname: {target_branch!r}"

    refs = (f"refs/remotes/origin/{target_branch}", f"refs/heads/{target_branch}")
    if refs_only:
        # Read ref metadata only. Even peeling a ref to a commit can trigger a lazy fetch.
        try:
            rc, stdout, _ = runner.run(
                ["for-each-ref", "--format=%(refname) %(objectname)", "--", *refs]
            )
        except _BudgetExceededError:
            return None, "Drift probe budget exceeded while resolving target_branch."
        if rc == 0:
            tips = dict(line.split(" ", 1) for line in stdout.split("\n") if " " in line)
            for ref in refs:
                if _is_valid_full_sha(tips.get(ref)):
                    return tips[ref].lower(), None
        return None, f"Target branch {target_branch!r} could not be resolved locally."

    for ref in refs:
        try:
            rc, stdout, _stderr = runner.run(["rev-parse", "--verify", f"{ref}^{{commit}}"])
        except _BudgetExceededError:
            return None, "Drift probe budget exceeded while resolving target_branch."
        verified = stdout.strip()
        if rc == 0 and _is_valid_full_sha(verified):
            return verified.lower(), None

    return None, (
        f"Target branch {target_branch!r} could not be resolved locally "
        "(missing ref or empty repository)."
    )


def _is_promisor_repo(runner: _GitProbeRunner) -> tuple[bool, bool]:
    """Return `(is_promisor, failed)` using repo/worktree-only `git config --list -z`."""
    try:
        rc, stdout, _stderr = runner.run(["config", "--list", "-z"])
    except _BudgetExceededError:
        return False, True
    if rc != 0:
        return False, True

    for record in stdout.split("\x00"):
        if not record:
            continue
        key, sep, val = record.partition("\n")
        key_lower = key.strip().lower()
        val_clean = val.strip().lower()
        if key_lower == "extensions.partialclone":
            return True, False
        if key_lower.startswith("remote."):
            if key_lower.endswith(".partialclonefilter"):
                return True, False
            if key_lower.endswith(".promisor") and (
                not sep or val_clean not in {"false", "0", "no", "off", ""}
            ):
                return True, False
    return False, False


def _is_glob_rule(norm_rule: str) -> bool:
    """Match `forgecruise.workspace.match_repo_path_rule`: only `*` and `?` are glob wildcards."""
    return "*" in norm_rule or "?" in norm_rule


def _extract_static_glob_prefix(norm_rule: str) -> str | None:
    segments = [seg for seg in norm_rule.rstrip("/").split("/") if seg]
    static: list[str] = []
    for seg in segments:
        if "*" in seg or "?" in seg:
            break
        static.append(seg)
    return "/".join(static) if static else None


def _parse_ls_tree_types_z(raw_stdout: str) -> dict[str, str]:
    """Parse NUL-delimited `git ls-tree -z` output into `{path: obj_type}`."""
    result: dict[str, str] = {}
    for record in raw_stdout.split("\x00"):
        if not record:
            continue
        if "\t" not in record:
            continue
        meta, returned_path = record.split("\t", 1)
        parts = meta.split(" ", 2)
        if len(parts) != 3:
            continue
        _mode, obj_type, _oid = parts
        result[returned_path] = obj_type
    return result


def _check_allowed_paths_existence(
    runner: _GitProbeRunner,
    base_sha: str,
    rules: list[str],
) -> tuple[dict[str, bool | None], bool]:
    """Check existence of each declared `allowed_paths` rule at `base_sha`.

    Returns `(exists_by_rule, incomplete)` where `None` indicates check failure/budget hit.
    """
    exists_by_rule: dict[str, bool | None] = {}
    incomplete = False

    non_glob_by_depth: dict[int, list[tuple[str, str, bool]]] = {}
    glob_rules: list[tuple[str, str]] = []

    for rule in rules:
        norm = _normalize_repo_rel_path(rule)
        if not norm:
            exists_by_rule[rule] = False
            continue
        if norm == ".":
            exists_by_rule[rule] = True
            continue
        if _is_glob_rule(norm):
            glob_rules.append((rule, norm))
            continue
        is_dir_rule = norm.endswith("/")
        stripped = norm.rstrip("/")
        depth = stripped.count("/")
        non_glob_by_depth.setdefault(depth, []).append((rule, stripped, is_dir_rule))

    # Batch non-glob rules by path depth so no queried directory can expand a sibling path.
    for _depth, items in sorted(non_glob_by_depth.items()):
        unique_paths = sorted({stripped for _, stripped, _ in items})
        type_map: dict[str, str] = {}
        chunk_failed = False
        for start in range(0, len(unique_paths), 200):
            chunk = unique_paths[start : start + 200]
            try:
                rc, stdout, _stderr = runner.run(
                    ["ls-tree", "-z", base_sha, "--", *chunk],
                    literal_pathspecs=True,
                )
            except _BudgetExceededError:
                chunk_failed = True
                incomplete = True
                break
            if rc != 0:
                chunk_failed = True
                incomplete = True
                break
            type_map.update(_parse_ls_tree_types_z(stdout))

        for rule, stripped, is_dir_rule in items:
            if chunk_failed and stripped not in type_map:
                exists_by_rule[rule] = None
                continue
            obj_type = type_map.get(stripped)
            if is_dir_rule:
                exists_by_rule[rule] = obj_type == "tree"
            else:
                exists_by_rule[rule] = obj_type in {"blob", "tree"}

    # Check glob rules with static-prefix caching to conserve Git subprocess budget.
    prefix_cache: dict[str | None, list[str] | None] = {}
    for rule, norm in glob_rules:
        static_prefix = _extract_static_glob_prefix(norm)
        if static_prefix not in prefix_cache:
            cmd = ["ls-tree", "-r", "--name-only", "-z", base_sha]
            if static_prefix is not None:
                cmd.extend(["--", static_prefix])
            try:
                rc, stdout, _stderr = runner.run(cmd, literal_pathspecs=True)
            except _BudgetExceededError:
                prefix_cache[static_prefix] = None
                incomplete = True
            else:
                if rc != 0:
                    prefix_cache[static_prefix] = None
                    incomplete = True
                else:
                    prefix_cache[static_prefix] = [p for p in stdout.split("\x00") if p]

        listed = prefix_cache[static_prefix]
        if listed is None:
            exists_by_rule[rule] = None
        else:
            exists_by_rule[rule] = any(match_repo_path_rule(path, rule) for path in listed)

    return exists_by_rule, incomplete


def _collect_upstream_merges(
    runner: _GitProbeRunner,
    *,
    spec: SpecContract,
    base_sha: str,
    store: RuntimeStore | None,
    specs_by_id: Mapping[str, SpecContract] | None,
    warnings: list[str],
    notes: list[str],
) -> tuple[list[UpstreamMergeSummary], bool]:
    """Collect verified merged `depends_on` summaries whose `merge_sha` is an ancestor."""
    if not spec.depends_on or store is None:
        return [], False

    summaries: list[UpstreamMergeSummary] = []
    incomplete = False

    for dep_id in spec.depends_on:
        dep_key = dep_id.strip().upper()
        try:
            merged_runs = store.list_runs(spec_id=dep_key, phases=[RunPhase.MERGED])
        except Exception as exc:
            incomplete = True
            notes.append(f"Unable to read merged runs for dependency {dep_key}: {exc}")
            continue
        if not merged_runs:
            continue

        dep_run = merged_runs[0]
        raw_sha = dep_run.merge_sha
        if not _is_valid_full_sha(raw_sha):
            notes.append(
                f"Dependency {dep_key} has no verifiable 40-char merge_sha; skipped commit summary."
            )
            continue

        assert raw_sha is not None
        candidate_sha = raw_sha.lower()
        try:
            rc, _stdout, _stderr = runner.run(
                ["merge-base", "--is-ancestor", candidate_sha, base_sha]
            )
        except _BudgetExceededError:
            incomplete = True
            notes.append(
                f"Drift probe budget exceeded while verifying ancestry of dependency {dep_key}."
            )
            break

        if rc != 0:
            warnings.append(
                f"Merged dependency {dep_key} ({candidate_sha[:8]}) is not an ancestor of "
                f"base_sha ({base_sha[:8]})."
            )
            continue

        dep_spec = specs_by_id.get(dep_key) if specs_by_id is not None else None
        title = dep_spec.title if dep_spec is not None else ""

        changed: list[str] = [p for p in dep_run.changed_files if p.strip()]
        if not changed:
            try:
                rc, stdout, _stderr = runner.run(
                    [
                        "-c",
                        "diff.external=",
                        "diff",
                        "--no-color",
                        "--no-textconv",
                        "--name-only",
                        "-z",
                        "--ignore-submodules=none",
                        f"{candidate_sha}^1..{candidate_sha}",
                        "--",
                    ],
                    literal_pathspecs=True,
                )
            except _BudgetExceededError:
                incomplete = True
                notes.append(
                    f"Drift probe budget exceeded while reading changed files for {dep_key}."
                )
            else:
                if rc == 0:
                    changed = sorted({p for p in stdout.split("\x00") if p})
                else:
                    incomplete = True

        deduped = list(dict.fromkeys(changed))
        summaries.append(
            UpstreamMergeSummary(
                spec_id=dep_key,
                title=title,
                merge_sha=candidate_sha,
                changed_files=[_display_path(p) for p in deduped[:_MAX_RECORDED_DEP_FILES]],
                changed_files_total=len(deduped),
            )
        )

    return summaries, incomplete


def _classify_allowed_paths(
    rules: list[str],
    *,
    exists_by_rule: dict[str, bool | None],
    diff_entries: list[NameStatusEntry],
    warnings: list[str],
) -> list[AllowedPathDriftItem]:
    items: list[AllowedPathDriftItem] = []

    for rule in rules:
        exists = exists_by_rule.get(rule)
        renamed_to_seen: list[str] = []
        touched_seen: list[str] = []
        was_deleted = False

        for entry in diff_entries:
            if entry.code == "R":
                assert entry.new_path is not None
                old_matches = match_repo_path_rule(entry.path, rule)
                new_matches = match_repo_path_rule(entry.new_path, rule)
                if old_matches:
                    if entry.new_path not in renamed_to_seen:
                        renamed_to_seen.append(entry.new_path)
                    if new_matches and entry.new_path not in touched_seen:
                        touched_seen.append(entry.new_path)
                elif new_matches and entry.new_path not in touched_seen:
                    touched_seen.append(entry.new_path)
            elif entry.code == "C":
                assert entry.new_path is not None
                # Copies never remove `old_path`; only record `new_path` if it matches `rule`.
                if (
                    match_repo_path_rule(entry.new_path, rule)
                    and entry.new_path not in touched_seen
                ):
                    touched_seen.append(entry.new_path)
            elif entry.code == "D":
                if match_repo_path_rule(entry.path, rule):
                    was_deleted = True
                    if entry.path not in touched_seen:
                        touched_seen.append(entry.path)
            else:
                if match_repo_path_rule(entry.path, rule) and entry.path not in touched_seen:
                    touched_seen.append(entry.path)

        # Match raw Git paths first: escaping a surrogate changes '?' and separator semantics.
        renamed_to = [_display_path(p) for p in sorted(renamed_to_seen)[:_MAX_RECORDED_ITEM_PATHS]]
        touched_files = [_display_path(p) for p in sorted(touched_seen)[:_MAX_RECORDED_ITEM_PATHS]]

        status: AllowedPathDriftStatus
        if exists is None:
            status = "unknown"
        elif not exists:
            if renamed_to:
                status = "renamed"
                dest_preview = ", ".join(renamed_to[:3])
                warnings.append(f"Allowed path {rule!r} was renamed to {dest_preview}.")
            elif was_deleted:
                status = "deleted_upstream"
                warnings.append(f"Allowed path {rule!r} was deleted upstream.")
            else:
                status = "missing_or_new"
        else:
            status = (
                "touched_upstream" if (renamed_to or touched_files or was_deleted) else "exists"
            )

        items.append(
            AllowedPathDriftItem(
                rule=rule,
                status=status,
                renamed_to=renamed_to,
                touched_files=touched_files,
            )
        )

    return items


def probe_spec_drift(
    target_repo: Path,
    spec: SpecContract,
    *,
    base_sha: str | None = None,
    store: RuntimeStore | None = None,
    specs_by_id: Mapping[str, SpecContract] | None = None,
    git_bin: str = "git",
    max_wall_sec: float = DEFAULT_MAX_WALL_SEC,
    max_calls: int = DEFAULT_MAX_GIT_CALLS,
    lookback_commits: int = DEFAULT_LOOKBACK_COMMITS,
) -> SpecDriftReport:
    """Run a strictly read-only, offline, promisor-safe Git drift probe for `spec`."""
    runner = _GitProbeRunner(
        target_repo,
        git_bin=git_bin,
        max_wall_sec=max_wall_sec,
        max_calls=max_calls,
    )

    resolved_root, root_err = _verify_exact_git_root(target_repo, runner=runner)
    if resolved_root is None:
        return _unavailable_report(spec, note=root_err or "Target repository is unavailable.")

    is_promisor, config_failed = _is_promisor_repo(runner)
    if config_failed:
        return _unavailable_report(
            spec, note="Unable to inspect local Git config; skipped object reads to avoid fetches."
        )

    resolved_base, base_err = _resolve_base_commit(
        runner,
        target_branch=spec.target_branch,
        pinned_base_sha=base_sha,
        refs_only=is_promisor,
    )
    if resolved_base is None:
        return _unavailable_report(
            spec,
            note=base_err or "Unable to resolve base commit for drift probe.",
        )

    warnings: list[str] = []
    notes: list[str] = []
    history_incomplete = False
    baseline_sha: str | None = None
    baseline_source: Literal["recent_window", "unknown"] = "unknown"
    diff_entries: list[NameStatusEntry] = []

    if is_promisor:
        history_incomplete = True
        notes.append(
            "Partial/promisor clone detected. Skipped commit verification, history, path "
            "and dependency checks to avoid implicit object fetches."
        )
        path_statuses = [AllowedPathDriftItem(rule, "unknown") for rule in spec.allowed_paths]
        upstream_merges: list[UpstreamMergeSummary] = []
    else:
        try:
            rc_shallow, out_shallow, _ = runner.run(["rev-parse", "--is-shallow-repository"])
            if rc_shallow == 0 and out_shallow.strip().lower() == "true":
                history_incomplete = True
                notes.append(
                    "Shallow repository detected; recent rename/modification history "
                    "may be incomplete."
                )

            max_count = max(2, lookback_commits + 1)
            rc_rev, out_rev, _ = runner.run(
                ["rev-list", "--first-parent", f"--max-count={max_count}", resolved_base]
            )
            commits = [ln.strip() for ln in out_rev.splitlines() if ln.strip()]
            if (
                rc_rev == 0
                and len(commits) >= 2
                and _is_valid_full_sha(commits[-1])
                and commits[-1].lower() != resolved_base
            ):
                baseline_sha = commits[-1].lower()
                baseline_source = "recent_window"
            else:
                history_incomplete = True
                notes.append(
                    "Fewer than 2 first-parent commits available at base_sha; "
                    "recent rename/modification lookback unavailable."
                )
        except _BudgetExceededError:
            history_incomplete = True
            notes.append("Drift probe budget exceeded before completing history lookback.")

        if baseline_sha is not None:
            try:
                rc_diff, out_diff, _ = runner.run(
                    [
                        "-c",
                        "diff.external=",
                        "-c",
                        f"diff.renameLimit={_DIFF_RENAME_LIMIT}",
                        "diff",
                        "--no-color",
                        "--no-textconv",
                        "--name-status",
                        "-M",
                        "-z",
                        "--ignore-submodules=none",
                        f"{baseline_sha}..{resolved_base}",
                        "--",
                    ],
                    literal_pathspecs=True,
                )
                if rc_diff != 0:
                    history_incomplete = True
                    baseline_sha = None
                    baseline_source = "unknown"
                    notes.append("Recent history diff failed; rename/modification data omitted.")
                else:
                    try:
                        diff_entries = parse_name_status_renames_z(out_diff)
                    except ValueError as exc:
                        history_incomplete = True
                        baseline_sha = None
                        baseline_source = "unknown"
                        notes.append(f"Malformed git diff --name-status -z output: {exc}")
            except _BudgetExceededError:
                history_incomplete = True
                baseline_sha = None
                baseline_source = "unknown"
                notes.append("Drift probe budget exceeded during recent history diff.")

        exists_by_rule, exist_incomplete = _check_allowed_paths_existence(
            runner,
            resolved_base,
            list(spec.allowed_paths),
        )
        if exist_incomplete:
            history_incomplete = True

        path_statuses = _classify_allowed_paths(
            list(spec.allowed_paths),
            exists_by_rule=exists_by_rule,
            diff_entries=diff_entries,
            warnings=warnings,
        )

        upstream_merges, dep_incomplete = _collect_upstream_merges(
            runner,
            spec=spec,
            base_sha=resolved_base,
            store=store,
            specs_by_id=specs_by_id,
            warnings=warnings,
            notes=notes,
        )
        if dep_incomplete:
            history_incomplete = True

    if runner.budget_exceeded:
        history_incomplete = True
        budget_note = (
            "Drift probe reached its Git call or wall-clock budget; results may be partial."
        )
        if budget_note not in notes:
            notes.append(budget_note)

    if any(item.status == "missing_or_new" for item in path_statuses):
        notes.append(
            "Paths marked missing_or_new were not found at base_sha (may be planned new files "
            "or moved prior to the lookback window)."
        )

    has_drift = any(item.status in _DRIFT_STATUSES for item in path_statuses)

    return SpecDriftReport(
        status="ok",
        spec_id=spec.id,
        target_branch=spec.target_branch,
        base_sha=resolved_base,
        baseline_sha=baseline_sha,
        baseline_source=baseline_source,
        history_incomplete=history_incomplete,
        has_drift=has_drift,
        upstream_merges=upstream_merges,
        path_statuses=path_statuses,
        warnings=warnings,
        notes=notes,
    )


def format_drift_context_for_coding(
    report: SpecDriftReport,
    *,
    allowed_paths_mode: AllowedPathsMode = AllowedPathsMode.HARD,
    max_bytes: int = MAX_DRIFT_CONTEXT_BYTES,
) -> str:
    """Format a compact, escaped, whole-entry-budgeted coding context block, or `""` if clean."""
    if report.status != "ok":
        return ""
    if not report.has_drift and not report.upstream_merges:
        return ""
    if max_bytes <= 0:
        return ""

    entries: list[str] = []
    safe_branch = _prompt_token(redact_text(report.target_branch))
    base_short = report.base_sha[:12] if report.base_sha else "unknown"
    if report.baseline_sha:
        window_str = f"recent_window `{report.baseline_sha[:12]}..{base_short}`"
    else:
        window_str = "lookback unavailable"
    incomplete_str = " (history incomplete)" if report.history_incomplete else ""
    entries.append(
        f"- Target branch `{safe_branch}` at `{base_short}` ({window_str}{incomplete_str})."
    )

    if allowed_paths_mode == AllowedPathsMode.ADVISORY:
        entries.append(
            "- Guidance (`advisory` allowed_paths): Inspect the live worktree before editing. "
            "Legitimate adaptations to moved or reshaped targets are permitted outside advisory "
            "`allowed_paths`, while unlisted `protected_paths` and `spec.md` remain hard "
            "boundaries."
        )
    else:
        entries.append(
            "- Guidance (`hard` allowed_paths): Inspect the live worktree before editing. "
            "If a required target moved outside `allowed_paths`, do NOT fabricate deformed "
            "workarounds to bypass hard boundaries."
        )

    drifted_items = [item for item in report.path_statuses if item.status != "exists"]
    clean_count = len(report.path_statuses) - len(drifted_items)
    if drifted_items:
        for item in drifted_items:
            safe_rule = _prompt_path(redact_text(item.rule))
            parts = [f"- Path `{safe_rule}`: `{item.status}`"]
            if item.renamed_to:
                dests = ", ".join(
                    f"`{_prompt_path(redact_text(p))}`"
                    for p in item.renamed_to[:_MAX_PROMPT_ITEM_PATHS]
                )
                extra_r = len(item.renamed_to) - _MAX_PROMPT_ITEM_PATHS
                suffix_r = f" (+{extra_r} more)" if extra_r > 0 else ""
                parts.append(f"renamed_to={dests}{suffix_r}")
            if item.touched_files:
                touched = ", ".join(
                    f"`{_prompt_path(redact_text(p))}`"
                    for p in item.touched_files[:_MAX_PROMPT_ITEM_PATHS]
                )
                extra_t = len(item.touched_files) - _MAX_PROMPT_ITEM_PATHS
                suffix_t = f" (+{extra_t} more)" if extra_t > 0 else ""
                parts.append(f"touched={touched}{suffix_t}")
            if item.status == "missing_or_new":
                parts.append("(planned new file or moved prior to lookback window)")
            entries.append("; ".join(parts))
    if clean_count > 0:
        entries.append(f"- Unchanged `allowed_paths` present at `base_sha`: {clean_count} path(s).")

    for merge in report.upstream_merges:
        safe_dep = _prompt_token(redact_text(merge.spec_id))
        sha_part = f" @ `{merge.merge_sha[:12]}`" if merge.merge_sha else ""
        title_part = (
            f" {_format_bounded_untrusted_text(redact_text(merge.title), max_bytes=200)}"
            if merge.title.strip()
            else ""
        )
        if merge.changed_files:
            shown = merge.changed_files[:_MAX_PROMPT_DEP_FILES]
            files_str = ", ".join(f"`{_prompt_path(redact_text(p))}`" for p in shown)
            remaining_files = max(0, merge.changed_files_total - len(shown))
            extra_f = f" (+{remaining_files} more)" if remaining_files > 0 else ""
            entries.append(
                f"- Merged dependency `{safe_dep}`{sha_part}{title_part}: "
                f"{merge.changed_files_total} file(s): {files_str}{extra_f}"
            )
        else:
            entries.append(f"- Merged dependency `{safe_dep}`{sha_part}{title_part}.")

    for warning in report.warnings[:_MAX_PROMPT_WARNINGS]:
        rendered_warn = _format_bounded_untrusted_text(redact_text(warning), max_bytes=300)
        entries.append(f"- Warning: {rendered_warn}")

    for note in report.notes[:_MAX_PROMPT_NOTES]:
        rendered_note = _format_bounded_untrusted_text(redact_text(note), max_bytes=300)
        entries.append(f"- Note: {rendered_note}")

    return _join_whole_entries_within_budget(entries, max_bytes=max_bytes)


def _join_whole_entries_within_budget(entries: list[str], *, max_bytes: int) -> str:
    """Pack whole entry lines strictly within `max_bytes` UTF-8 bytes without clipping mid-entry."""
    if not entries or max_bytes <= 0:
        return ""
    full = "\n".join(entries)
    if len(full.encode("utf-8")) <= max_bytes:
        return full

    kept: list[str] = []
    used = 0
    total = len(entries)
    for idx, entry in enumerate(entries):
        remaining_after = total - (idx + 1)
        footer = (
            f"\n- ... (truncated: omitted {remaining_after} additional drift entry/entries)"
            if remaining_after > 0
            else ""
        )
        footer_bytes = len(footer.encode("utf-8"))
        sep = 1 if kept else 0
        entry_bytes = len(entry.encode("utf-8"))
        if used + sep + entry_bytes + footer_bytes > max_bytes:
            break
        kept.append(entry)
        used += sep + entry_bytes

    omitted = total - len(kept)
    if omitted > 0:
        footer_line = f"- ... (truncated: omitted {omitted} additional drift entry/entries)"
        sep = 1 if kept else 0
        if used + sep + len(footer_line.encode("utf-8")) <= max_bytes:
            kept.append(footer_line)
    return "\n".join(kept)
