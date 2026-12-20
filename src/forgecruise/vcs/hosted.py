"""Polling-first hosted M6 ports. External writes require explicit project opt-in."""

from __future__ import annotations

import base64
import re
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from forgecruise.canonical import sha256_canonical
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


@dataclass
class Change:
    number: str
    branch: str
    head: str
    target: str
    merged: bool
    commit: str | None
    url: str


def segment(value):
    if not value or value in (".", ".."):
        raise OSError("Invalid path component")
    return quote(value, safe="")


def status(value):
    return (
        "passed"
        if value in ("success", "SUCCESSFUL")
        else "pending"
        if value in ("queued", "pending", "running", "INPROGRESS", None)
        else "failed"
    )


def check(name, issuer, sha, result, required=False):
    return VCSCheck(
        name=name, issuer=str(issuer), commit_sha=sha, status=status(result), required=required
    )


class HostedAdapter(Sidecar):
    site: str
    api: str
    collection: str
    login: str
    search = ""
    comment = "/comments"

    def __init__(
        self,
        state_dir,
        *,
        project_id,
        repository="",
        token="",
        origin="",
        write=False,
        webhook_secret="",
        transport=None,
    ):
        if repository and (
            not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", repository)
            or (self.provider_name != "gitlab" and repository.count("/") != 1)
            or any(s in (".", "..") for s in repository.split("/"))
        ):
            raise ValueError("Invalid VCS repository")
        if origin and (
            self.provider_name != "bitbucket-dc"
            or not re.fullmatch(r"https://[\w.-]+(?::\d+)?", origin)
        ):
            raise ValueError("Unexpected VCS origin")
        self.origin = origin or self.site
        super().__init__(
            state_dir,
            scope=f"{project_id}:{self.origin}/{repository}",
            webhook_secret=webhook_secret,
        )
        self.project_id = project_id
        self.repository = repository
        self.connected = bool(repository and token and self.origin)
        self.write = bool(self.connected and write)
        self._auth = "Bearer " + token
        self._git_auth = (
            "Basic " + base64.b64encode(f"{self.login}:{token}".encode()).decode()
            if self.login
            else self._auth
        )
        self.transport = transport
        self.cache = {}
        self.resume = 0.0
        self.failures = 0

    @property
    def endpoint(self):
        return self.api + self.repository

    @property
    def clone_url(self):
        return f"{self.origin}/{self.repository}.git"

    def _require(self, project, write=False):
        if (
            project.project_id != self.project_id
            or not self.connected
            or (write and not self.write)
        ):
            raise OSError("VCS disconnected or operation disabled for this project")

    def _request(self, path, method="GET", payload=None):
        if not self.connected or (method != "GET" and not self.write):
            raise OSError("VCS operation disabled")
        if time.time() < self.resume:
            raise OSError("Polling paused by quota/backoff")
        headers = {"Authorization": self._auth}
        cached = self.cache.get(path)
        if method == "GET" and cached:
            headers.update(cached[0])
        try:
            with httpx.Client(transport=self.transport, trust_env=False, timeout=15) as client:
                r = client.request(method, self.endpoint + path, headers=headers, json=payload)
        except httpx.HTTPError:
            self._pause()
            raise OSError("Hosted VCS transport error") from None
        h = r.headers
        if r.status_code == 429 or r.status_code >= 500 or "retry-after" in h:
            self._pause(h.get("retry-after", ""))
        elif h.get("x-ratelimit-remaining", "").isdigit() and int(h["x-ratelimit-remaining"]) < 5:
            reset = h.get("x-ratelimit-reset", "")
            self.resume = max(time.time() + 60, float(reset) if reset.isdigit() else 0)
        else:
            self.failures = 0
        if r.status_code == 304 and cached:
            return cached[1]
        if not r.is_success:
            raise OSError(f"Hosted VCS HTTP {r.status_code}")
        # Never interpret truncated reviews, checks or search results as complete.
        if 'rel="next"' in h.get("link", "") or h.get("x-next-page"):
            raise OSError("Incomplete VCS response")
        try:
            body = r.json() if r.content else {}
        except ValueError:
            raise OSError("Invalid VCS response") from None
        if isinstance(body, dict) and (body.get("next") or body.get("isLastPage") is False):
            raise OSError("Incomplete VCS response")
        if method == "GET":
            validators = {
                k: h[v]
                for k, v in (("If-None-Match", "etag"), ("If-Modified-Since", "last-modified"))
                if v in h
            }
            if validators:
                self.cache[path] = (validators, body)
            else:
                self.cache.pop(path, None)
        else:
            self.cache.clear()
        return body

    def _pause(self, retry=""):
        self.failures = min(self.failures + 1, 9)
        self.resume = time.time() + max(2**self.failures, int(retry) if retry.isdigit() else 0)

    def _change_path(self, number):
        if not re.fullmatch("[0-9]+", number):
            raise OSError("Invalid change id")
        return self.collection + "/" + number

    def _pull(self, project, target):
        """Credentials never enter the source repo or any runner worktree."""
        repo = self.relay(project)
        ref(target)
        fetch(repo, self.clone_url, f"+{ref(target)}:refs/forgecruise/baseline", self._git_auth)
        sha = oid(git(repo, "rev-parse", "refs/forgecruise/baseline"))
        fetch(project.repo_path, str(repo), sha)
        return sha

    def _push(self, project, run, candidate, patch, branch):
        repo = self.relay(project)
        stage(repo, project, run, candidate, patch)
        git(
            repo,
            "push",
            "--no-verify",
            f"--force-with-lease={ref(branch)}:",
            "--",
            self.clone_url,
            f"{candidate.head_sha}:{ref(branch)}",
            auth=self._git_auth,
        )

    def _result(self, db, key, record, change):
        if (change.head, change.branch, change.target) != (
            record["head"],
            record["branch"],
            record["target"],
        ):
            raise OSError("Remote publication changed")
        self._change_path(change.number)
        record["number"] = change.number
        self.put(db, key, record)
        self.put(db, "change:" + change.number, record)
        return PublishCandidateResult(change.number, change.branch, change.head, record["base"])

    def lookup_publication(self, project, candidate, key):
        self._require(project)
        with self.db() as db:
            record = self.get(db, "pub:" + key)
        if not record:
            # The adapter records a durable reservation before issuing any write.
            return None
        if (record["head"], record["base"], record["run"]) != (
            candidate.head_sha,
            candidate.base_sha,
            candidate.run_id,
        ):
            raise OSError("Publication key reused")
        if record.get("number"):
            return PublishCandidateResult(
                record["number"], record["branch"], record["head"], record["base"]
            )
        try:
            found = self._request(self.collection + self.search)
            rows = found if isinstance(found, list) else found["values"]
            matches = [self.change(row) for row in rows if row["title"] == record["title"]]
            if len(matches) != 1:
                raise OSError("Publication outcome not established")
            with self.db() as db:
                return self._result(db, "pub:" + key, record, matches[0])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise OSError("Unverifiable publication") from None

    def publish_candidate(
        self,
        *,
        idempotency_key: str,
        project: Project,
        run: Run,
        candidate: Candidate,
        patch_bytes: bytes,
    ) -> PublishCandidateResult:
        self._require(project, True)
        result = self.lookup_publication(project, candidate, idempotency_key)
        if result:
            return result
        branch = "forgecruise/" + fingerprint(project.project_id + ":" + idempotency_key)
        if branch == run.target_branch or self.base(run.target_branch) != candidate.base_sha:
            raise OSError("Invalid target or baseline drift")
        caps, rules = self._capabilities(project, run.target_branch)
        if caps.polling != CapabilityStatus.SUPPORTED:
            raise OSError("Repository identity cannot be verified")
        record = dict(
            rules=rules,
            repository=caps.repository_id,
            head=candidate.head_sha,
            base=candidate.base_sha,
            tree=candidate.local_merge_tree_sha,
            run=run.run_id,
            branch=branch,
            target=run.target_branch,
            title=branch,
            solo=run.solo_mode and run.is_production_branch,
        )
        key = "pub:" + idempotency_key
        with self.db() as db:
            if self.get(db, key):
                raise OSError("Publication already in progress")
            self.put(db, key, record)
        self._push(project, run, candidate, patch_bytes, branch)
        raw = self._request(self.collection, "POST", self.creation(branch, run.target_branch))
        with self.db() as db:
            return self._result(db, key, record, self.change(raw))

    def publish_summary(self, *, project: Project, change_id: str, summary_markdown: str) -> bool:
        self._require(project, True)
        path = self._change_path(change_id)
        if self.provider_name == "github":
            path = "/issues/" + change_id
        self._request(path + self.comment, "POST", self.summary(summary_markdown))
        return True

    def summary(self, text):
        return {"body": text}

    def probe(self, branch, metadata):
        return {}

    def _capabilities(self, project, branch):
        unknown = CapabilityStatus.UNKNOWN
        yes = CapabilityStatus.SUPPORTED
        identity = project.project_id
        rules = {}
        polling = unknown
        try:
            self._require(project)
            meta = self._request("")
            identity = str(meta.get("uuid") or meta["id"])
            polling = yes
            rules = self.probe(branch, meta)
        except (OSError, KeyError, TypeError, AttributeError, ValueError):
            pass
        strict = bool(self.write and rules)
        return VCSCapabilities(
            provider=self.provider_name,
            repository_id=identity,
            instance_version="unknown",
            polling=polling,
            approvals_visibility=yes if rules else unknown,
            conditional_update=yes if rules else unknown,
            required_checks_enforced=yes if rules else unknown,
            require_up_to_date=yes if rules else unknown,
            merge_tier=AUTO if strict else MANUAL,
            evidence=(
                f"branch={branch} write={self.write} strict={strict} rules={rules or 'unverified'}"
            ),
        ), rules

    def capabilities(self, project: Project, target_branch: str) -> VCSCapabilities:
        return self._capabilities(project, target_branch)[0]

    def read_snapshot(
        self, project: Project, target_branch: str, change_id: str | None = None
    ) -> VCSSnapshot:
        self._require(project)
        if not change_id:
            return VCSSnapshot(
                change_id="",
                head_sha="",
                branch_name="",
                target_branch=target_branch,
                base_sha=self._pull(project, target_branch),
            )
        path = self._change_path(change_id)
        raw = self._request(path)
        change = self.change(raw)
        if change.target != target_branch or change.number != change_id:
            raise OSError("Unexpected remote change")
        caps, rules = self._capabilities(project, target_branch)
        try:
            approvals, checks, ready = self.evidence(raw, change, path, rules)
        except (OSError, KeyError, TypeError, AttributeError, ValueError):
            approvals, checks, ready = [], [], False
        return VCSSnapshot(
            change_id=change_id,
            head_sha=oid(change.head),
            branch_name=change.branch,
            target_branch=target_branch,
            base_sha=oid(self.base(target_branch)),
            merged=change.merged,
            merge_commit_sha=change.commit,
            mergeable=ready,
            approvals=approvals,
            checks=checks,
            raw={"url": change.url, "rules": rules, "repository": caps.repository_id},
        )

    def enqueue(
        self, *, idempotency_key: str, project: Project, intent: MergeIntent, merge_tier: MergeTier
    ) -> EnqueueResult:
        if not self.write or merge_tier != AUTO or intent.merge_tier != AUTO:
            return EnqueueResult("rejected", reason="Manual merge required")
        key = "merge:" + idempotency_key
        with self.db() as db:
            previous = self.get(db, key)
            record = self.get(db, "change:" + intent.change_id)
        if previous:
            return EnqueueResult(**previous)
        if (
            not record
            or record["solo"]
            or record["tree"] != intent.expected_merge_tree_sha
            or record["run"] != intent.run_id
            or record["head"] != intent.expected_head_sha
            or record["base"] != intent.expected_base_sha
            or self.capabilities(project, intent.target_branch).merge_tier != AUTO
        ):
            return EnqueueResult("rejected", reason="No verified protection or publication")
        snap = self.read_snapshot(project, intent.target_branch, intent.change_id)
        if ci_pending(intent, snap):
            return EnqueueResult(
                "rejected", reason="Checks pending before enqueue", deferred_ci=True
            )
        if (
            not permits(intent, snap, idempotency_key, merge_tier)
            or not snap.raw["rules"]
            or snap.raw["rules"] != record["rules"]
            or snap.raw["repository"] != record["repository"]
            or snap.branch_name != record["branch"]
        ):
            return EnqueueResult("rejected", reason="Snapshot changed")
        with self.db() as db:
            if self.get(db, key):
                return EnqueueResult("unknown")
            self.put(db, key, vars(EnqueueResult("unknown", intent.change_id)))
        try:
            # Only GitHub currently has an implemented strict branch-protection probe.
            result = self.conditional_merge(intent)
        except (OSError, ValueError, KeyError, TypeError):
            return EnqueueResult("unknown", intent.change_id)
        with self.db() as db:
            self.put(db, key, vars(result))
        return result

    def lookup(self, *, project: Project, intent: MergeIntent) -> LookupResult:
        self._require(project)
        with self.db() as db:
            record = self.get(db, "change:" + intent.change_id)
            sent = self.get(db, "merge:" + intent.idempotency_key)
        if not record:
            return LookupResult("unknown", reason="Missing publication")
        try:
            meta = self._request("")
            if str(meta.get("uuid") or meta["id"]) != record["repository"]:
                return LookupResult("unknown", reason="Repository identity changed")
            raw = self._request(self._change_path(intent.change_id))
            change = self.change(raw)
            if (
                change.head != intent.expected_head_sha
                or change.target != intent.target_branch
                or change.number != intent.change_id
                or change.branch != record["branch"]
                or record["run"] != intent.run_id
            ):
                return LookupResult("unknown", reason="Remote change mismatch")
            if not change.merged:
                if intent.merge_tier == MANUAL:
                    return LookupResult("pending", intent.change_id)
                return LookupResult("unknown" if sent else "not_executed", intent.change_id)
            tip = self._pull(project, intent.target_branch)
            repo = self.relay(project)
            commit = oid(change.commit or change.head)
            git(repo, "merge-base", "--is-ancestor", commit, tip)
            parents = git(repo, "show", "-s", "--format=%P", commit).split()
            if parents not in (
                [intent.expected_base_sha],
                [intent.expected_base_sha, intent.expected_head_sha],
            ):
                return LookupResult("unknown", reason="Unexpected merge ancestry")
            tree = oid(git(repo, "rev-parse", commit + "^{tree}"))
            return LookupResult("merged", intent.change_id, commit, tree, tip)
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            return LookupResult("unknown", reason="Cannot establish remote merge result")

    def cancel(self, *, project: Project, intent: MergeIntent) -> bool:
        # Direct conditional merge is not a cancellable queue operation.
        return False


