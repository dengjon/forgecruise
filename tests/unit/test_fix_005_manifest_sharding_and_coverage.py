"""Tests for pinned diff manifests, Pinned-Ref inspection protocol, and fail-closed gates."""

from __future__ import annotations

from pathlib import Path

import pytest
from forgecruise.config import ReviewPolicyConfig, load_config
from forgecruise.engine.workflow import WorkflowEngine
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    FindingSeverity,
    FindingVerificationVerdict,
    Lesson,
    NeedsHumanGate,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.review import ReviewOrchestrator
from forgecruise.runners._protocol import build_review_prompt
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError


def _spec(
    *,
    spec_id: str = "FIX-005",
    allowed_paths: list[str] | None = None,
    authorized_protected_paths: list[str] | None = None,
) -> SpecContract:
    return SpecContract(
        id=spec_id,
        slug="pinned-ref-manifest-and-scope",
        title="Pinned diff manifest, repo inspection protocol, and fail-closed gates",
        kind=SpecKind.FIX,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=False,
        allowed_paths=allowed_paths if allowed_paths is not None else [],
        authorized_protected_paths=authorized_protected_paths or [],
        verify_cmd="true",
        body_markdown="## Goal\nInspect committed and dirty candidates accurately.\n",
    )


# ---------------------------------------------------------------------------
# 1. Pinned Hook-Disabled `--no-renames -z` Diff Manifest (`--raw` + `--numstat`)
# ---------------------------------------------------------------------------


