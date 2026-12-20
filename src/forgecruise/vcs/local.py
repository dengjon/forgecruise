"""Offline Git hosting with atomic head/base checks and durable fault injection."""

from __future__ import annotations

from pathlib import Path

from forgecruise.models import (
    Candidate,
    CapabilityStatus,
    MergeIntent,
    MergeTier,
    Project,
    Run,
    VCSApproval,
    VCSCapabilities,
    VCSCheck,
    VCSSnapshot,
)
from forgecruise.ports import EnqueueResult, LookupResult, PublishCandidateResult

from .common import (
    AUTO,
    MANUAL,
    Sidecar,
    ci_pending,
    fetch,
    fingerprint,
    git,
    oid,
    permits,
    ref,
    stage,
)


class LocalBareGitAdapter(Sidecar):
    provider_name = "local-bare"

    def __init__(self, state_dir, *, strict_protection=None, webhook_secret=""):
        super().__init__(state_dir, webhook_secret=webhook_secret)
        if strict_protection is not None:
            self.set_strict_protection(strict_protection)
        self.next_enqueue_mode = "confirmed"
        self.crash_after_publish = False

    def _setting(name, default):  # noqa: N805
        def read(self):
            with self.db() as db:
                value = self.get(db, name)
                return default if value is None else value

        def write(self, value):
            with self.db() as db:
                self.put(db, name, value)

        return property(read, write)

    strict_protection = _setting("strict", True)
    approval_dismissed = _setting("dismissed", False)
    required_check_pending = _setting("pending", False)
    check_issuer = _setting("issuer", "local-ci")
    queue_changed = _setting("queue_changed", False)

    def set_strict_protection(self, enabled: bool):
        self.strict_protection = enabled

    def capabilities(self, project: Project, target_branch: str) -> VCSCapabilities:
        strict = self.strict_protection
        status = CapabilityStatus.SUPPORTED if strict else CapabilityStatus.UNSUPPORTED
        return VCSCapabilities(
            provider=self.provider_name,
            repository_id=project.project_id,
            instance_version=git(self.root, "--version"),
            required_checks_enforced=status,
            require_up_to_date=status,
            merge_tier=AUTO if strict else MANUAL,
            evidence=f"branch={target_branch} strict={strict} atomic update-ref with source verify",
        )

    def _target(self, db, project, branch):
        repo = self.relay(project)
        key = f"seed:{project.project_id}:{branch}"
        target = ref(branch)
        if not self.get(db, key):
            fetch(repo, str(Path(project.repo_path).resolve()), f"{target}:{target}")
            self.put(db, key, True)
        return git(repo, "rev-parse", "--verify", target)

    def push_target_branch(self, project, target_branch, new_sha):
        with self.db() as db:
            old = self._target(db, project, target_branch)
            repo = self.relay(project)
            fetch(repo, str(Path(project.repo_path).resolve()), oid(new_sha))
            git(repo, "update-ref", ref(target_branch), new_sha, old)
            return new_sha

    def _publication(self, db, project, candidate, key):
        change = self.get(db, "published:" + fingerprint(project.project_id + ":" + key))
        if not change:
            return None
        record = self.get(db, change)
        if (record["head"], record["base"], record["run"]) != (
            candidate.head_sha,
            candidate.base_sha,
            candidate.run_id,
        ):
            raise OSError("Publication key reused with different candidate")
        return PublishCandidateResult(
            change, record["branch"], record["head"], record["base"], record["tree"]
        )

    def lookup_publication(self, project, candidate, key):
        with self.db() as db:
            return self._publication(db, project, candidate, key)

    def publish_candidate(
        self,
        *,
        idempotency_key: str,
        project: Project,
        run: Run,
        candidate: Candidate,
        patch_bytes: bytes,
    ) -> PublishCandidateResult:
        key = fingerprint(project.project_id + ":" + idempotency_key)
        with self.db() as db:
            previous = self._publication(db, project, candidate, idempotency_key)
            if previous:
                return previous
            if self._target(db, project, run.target_branch) != candidate.base_sha:
                raise OSError("Target moved before publication")
            repo = self.relay(project)
            stage(repo, project, run, candidate, patch_bytes)
            branch = f"forgecruise/{key}"
            if run.target_branch == branch:
                raise OSError("Candidate cannot be target")
            existing = git(repo, "for-each-ref", "--format=%(objectname)", ref(branch))
            if existing != candidate.head_sha:
                git(repo, "update-ref", ref(branch), candidate.head_sha, "")
            number = (self.get(db, "counter") or 0) + 1
            change = f"PR-{number}"
            self.put(db, "counter", number)
            self.put(db, "published:" + key, change)
            self.put(
                db,
                change,
                dict(
                    project=project.project_id,
                    run=run.run_id,
                    head=candidate.head_sha,
                    target=run.target_branch,
                    base=candidate.base_sha,
                    tree=candidate.local_merge_tree_sha,
                    branch=branch,
                    solo=run.solo_mode and run.is_production_branch,
                ),
            )
        if self.crash_after_publish:
            self.crash_after_publish = False
            raise OSError("Injected disconnect after publication")
        return self.lookup_publication(project, candidate, idempotency_key)

    def publish_summary(self, *, project: Project, change_id: str, summary_markdown: str) -> bool:
        with self.db() as db:
            record = self.get(db, change_id)
            if not record or record["project"] != project.project_id:
                return False
            record["summary"] = summary_markdown
            self.put(db, change_id, record)
        return True

    def _snapshot(self, db, project, target, change):
        base = self._target(db, project, target)
        if not change:
            return VCSSnapshot(
                change_id="", branch_name="", head_sha="", target_branch=target, base_sha=base
            )
        record = self.get(db, change)
        if not record or record["project"] != project.project_id or record["target"] != target:
            raise OSError("Unknown change or target")
        repo = self.relay(project)
        head = git(repo, "rev-parse", "--verify", ref(record["branch"]))
        merged = (
            record["head"]
            in git(repo, "rev-list", "--first-parent", base, "^" + record["base"]).splitlines()
        )
        issuer = self.get(db, "issuer") or "local-ci"
        return VCSSnapshot(
            change_id=change,
            branch_name=record["branch"],
            head_sha=head,
            target_branch=target,
            base_sha=base,
            remote_merge_tree_sha=git(repo, "rev-parse", head + "^{tree}"),
            merged=merged,
            merge_commit_sha=record["head"] if merged else None,
            mergeable=(
                base == record["base"]
                and head == record["head"]
                and not self.get(db, "queue_changed")
            ),
            approvals=[
                VCSApproval(
                    reviewer="local-reviewer",
                    commit_sha=record["head"],
                    state="dismissed" if self.get(db, "dismissed") else "approved",
                )
            ],
            checks=[
                VCSCheck(
                    name="ci/verify",
                    issuer=issuer,
                    commit_sha=record["head"],
                    status="pending"
                    if self.get(db, "pending") or issuer != "local-ci"
                    else "passed",
                )
            ],
            raw={"summary": record.get("summary"), "solo": record["solo"]},
        )

    def read_snapshot(
        self, project: Project, target_branch: str, change_id: str | None = None
    ) -> VCSSnapshot:
        with self.db() as db:
            return self._snapshot(db, project, target_branch, change_id)

    def _advance(self, project, intent, snapshot):
        git(
            self.relay(project),
            "update-ref",
            "--stdin",
            data=(
                f"verify {ref(snapshot.branch_name)} {intent.expected_head_sha}\n"
                f"update {ref(intent.target_branch)} {intent.expected_head_sha} "
                f"{intent.expected_base_sha}\n"
            ),
        )

    def enqueue(
        self, *, idempotency_key: str, project: Project, intent: MergeIntent, merge_tier: MergeTier
    ) -> EnqueueResult:
        with self.db() as db:
            previous = self.get(db, "merge:" + idempotency_key)
            if previous:
                return EnqueueResult(**previous)
            snap = self._snapshot(db, project, intent.target_branch, intent.change_id)
            if ci_pending(intent, snap):
                return EnqueueResult(
                    "rejected", reason="Checks pending before enqueue", deferred_ci=True
                )
            mode, self.next_enqueue_mode = self.next_enqueue_mode, "confirmed"
            if (
                not permits(intent, snap, idempotency_key, merge_tier)
                or self.get(db, "strict") is False
                or snap.raw["solo"]
                or mode == "rejected"
            ):
                result = EnqueueResult("rejected", reason="Protection or snapshot changed")
            elif mode in ("pending_202", "unknown"):
                result = EnqueueResult(mode, intent.intent_id)
            else:
                self._advance(project, intent, snap)
                result = (
                    EnqueueResult("unknown", intent.intent_id)
                    if mode == "crash_after_merge"
                    else EnqueueResult(
                        "confirmed", intent.intent_id, snap.head_sha, snap.remote_merge_tree_sha
                    )
                )
            self.put(db, "merge:" + idempotency_key, vars(result))
            return result

    def complete_async_merge(self, *, project: Project, intent: MergeIntent) -> None:
        """Simulate native approval of a queued or guided fast-forward."""
        with self.db() as db:
            previous = self.get(db, "merge:" + intent.idempotency_key)
            snap = self._snapshot(db, project, intent.target_branch, intent.change_id)
            if intent.merge_tier == AUTO and (
                not previous
                or previous["status"] != "pending_202"
                or self.get(db, "strict") is False
                or not permits(intent, snap, intent.idempotency_key, AUTO)
            ):
                raise OSError("No eligible pending merge")
            self._advance(project, intent, snap)

    def lookup(self, *, project: Project, intent: MergeIntent) -> LookupResult:
        with self.db() as db:
            snap = self._snapshot(db, project, intent.target_branch, intent.change_id)
            previous = self.get(db, "merge:" + intent.idempotency_key) or {}
            if snap.merged and snap.merge_commit_sha == intent.expected_head_sha:
                tree = git(self.relay(project), "rev-parse", snap.merge_commit_sha + "^{tree}")
                return LookupResult(
                    "merged", intent.intent_id, snap.merge_commit_sha, tree, snap.base_sha
                )
            status = {
                "pending_202": "pending",
                "rejected": "not_executed",
                "cancelled": "not_executed",
            }.get(previous.get("status"), "unknown")
            if not previous:
                status = "pending" if intent.merge_tier == MANUAL else "not_executed"
            return LookupResult(status, intent.intent_id, current_base_sha=snap.base_sha)

    def cancel(self, *, project: Project, intent: MergeIntent) -> bool:
        with self.db() as db:
            key = "merge:" + intent.idempotency_key
            previous = self.get(db, key)
            if (
                not previous
                or previous["status"] != "pending_202"
                or self._snapshot(db, project, intent.target_branch, intent.change_id).merged
            ):
                return False
            self.put(db, key, vars(EnqueueResult("rejected", reason="Cancelled")))
            return True