class GitHubAdapter(HostedAdapter):
    provider_name = "github"
    site = "https://github.com"
    api = "https://api.github.com/repos/"
    collection = "/pulls"
    search = "?state=all&per_page=100"
    login = "x-access-token"

    def creation(self, branch, target):
        return dict(title=branch, head=branch, base=target)

    def change(self, row):
        head = row["head"]
        if head.get("repo", {}).get("full_name", "").lower() != self.repository.lower():
            raise OSError("Unexpected PR source repository")
        return Change(
            str(row["number"]),
            head["ref"],
            head["sha"],
            row["base"]["ref"],
            bool(row.get("merged") or row.get("merged_at")),
            row.get("merge_commit_sha"),
            row.get("html_url", ""),
        )

    def base(self, target):
        return self._request("/branches/" + segment(target))["commit"]["sha"]

    def probe(self, branch, metadata):
        permissions = metadata["permissions"]
        rules = self._request("/branches/" + segment(branch) + "/protection")
        reviews = rules["required_pull_request_reviews"]
        checks = rules["required_status_checks"]
        required = {c["context"]: c["app_id"] for c in checks["checks"]}
        if (
            permissions["push"] is True
            and permissions["admin"] is False
            and rules["enforce_admins"]["enabled"] is True
            and reviews["required_approving_review_count"] > 0
            and reviews["dismiss_stale_reviews"] is True
            and not any(reviews.get("bypass_pull_request_allowances", {}).values())
            and checks["strict"] is True
            and required
            and len(required) == len(checks["checks"])
            and set(required) == set(checks["contexts"])
            and all(app and app > 0 for app in required.values())
        ):
            return {
                "count": reviews["required_approving_review_count"],
                "checks": required,
                "digest": sha256_canonical(rules),
            }
        return {}

    def evidence(self, row, change, path, rules):
        latest = {}
        for review in self._request(path + "/reviews?per_page=100"):
            state = review["state"].lower()
            if state in ("approved", "changes_requested", "dismissed"):
                name = review["user"]["login"]
                latest[name] = VCSApproval(
                    reviewer=name, state=state, commit_sha=review["commit_id"]
                )
        sha = oid(change.head)
        runs = self._request(f"/commits/{sha}/check-runs?per_page=100")
        if len(runs["check_runs"]) != runs["total_count"]:
            raise OSError("Incomplete check runs")
        required = rules.get("checks", {})
        checks = [
            check(
                r["name"],
                r["app"]["id"],
                r["head_sha"],
                r.get("conclusion") if r["status"] == "completed" else "pending",
                r["name"] in required,
            )
            for r in runs["check_runs"]
        ]
        statuses = self._request(f"/commits/{sha}/status?per_page=100")
        if statuses["sha"] != sha or statuses["total_count"] != len(statuses["statuses"]):
            raise OSError("Incomplete commit statuses")
        checks.extend(
            check(s["context"], s["creator"]["login"], sha, s["state"])
            for s in statuses["statuses"]
        )
        ready = bool(
            rules
            and row["state"] == "open"
            and not row["draft"]
            and row["mergeable"] is True
            and row["mergeable_state"] == "clean"
            and len(latest) >= rules["count"]
            and all(
                any(c.required and c.name == name and c.issuer == str(app) for c in checks)
                for name, app in required.items()
            )
            and all(
                c.issuer == str(required[c.name]) and c.required
                for c in checks
                if c.name in required
            )
        )
        return list(latest.values()), checks, ready

    def conditional_merge(self, intent):
        result = self._request(
            self._change_path(intent.change_id) + "/merge",
            "PUT",
            {"sha": intent.expected_head_sha, "merge_method": "merge"},
        )
        # A 2xx response is not a tree receipt. Always verify via lookup.
        return EnqueueResult("queued" if result.get("merged") else "unknown", intent.change_id)


