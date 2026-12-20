"""Shared M6 invariants, Git object transfer, receipts and signed notification hints."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from forgecruise.canonical import sha256_bytes
from forgecruise.models import (
    Candidate,
    MergeIntent,
    MergeTier,
    NormalizedVCSEvent,
    Project,
    Run,
    VCSSnapshot,
)

AUTO = MergeTier.PROTECTED_AUTO_MERGE
MANUAL = MergeTier.GUIDED_MANUAL_MERGE


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def oid(value: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", value):
        raise OSError("Invalid Git object id")
    return value


def ref(name: str) -> str:
    if (
        not name
        or name.startswith("-")
        or name.endswith(".")
        or ".." in name
        or "@{" in name
        or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", name)
        or any(not p or p.startswith(".") or p.endswith(".lock") for p in name.split("/"))
    ):
        raise OSError("Invalid branch name")
    return f"refs/heads/{name}"


def git(repo: Path | str, *args: str, data: str | None = None, auth: str = "") -> str:
    """Only the private bare relay gets a network credential. Never log Git diagnostics."""
    env = dict(
        PATH=os.defpath,
        HOME="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="https" if auth else "file",
        GIT_NO_REPLACE_OBJECTS="1",
    )
    if auth:
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.extraHeader",
            GIT_CONFIG_VALUE_0="Authorization: " + auth,
        )
    try:
        result = subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "http.followRedirects=false",
                "-c",
                "gc.auto=0",
                *args,
            ],
            cwd=repo,
            env=env,
            input=data,
            text=True,
            capture_output=True,
            timeout=90,
        )
    except subprocess.TimeoutExpired:
        raise OSError("Git operation timed out") from None
    if result.returncode:
        raise OSError(f"Git {args[0]} failed ({result.returncode})")
    return result.stdout.strip()


def fetch(repo: str | Path, source: str, revision: str, auth: str = ""):
    git(
        repo,
        "fetch",
        "--no-tags",
        "--no-write-fetch-head",
        "--no-recurse-submodules",
        "--",
        source,
        revision,
        auth=auth,
    )


def stage(repo: Path, project: Project, run: Run, candidate: Candidate, patch: bytes):
    head = oid(candidate.head_sha)
    if (
        not candidate.valid
        or run.project_id != project.project_id
        or run.run_id != candidate.run_id
        or run.revision_id != candidate.revision_id
        or candidate.patch_digest != sha256_bytes(patch)
    ):
        raise OSError("Candidate provenance mismatch")
    fetch(repo, str(Path(project.repo_path).resolve()), head)
    if (
        git(repo, "show", "-s", "--format=%P %T", head)
        != f"{candidate.base_sha} {candidate.local_merge_tree_sha}"
    ):
        raise OSError("Candidate parent or tree differs from verified result")


def ci_pending(intent: MergeIntent, snapshot: VCSSnapshot) -> bool:
    """Handle a check restarting between control-plane polling and adapter preflight."""
    return (
        snapshot.head_sha == intent.expected_head_sha
        and snapshot.base_sha == intent.expected_base_sha
        and not snapshot.merged
        and snapshot.change_id == intent.change_id
        and snapshot.target_branch == intent.target_branch
        and any(
            c.required and c.status == "pending" and c.commit_sha == snapshot.head_sha
            for c in snapshot.checks
        )
    )


def permits(intent: MergeIntent, snapshot: VCSSnapshot, key: str, tier: MergeTier) -> bool:
    checks = [check for check in snapshot.checks if check.required]
    return bool(
        key
        and key == intent.idempotency_key
        and intent.bundle_digest
        and tier == intent.merge_tier == AUTO
        and intent.change_id == snapshot.change_id
        and snapshot.head_sha == intent.expected_head_sha
        and snapshot.base_sha == intent.expected_base_sha
        and snapshot.target_branch == intent.target_branch
        and snapshot.remote_merge_tree_sha in (None, intent.expected_merge_tree_sha)
        and snapshot.mergeable
        and not snapshot.merged
        and snapshot.approvals
        and all(
            a.state == "approved" and a.commit_sha == snapshot.head_sha for a in snapshot.approvals
        )
        and checks
        and all(
            c.status == "passed" and c.commit_sha == snapshot.head_sha and c.issuer for c in checks
        )
    )


class Sidecar:
    """Each transaction is independent of the engine DB, like a remote service."""

    provider_name: str

    def __init__(self, state_dir, *, scope="", webhook_secret=""):
        self.scope = scope
        self.root = Path(state_dir).resolve() / "vcs" / self.provider_name / fingerprint(scope)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._secret = webhook_secret
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS records (key TEXT PRIMARY KEY, value TEXT)")

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.root / "receipts.db", timeout=100)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def get(db, key):
        row = db.execute("SELECT value FROM records WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def put(db, key, value):
        db.execute("INSERT OR REPLACE INTO records VALUES (?, ?)", (key, json.dumps(value)))

    def relay(self, project: Project) -> Path:
        repo = self.root / (fingerprint(project.project_id) + ".git")
        if not (repo / "HEAD").exists():
            fmt = git(project.repo_path, "rev-parse", "--show-object-format")
            if fmt not in ("sha1", "sha256"):
                raise OSError("Unsupported Git object format")
            git(
                self.root,
                "init",
                "--bare",
                "--object-format=" + fmt,
                "--initial-branch",
                project.default_branch,
                "--",
                str(repo),
            )
        return repo

    def normalize(self, raw_event: dict[str, Any]) -> NormalizedVCSEvent:
        """For webhook hints sign the original body, never a re-serialization."""
        body = raw_event["body"]
        delivery = str(raw_event["delivery"])
        if not self._secret or not isinstance(body, bytes) or not delivery:
            raise ValueError("Webhook disabled or invalid envelope")
        expected = "sha256=" + hmac.digest(self._secret.encode(), body, "sha256").hex()
        if not hmac.compare_digest(expected, raw_event.get("signature", "")):
            raise ValueError("Invalid webhook signature")
        event = json.loads(body)
        change = (
            event.get("pull_request")
            or event.get("pullrequest")
            or event.get("pullRequest")
            or event.get("object_attributes")
            or event
        )
        action = str(change.get("action") or event.get("action", ""))
        name = str(
            event.get("eventKey") or event.get("object_kind") or raw_event.get("event", "")
        ).lower()
        repo = event.get("repository") or event.get("project") or {}
        repository = str(
            repo.get("full_name") or repo.get("path_with_namespace") or repo.get("id") or self.scope
        )
        kind = "ChangeUpdated"
        for tokens, normalized in (
            (("merged", "fulfilled"), "MergeObserved"),
            (("review", "approv", "dismiss"), "ReviewChanged"),
            (("queue", "merge_group"), "QueueChanged"),
            (("push", "refs_changed"), "TargetMoved"),
            (("check", "pipeline", "build", "status"), "ChecksChanged"),
        ):
            if any(token in name + action.lower() for token in tokens):
                kind = normalized
                break
        if change.get("merged") or change.get("state") in ("MERGED", "merged"):
            kind = "MergeObserved"
        with self.db() as db:
            for identity in (repository + "/" + delivery, hashlib.sha256(body).hexdigest()):
                key = "delivery:" + identity
                if self.get(db, key):
                    raise ValueError("Duplicate notification")
                self.put(db, key, True)
        return NormalizedVCSEvent(
            kind=kind,
            provider=self.provider_name,
            repository=repository,
            delivery=delivery,
            change=str(change.get("number") or change.get("iid") or change.get("id", "")),
            head=str(
                change.get("head", {}).get("sha")
                or change.get("last_commit", {}).get("id")
                or change.get("fromRef", {}).get("latestCommit")
                or change.get("source", {}).get("commit", {}).get("hash", "")
            ),
            base=str(
                change.get("base", {}).get("sha")
                or change.get("toRef", {}).get("latestCommit")
                or change.get("destination", {}).get("commit", {}).get("hash", "")
            ),
            action=action,
            raw={"event": name},
        )