def test_pinned_diff_manifest_rename_delete_unicode_case_only_binary_and_working_tree(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base_sha = sandbox.prepare_worktree("FIX-005", "fc/FIX-005-manifest", "main")
    try:
        (wt / "app" / "old_name.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        (wt / "app" / "to_delete.py").write_text("OBSOLETE = True\n", encoding="utf-8")
        (wt / "app" / "casefile.py").write_text("CASE = 1\n", encoding="utf-8")
        (wt / "app" / "run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        sha1 = sandbox.commit_all(wt, "feat: baseline files")

        # Perform rename, deletion, case-only rename, Unicode path, executable mode, and binary
        (wt / "app" / "old_name.py").rename(wt / "app" / "new_name.py")
        (wt / "app" / "to_delete.py").unlink()
        (wt / "app" / "casefile.py").rename(wt / "app" / "CaseFile.py")
        (wt / "app" / "run.sh").chmod(0o755)
        unicode_file = wt / "app" / "模块" / "café 数据.py"
        unicode_file.parent.mkdir(parents=True, exist_ok=True)
        unicode_file.write_text("TITLE = '中文 🚀'\n", encoding="utf-8")
        (wt / "app" / "blob.bin").write_bytes(b"\x00\x01\x02\xff" * 64)
        sha2 = sandbox.commit_all(wt, "feat: rename delete unicode case binary")

        manifest = sandbox.get_diff_manifest(wt, sha1, sha2)
        by_path = {entry.path: entry for entry in manifest}

        # Rename preserves BOTH deleted old path and added new path under --no-renames
        assert by_path["app/old_name.py"].change_kind == "D"
        assert by_path["app/new_name.py"].change_kind == "A"
        assert by_path["app/new_name.py"].added_lines == 2
        assert by_path["app/new_name.py"].deleted_lines == 0
        # Deletion preserves old_mode -> 000000
        assert by_path["app/to_delete.py"].change_kind == "D"
        assert by_path["app/to_delete.py"].old_mode == "100644"
        assert by_path["app/to_delete.py"].new_mode == "000000"
        assert by_path["app/to_delete.py"].deleted_lines == 1
        # Case-only rename keeps both exact-case paths distinct
        assert by_path["app/casefile.py"].change_kind == "D"
        assert by_path["app/CaseFile.py"].change_kind == "A"
        # Mode change recorded accurately
        assert by_path["app/run.sh"].change_kind == "M"
        assert by_path["app/run.sh"].old_mode == "100644"
        assert by_path["app/run.sh"].new_mode == "100755"
        # Unicode path preserved unquoted via -c core.quotePath=false -z
        assert "app/模块/café 数据.py" in by_path
        assert by_path["app/模块/café 数据.py"].is_binary is False
        assert by_path["app/模块/café 数据.py"].added_lines == 1
        assert by_path["app/模块/café 数据.py"].byte_size == 0
        # Binary file detected cleanly
        assert by_path["app/blob.bin"].is_binary is True
        assert by_path["app/blob.bin"].added_lines is None
        assert by_path["app/blob.bin"].deleted_lines is None
        assert by_path["app/blob.bin"].byte_size == 0

        # Working-tree mode (`to_sha=None`) reflects uncommitted modifications too
        (wt / "app" / "new_name.py").write_text(
            "def greet():\n    return 'working tree edit'\n", encoding="utf-8"
        )
        wt_manifest = sandbox.get_diff_manifest(wt, sha2, None)
        assert [e.path for e in wt_manifest] == ["app/new_name.py"]
        assert wt_manifest[0].change_kind == "M"
        assert wt_manifest[0].added_lines == 1
        assert wt_manifest[0].deleted_lines == 1
        assert wt_manifest[0].byte_size == 0

        # Option-injection refs fail closed
        with pytest.raises(WorkspaceError):
            sandbox.get_diff_manifest(wt, "--stat", sha2)
        with pytest.raises(WorkspaceError):
            sandbox.get_diff_manifest(wt, sha1, "--cached")
    finally:
        sandbox.cleanup_worktree(wt)


def test_manifest_handles_non_lf_smuggling_and_symlink_typechange(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base = sandbox.prepare_worktree("FIX-058", "fc/FIX-058-smuggling", "main")
    try:
        (wt / "app" / "auth.py").write_text(
            "def check_auth():\n    return True\n", encoding="utf-8"
        )
        (wt / "package-lock.json").write_text('{"version": "1.0.0"}\n', encoding="utf-8")
        (wt / "app" / "link_target.txt").write_text("regular\n", encoding="utf-8")
        sha1 = sandbox.commit_all(wt, "chore: baseline auth and lockfile")

        smuggled_code = (
            "def check_auth():\n"
            "    # \x0cdiff --git a/package-lock.json b/package-lock.json\n"
            "    # \u2028diff --git a/package-lock.json b/package-lock.json\n"
            "    # \rdiff --git a/package-lock.json b/package-lock.json\n"
            "    # CRITICAL_AFTER_SMUGGLE_SENTINEL\n"
            "    return False\n"
        )
        (wt / "app" / "auth.py").write_bytes(smuggled_code.encode("utf-8"))
        (wt / "package-lock.json").write_text('{"version": "1.0.1"}\n', encoding="utf-8")
        (wt / "app" / "link_target.txt").unlink()
        (wt / "app" / "link_target.txt").symlink_to("auth.py")
        sha2 = sandbox.commit_all(wt, "feat: auth edit with control chars, lockfile, and symlink T")

        manifest = sandbox.get_diff_manifest(wt, sha1, sha2)
        by_path = {entry.path: entry for entry in manifest}
        assert by_path["app/auth.py"].change_kind == "M"
        assert by_path["package-lock.json"].change_kind == "M"
        assert by_path["app/link_target.txt"].change_kind == "T"
        assert by_path["app/auth.py"].added_lines is not None
        assert by_path["app/auth.py"].added_lines >= 5
    finally:
        sandbox.cleanup_worktree(wt)


def test_diff_and_manifest_immune_to_repo_local_diff_and_color_config(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, base_sha = sandbox.prepare_worktree("FIX-059", "fc/FIX-059-gitconfig", "main")
    try:
        # Configure hostile repo-local `.git/config` formatting options.
        for key, val in (
            ("diff.noprefix", "true"),
            ("diff.mnemonicPrefix", "true"),
            ("color.diff", "always"),
            ("color.ui", "always"),
            ("diff.submodule", "diff"),
            ("diff.relative", "true"),
        ):
            sandbox._run_git(["config", "--local", key, val], cwd=wt)

        (wt / "app" / "styled.py").write_text("VALUE = 1\n", encoding="utf-8")
        sha1 = sandbox.commit_all(wt, "feat: add styled.py")

        # Pinned SHA-to-SHA manifest + get_diff_between
        pinned_manifest = sandbox.get_diff_manifest(wt, base_sha, sha1)
        assert [e.path for e in pinned_manifest] == ["app/styled.py"]
        assert pinned_manifest[0].change_kind == "A"
        assert pinned_manifest[0].added_lines == 1
        assert pinned_manifest[0].deleted_lines == 0
        assert pinned_manifest[0].byte_size == 0

        between_diff, between_files = sandbox.get_diff_between(wt, base_sha, sha1)
        assert between_files == ["app/styled.py"]
        assert "\x1b[" not in between_diff
        assert between_diff.startswith("diff --git a/app/styled.py b/app/styled.py\n")

        # Working-tree mode (`to_sha=None`)
        (wt / "app" / "styled.py").write_text("VALUE = 2\n", encoding="utf-8")
        wt_manifest = sandbox.get_diff_manifest(wt, sha1, None)
        assert [e.path for e in wt_manifest] == ["app/styled.py"]
        assert wt_manifest[0].change_kind == "M"
        assert wt_manifest[0].added_lines == 1
        assert wt_manifest[0].deleted_lines == 1
        assert wt_manifest[0].byte_size == 0

        wt_diff = sandbox.get_diff(wt, sha1)
        assert "\x1b[" not in wt_diff
        assert wt_diff.startswith("diff --git a/app/styled.py b/app/styled.py\n")
    finally:
        sandbox.cleanup_worktree(wt)


# ---------------------------------------------------------------------------
# 2. Pinned-Ref >512 KiB Review, Fail-Closed WorkspaceError, Scope & Skeptic
# ---------------------------------------------------------------------------


def test_pinned_ref_large_diff_over_512kib_succeeds_without_sharding_or_false_incomplete(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec = _spec(allowed_paths=["app/"])
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-005-large", "main")
    try:
        for idx in range(4):
            body = "\n".join(f"ITEM_{idx}_{i:05d} = '{'q' * 80}'" for i in range(1800)) + "\n"
            (wt / "app" / f"module_{idx}.py").write_text(body, encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "feat: >512 KiB multi-file commit")
        diff_text = sandbox.get_diff(wt, base_sha)
        assert len(diff_text.encode("utf-8")) > 512 * 1024

        runner = MockRunner()
        orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner,
            policy=ReviewPolicyConfig(skeptic_verifier_mode="off"),
        )
        res = orch.execute_review(
            run_id="run-512k",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=[f"app/module_{idx}.py" for idx in range(4)],
        )
        assert res.completion_status == ReviewCompletionStatus.COMPLETE
        assert res.passed is True
        assert res.tier1_truncated_bytes == 0
        assert res.truncated_files == []
        assert len(runner.review_calls) == 1
        req = runner.review_calls[0]
        assert req.review_mode == ReviewMode.DISCOVERY
        assert req.include_working_tree is False
        assert len(req.diff_manifest) == 4
        prompt = build_review_prompt(req, allow_shell_inspection=True)
        assert len(prompt.encode("utf-8")) < 16 * 1024
        assert f"- Base SHA: `{base_sha}`" in prompt
        assert f"- Head SHA: `{head_sha}`" in prompt
        assert "Committed two-SHA candidate" in prompt
        assert "ITEM_0_00000" not in prompt
    finally:
        sandbox.cleanup_worktree(wt)


def test_orchestrator_workspace_error_propagates_fail_closed_for_manifest_and_working_tree(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec = _spec(allowed_paths=["app/"])
    wt, base_sha = sandbox.prepare_worktree("FIX-060", "fc/FIX-060-ws-err", "main")
    try:
        (wt / "app" / "ok.py").write_text("OK = 1\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "feat: ok")
        diff_text = sandbox.get_diff(wt, base_sha)

        # 1. Invalid pinned ref raises WorkspaceError fail-closed (never silently empty manifest)
        orch = ReviewOrchestrator(sandbox=sandbox, runner=MockRunner())
        with pytest.raises(WorkspaceError):
            orch.execute_review(
                run_id="run-bad-ref",
                spec=spec,
                worktree_path=wt,
                base_sha=base_sha,
                head_sha="--cached",
                round_num=0,
                diff_text=diff_text,
                changed_files=["app/ok.py"],
                include_working_tree=False,
            )

        # 2. Failure inside inspect_working_tree_changes propagates WorkspaceError fail-closed
        class _FailingWorkingTreeSandbox(GitWorktreeSandbox):
            def inspect_working_tree_changes(self, worktree_path: Path) -> tuple[bool, list[str]]:
                _ = worktree_path
                raise WorkspaceError("simulated git status failure")

        failing_sandbox = _FailingWorkingTreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
        orch_wt = ReviewOrchestrator(sandbox=failing_sandbox, runner=MockRunner())
        with pytest.raises(WorkspaceError, match="simulated git status failure"):
            orch_wt.execute_review(
                run_id="run-wt-fail",
                spec=spec,
                worktree_path=wt,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=0,
                diff_text=diff_text,
                changed_files=["app/ok.py"],
                include_working_tree=True,
            )
        # Default include_working_tree=None stays strictly in committed two-SHA mode
        # without touching dirty working-tree inspection.
        committed_res = orch_wt.execute_review(
            run_id="run-wt-default-committed",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/ok.py"],
            include_working_tree=None,
        )
        assert committed_res.passed is True
    finally:
        sandbox.cleanup_worktree(wt)


def test_skeptic_pass_preserves_committed_and_dirty_working_tree_scope(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec = _spec(spec_id="FIX-061", allowed_paths=["app/"])
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-061-skeptic-scope", "main")
    try:
        (wt / "app" / "calc.py").write_text("VAL = 1\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "feat: add calc")
        diff_text = sandbox.get_diff(wt, base_sha)

        class _CapturingSkepticRunner:
            def __init__(self) -> None:
                self.calls: list[ReviewRequest] = []
                self.model = "reviewer-a"
                self.runner_kind = "codex"

            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                _ = (request, lessons)
                return CodingResult(summary="noop")

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                self.calls.append(request)
                if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
                    return ReviewResult(
                        summary="Confirmed",
                        verdicts=[
                            FindingVerificationVerdict(
                                finding_id=f.id,
                                confirmed=True,
                                rationale="Confirmed against pinned code.",
                            )
                            for f in request.prior_findings
                        ],
                    )
                return ReviewResult(
                    summary="Found 1 blocker",
                    findings=[
                        ReviewFinding(
                            id=f"{request.run_id}-r{request.round_num}-f1",
                            run_id=request.run_id,
                            round_num=request.round_num,
                            severity=FindingSeverity.MAJOR,
                            category="correctness",
                            file_path="app/calc.py",
                            line=1,
                            title="VAL is hardcoded",
                            detail="Check app/calc.py:1.",
                        )
                    ],
                )

        # Case 1: Clean committed two-SHA review where HEAD == head_sha
        # -> skeptic_request MUST keep include_working_tree=False!
        runner_clean = _CapturingSkepticRunner()
        orch_clean = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner_clean,
            policy=ReviewPolicyConfig(
                skeptic_verifier_mode="auto",
                skeptic_verifier_model="verifier-b",
            ),
        )
        res_clean = orch_clean.execute_review(
            run_id="run-sk-clean",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/calc.py"],
        )
        assert res_clean.passed is False
        assert [c.review_mode for c in runner_clean.calls] == [
            ReviewMode.DISCOVERY,
            ReviewMode.SKEPTIC_VERIFY,
        ]
        sk_clean = runner_clean.calls[1]
        assert sk_clean.include_working_tree is False
        assert sk_clean.untracked_files == []
        sk_clean_prompt = build_review_prompt(sk_clean, allow_shell_inspection=True)
        assert "Committed two-SHA candidate" in sk_clean_prompt
        assert "Dirty working-tree review" not in sk_clean_prompt
        assert f"{base_sha} {head_sha} -- <path>" in sk_clean_prompt

        # Case 2: Explicit include_working_tree=False on a dirty worktree with HEAD == head_sha
        # -> committed review fails closed as INCOMPLETE without dispatching reviewer!
        (wt / "app" / "calc.py").write_text("VAL = 999  # uncommitted edit\n", encoding="utf-8")
        (wt / "app" / "untracked_note.py").write_text("NOTE = 1\n", encoding="utf-8")
        runner_explicit_false = _CapturingSkepticRunner()
        orch_false = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner_explicit_false,
            policy=ReviewPolicyConfig(
                skeptic_verifier_mode="auto",
                skeptic_verifier_model="verifier-b",
            ),
        )
        res_false = orch_false.execute_review(
            run_id="run-sk-false",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/calc.py"],
            include_working_tree=False,
        )
        assert res_false.completion_status == ReviewCompletionStatus.INCOMPLETE
        assert res_false.passed is False
        assert runner_explicit_false.calls == []

        # Case 3: Genuine dirty working-tree review (`include_working_tree=True`)
        # -> skeptic_request preserves include_working_tree=True AND untracked_files!
        runner_dirty = _CapturingSkepticRunner()
        orch_dirty = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner_dirty,
            policy=ReviewPolicyConfig(
                skeptic_verifier_mode="auto",
                skeptic_verifier_model="verifier-b",
            ),
        )
        orch_dirty.execute_review(
            run_id="run-sk-dirty",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=sandbox.get_diff(wt, base_sha),
            changed_files=["app/calc.py", "app/untracked_note.py"],
            include_working_tree=True,
        )
        sk_dirty = runner_dirty.calls[1]
        assert sk_dirty.include_working_tree is True
        assert sk_dirty.untracked_files == ["app/untracked_note.py"]
        sk_dirty_prompt = build_review_prompt(sk_dirty, allow_shell_inspection=True)
        assert "Dirty working-tree review" in sk_dirty_prompt
        assert "app/untracked_note.py" in sk_dirty_prompt
    finally:
        sandbox.cleanup_worktree(wt)


def test_workflow_runner_declared_incomplete_trips_gate3_fail_closed(temp_repo: Path) -> None:
    cfg = load_config(temp_repo).model_copy(
        update={"review_policy": ReviewPolicyConfig(skeptic_verifier_mode="off")}
    )
    spec = _spec(spec_id="FIX-055", allowed_paths=["app/"])
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec_store.save_spec(spec)

    runner = MockRunner(
        {
            spec.id: MockScenario(
                initial_files={"app/big.py": "VAL = 1\n"},
                review_handler=lambda _req: ReviewResult(
                    summary="Could not inspect app/big.py",
                    findings=[],
                    completion_status=ReviewCompletionStatus.INCOMPLETE,
                    incomplete_reason="Runner declared missing coverage on app/big.py",
                ),
            )
        }
    )

    with RuntimeStore(temp_repo / ".forgecruise" / "state" / "runtime.db") as store:
        sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
        host = LocalGitAdapter(temp_repo, store)
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            host=host,
        )
        run = engine.execute_spec(spec)
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "Runner declared missing coverage" in run.status_reason


def test_cli_cmd_review_dirty_worktree_inspects_uncommitted_and_untracked_files(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib
    import json

    from typer.testing import CliRunner

    cli_mod = importlib.import_module("forgecruise.cli.main")

    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec = _spec(spec_id="FIX-062", allowed_paths=["app/"])
    spec_store.save_spec(spec)

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-062-dirty-cli", "main")
    try:
        (wt / "app" / "service.py").write_text(
            "def greet(name: str) -> str:\n    return f'dirty {name}'\n",
            encoding="utf-8",
        )
        (wt / "app" / "untracked_draft.py").write_text("DRAFT = True\n", encoding="utf-8")

        captured: list[ReviewRequest] = []
        mock_runner = MockRunner(
            {
                spec.id: MockScenario(
                    review_handler=lambda req: (
                        captured.append(req) or ReviewResult(summary="Dirty tree inspected")
                    )
                )
            }
        )
        monkeypatch.setattr(cli_mod, "build_runner", lambda *_a, **_kw: mock_runner)

        res = CliRunner().invoke(
            cli_mod.app,
            [
                "review",
                spec.id,
                "--worktree",
                str(wt),
                "--path",
                str(temp_repo),
                "--runner",
                "mock",
                "--json",
            ],
        )
        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert payload["passed"] is True
        assert len(captured) == 1
        req = captured[0]
        assert req.include_working_tree is True
        assert "app/untracked_draft.py" in req.untracked_files
        assert "app/service.py" in [e.path for e in req.diff_manifest]
        prompt = build_review_prompt(req, allow_shell_inspection=True)
        assert "Dirty working-tree review" in prompt
        assert "app/untracked_draft.py" in prompt
    finally:
        sandbox.cleanup_worktree(wt)


def test_malformed_incomplete_reason_and_toolless_dirty_patch_safety(
    tmp_path: Path,
) -> None:
    from forgecruise.runners._protocol import (
        RunnerExecutionError,
        parse_review_verdict,
        write_toolless_review_patch,
    )

    with pytest.raises(RunnerExecutionError, match="incomplete_reason"):
        parse_review_verdict(
            '{"summary": "ok", "findings": [], "incomplete_reason": ["unreadable"]}',
            run_id="r1",
            round_num=0,
        )
    with pytest.raises(RunnerExecutionError, match="coverage_complete"):
        parse_review_verdict(
            '{"summary": "ok", "findings": [], "coverage_complete": null}',
            run_id="r1",
            round_num=0,
        )
    with pytest.raises(RunnerExecutionError, match="incomplete"):
        parse_review_verdict(
            '{"summary": "ok", "findings": [], "incomplete": null}',
            run_id="r1",
            round_num=0,
        )

    wt = tmp_path / "wt"
    (wt / "app").mkdir(parents=True)
    (wt / "app" / "new_file.py").write_text("VALUE = 42\n", encoding="utf-8")
    spec = _spec(spec_id="FIX-063", allowed_paths=["app/"])

    req_ok = ReviewRequest(
        run_id="r1",
        spec=spec,
        worktree_path=wt,
        base_sha="a" * 40,
        head_sha="b" * 40,
        round_num=0,
        diff_text="",
        changed_files=["app/new_file.py"],
        include_working_tree=True,
        untracked_files=["app/new_file.py"],
    )
    patch_path, incomplete = write_toolless_review_patch(req_ok)
    assert incomplete is None
    assert patch_path is not None
    try:
        text = patch_path.read_text(encoding="utf-8")
        assert "+++ b/app/new_file.py" in text
        assert "+VALUE = 42" in text
    finally:
        patch_path.unlink()

    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET_HOST_DATA\n", encoding="utf-8")
    (wt / "app" / "escape_link.py").symlink_to(outside)
    req_bad = req_ok.model_copy(update={"untracked_files": ["app/escape_link.py"]})
    patch_bad, incomplete_bad = write_toolless_review_patch(req_bad)
    assert patch_bad is None
    assert incomplete_bad is not None
    assert "symlink" in incomplete_bad.lower()


def test_cli_cmd_review_rejects_unsafe_symlink_and_pins_base_ref(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib
    import json

    from typer.testing import CliRunner

    cli_mod = importlib.import_module("forgecruise.cli.main")

    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec = _spec(spec_id="FIX-064", allowed_paths=["app/"])
    spec_store.save_spec(spec)

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-064-pin-and-symlink", "main")
    try:
        # 1. Mutable --base-sha ref ("main") must be resolved to full 40-char commit OID
        (wt / "app" / "service.py").write_text(
            "def greet(name: str) -> str:\n    return f'pinned {name}'\n",
            encoding="utf-8",
        )
        captured: list[ReviewRequest] = []
        mock_runner = MockRunner(
            {
                spec.id: MockScenario(
                    review_handler=lambda req: captured.append(req) or ReviewResult(summary="Clean")
                )
            }
        )
        monkeypatch.setattr(cli_mod, "build_runner", lambda *_a, **_kw: mock_runner)

        res_ok = CliRunner().invoke(
            cli_mod.app,
            [
                "review",
                spec.id,
                "--worktree",
                str(wt),
                "--base-sha",
                "main",
                "--path",
                str(temp_repo),
                "--runner",
                "mock",
                "--json",
            ],
        )
        assert res_ok.exit_code == 0, res_ok.output
        assert len(captured) == 1
        assert len(captured[0].base_sha) == 40
        assert captured[0].base_sha != "main"

        # 2. Escaping untracked symlink must fail closed BEFORE reviewer dispatch
        outside = tmp_path / "host_secret.txt"
        outside.write_text("TOP_SECRET\n", encoding="utf-8")
        (wt / "app" / "escape.py").symlink_to(outside)
        captured.clear()
        res_bad = CliRunner().invoke(
            cli_mod.app,
            [
                "review",
                spec.id,
                "--worktree",
                str(wt),
                "--path",
                str(temp_repo),
                "--runner",
                "mock",
                "--json",
            ],
        )
        assert res_bad.exit_code == 1
        assert len(captured) == 0
        assert json.loads(res_bad.stdout)["ok"] is False
    finally:
        sandbox.cleanup_worktree(wt)


def test_committed_review_never_auto_switches_to_dirty_tree(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec = _spec(spec_id="FIX-065", allowed_paths=["app/"])
    spec_store.save_spec(spec)

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-065-no-auto-dirty", "main")
    try:
        (wt / "app" / "service.py").write_text(
            "def greet(name: str) -> str:\n    return f'committed {name}'\n",
            encoding="utf-8",
        )
        head_sha = sandbox.commit_all(wt, "feat: committed change")
        # Introduce uncommitted edit on disk after commit
        (wt / "app" / "service.py").write_text(
            "def greet(name: str) -> str:\n    return f'uncommitted mask {name}'\n",
            encoding="utf-8",
        )
        captured: list[ReviewRequest] = []
        orchestrator = ReviewOrchestrator(
            sandbox=sandbox,
            runner=MockRunner(
                {
                    spec.id: MockScenario(
                        review_handler=lambda req: (
                            captured.append(req) or ReviewResult(summary="Committed only")
                        )
                    )
                }
            ),
        )
        orchestrator.execute_review(
            run_id="run-no-auto-dirty",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text="",
            changed_files=["app/service.py"],
        )
        assert len(captured) == 1
        assert captured[0].include_working_tree is False
        assert captured[0].untracked_files == []
    finally:
        sandbox.cleanup_worktree(wt)