class GitLabAdapter(HostedAdapter):
    provider_name = "gitlab"
    site = "https://gitlab.com"
    api = site + "/api/v4/projects/"
    collection = "/merge_requests"
    comment = "/notes"
    search = "?state=all&per_page=100"
    login = "oauth2"

    @property
    def endpoint(self):
        return self.api + segment(self.repository)

    def creation(self, branch, target):
        return dict(title=branch, source_branch=branch, target_branch=target)

    def base(self, target):
        return self._request("/repository/branches/" + segment(target))["commit"]["id"]

    def change(self, row):
        if row["source_project_id"] != row["target_project_id"]:
            raise OSError("Unexpected MR source")
        return Change(
            str(row["iid"]),
            row["source_branch"],
            row["sha"],
            row["target_branch"],
            row["state"] == "merged",
            row.get("merge_commit_sha") or row.get("squash_commit_sha"),
            row.get("web_url", ""),
        )

    def evidence(self, row, change, path, rules):
        approval = self._request(path + "/approval_state")
        approvals = [
            VCSApproval(
                reviewer=str(rule["name"]),
                state="approved" if rule["approved"] else "dismissed",
                commit_sha=change.head,
            )
            for rule in approval["rules"]
            if rule["approvals_required"]
        ]
        pipeline = row["head_pipeline"]
        checks = [check("pipeline", pipeline["id"], pipeline["sha"], pipeline["status"])]
        return approvals, checks, row["detailed_merge_status"] == "mergeable"


class BitbucketCloudAdapter(HostedAdapter):
    provider_name = "bitbucket-cloud"
    site = "https://bitbucket.org"
    api = "https://api.bitbucket.org/2.0/repositories/"
    collection = "/pullrequests"
    search = "?state=OPEN&state=MERGED&pagelen=50"
    login = "x-token-auth"

    def creation(self, branch, target):
        return dict(
            title=branch,
            source={"branch": {"name": branch}},
            destination={"branch": {"name": target}},
        )

    def summary(self, text):
        return {"content": {"raw": text}}

    def base(self, target):
        return self._request("/refs/branches/" + segment(target))["target"]["hash"]

    def change(self, row):
        source = row["source"]
        if source["repository"]["full_name"].lower() != self.repository.lower():
            raise OSError("Unexpected PR source")
        return Change(
            str(row["id"]),
            source["branch"]["name"],
            source["commit"]["hash"],
            row["destination"]["branch"]["name"],
            row["state"] == "MERGED",
            (row.get("merge_commit") or {}).get("hash"),
            row.get("links", {}).get("html", {}).get("href", ""),
        )

    def evidence(self, row, change, path, rules):
        approvals = [
            VCSApproval(
                reviewer=p["user"]["uuid"],
                commit_sha=change.head,
                state="approved" if p["approved"] else "dismissed",
            )
            for p in row["participants"]
            if p["role"] == "REVIEWER"
        ]
        statuses = self._request(f"/commit/{oid(change.head)}/statuses")
        checks = [check(s["key"], s["type"], change.head, s["state"]) for s in statuses["values"]]
        return approvals, checks, row["state"] == "OPEN"


class BitbucketDCAdapter(HostedAdapter):
    provider_name = "bitbucket-dc"
    site = ""
    collection = "/pull-requests"
    search = "?state=ALL&limit=100"
    login = ""

    @property
    def endpoint(self):
        project, repo = self.repository.split("/")
        return f"{self.origin}/rest/api/1.0/projects/{project}/repos/{repo}"

    @property
    def clone_url(self):
        return f"{self.origin}/scm/{self.repository}.git"

    def creation(self, branch, target):
        project, repo = self.repository.split("/")
        repo_info = dict(project={"key": project}, slug=repo)
        return dict(
            title=branch,
            fromRef=dict(id=ref(branch), repository=repo_info),
            toRef=dict(id=ref(target), repository=repo_info),
        )

    def summary(self, text):
        return {"text": text}

    def base(self, target):
        return self._request("/commits/" + segment(ref(target)))["id"]

    def change(self, row):
        source = row["fromRef"]
        if source["repository"]["id"] != row["toRef"]["repository"]["id"]:
            raise OSError("Unexpected PR source")
        links = row.get("links", {}).get("self") or [{}]
        return Change(
            str(row["id"]),
            source["id"].removeprefix("refs/heads/"),
            source["latestCommit"],
            row["toRef"]["id"].removeprefix("refs/heads/"),
            row["state"] == "MERGED",
            row.get("properties", {}).get("mergeCommit", {}).get("id"),
            links[0].get("href", ""),
        )

    def evidence(self, row, change, path, rules):
        approvals = [
            VCSApproval(
                reviewer=p["user"]["name"],
                commit_sha=p.get("lastReviewedCommit", ""),
                state="approved" if p["approved"] else "dismissed",
            )
            for p in row["reviewers"]
        ]
        builds = self._request(f"/commits/{oid(change.head)}/builds")
        checks = [
            check(s["key"], s.get("parent", s["key"]), change.head, s["state"])
            for s in builds["values"]
        ]
        merge = self._request(path + "/merge")
        return approvals, checks, merge["canMerge"] and not merge["vetoes"]
