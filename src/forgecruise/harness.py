"""M8 operates on signed-off policy choices and replayable domain facts."""

from collections import Counter, defaultdict
from datetime import timedelta
from math import ceil
from statistics import median

from forgecruise.errors import ForbiddenError, GateBlockedError, NotFoundError, ValidationError
from forgecruise.models import ActorRole
from forgecruise.models import ExperimentState as State


def replay(repo, project):
    cursor = 0
    runs = {}
    while batch := repo.list_events(after_seq=cursor, project_id=project, limit=1000):
        for event in batch:
            cursor = event.seq
            rid = event.aggregate
            if event.type == "RevisionApproved":
                runs[rid] = dict(
                    project=event.project,
                    provider=event.data.get("provider", "legacy"),
                    start=event.at,
                    policy=event.data.get("policy", "legacy"),
                    risk=event.data.get("risk", "normal"),
                    end=None,
                    decision=None,
                    merged=False,
                    cancelled=False,
                    repairs=0,
                    actions=0,
                    accepts=0,
                    returns=0,
                    resolutions=0,
                    cancellations=0,
                    tokens=0,
                    wall=0,
                    cost=Counter(),
                    unknown=0,
                    regression=False,
                    reasons=Counter(),
                )
                continue
            if rid not in runs:
                continue
            r = runs[rid]
            if event.type in ("BundleAccepted", "BundleReturned") and not r["decision"]:
                r["decision"] = event.type
            if event.type == "BundleAccepted":
                r["accepts"] += 1
            elif event.type == "BundleReturned":
                r["returns"] += 1
            elif event.type == "ExceptionResolved":
                r["resolutions"] += 1
            elif event.type == "RunCancelDeferred" or (
                event.type == "RunClosed"
                and event.data.get("substate") == "cancelled"
                and not r["cancellations"]
            ):
                r["cancellations"] += 1
            r["actions"] = r["accepts"] + r["returns"] + r["resolutions"] + r["cancellations"]
            if event.type == "UsageRecorded":
                data = event.data
                r["tokens"] += data["tokens"]
                r["wall"] += data["wall_ms"]
                r["repairs"] += data["repairs"]
                r["reasons"][event.cause.split("-")[0]] += data["repairs"]
                if data["cost"] is not None:
                    r["cost"][data["currency"] or "USD"] += data["cost"]
                elif data["tokens"]:
                    r["unknown"] += data["tokens"]
            if (
                event.type == "RegressionConfirmed"
                and r["merged"]
                and event.at - r["end"] <= timedelta(days=7)
            ):
                r["regression"] = True
            if event.type == "RunMerged" or event.data.get("to") in ("Closed", "Merged"):
                r["end"] = event.at
                r["merged"] = event.type == "RunMerged" or event.data.get("to") == "Merged"
                r["cancelled"] = event.data.get("substate", "").startswith("cancelled")
    return list(runs.values())


def summary(rows, now):
    done = [r for r in rows if r["end"] and not r["cancelled"]]
    first = [r["decision"] for r in rows if r["decision"] and not r["cancelled"]]
    durations = sorted(int((r["end"] - r["start"]).total_seconds() * 1000) for r in done)
    observed = [r for r in done if r["merged"] and now - r["end"] >= timedelta(days=7)]
    return dict(
        sample_size=len(done),
        in_progress=sum(not r["end"] for r in rows),
        cancelled=sum(r["cancelled"] for r in rows),
        human_actions=sum(r["actions"] for r in rows),
        acceptances=sum(r.get("accepts", 0) for r in rows),
        repeat_acceptances=sum(max(0, r.get("accepts", 0) - 1) for r in rows),
        returns=sum(r.get("returns", 0) for r in rows),
        exception_decisions=sum(r.get("resolutions", 0) for r in rows),
        cancellation_requests=sum(r.get("cancellations", 0) for r in rows),
        extra_interventions_avg=sum(r["actions"] - int(bool(r.get("accepts"))) for r in done)
        / len(done)
        if done
        else None,
        human_coordination_avg=sum(r["actions"] for r in done) / len(done) if done else None,
        first_pass_acceptance_rate=first.count("BundleAccepted") / len(first) if first else None,
        cycle_time_ms_median=median(durations) if done else None,
        cycle_time_ms_p90=durations[ceil(0.9 * len(done)) - 1] if done else None,
        total_repair_rounds=sum(r["repairs"] for r in rows),
        repair_causes=dict(sum((r["reasons"] for r in rows), Counter())),
        total_tokens=sum(r["tokens"] for r in rows),
        total_wall_ms=sum(r["wall"] for r in rows),
        costs=dict(sum((r["cost"] for r in rows), Counter())),
        unpriced_tokens=sum(r["unknown"] for r in rows),
        observed=len(observed),
        regression_rate=sum(r["regression"] for r in observed) / len(observed)
        if observed
        else None,
    )


def metrics(engine, project):
    rows = replay(engine.repo, project)
    now = engine.clock.now()
    groups = defaultdict(list)
    for r in rows:
        groups[
            (r["project"], r["policy"], (r["end"] or r["start"]).strftime("%G-W%V"), r["risk"])
        ].append(r)
    return {
        **summary(rows, now),
        "groups": [
            dict(project=p, policy=v, week=w, risk=r, **summary(batch, now))
            for (p, v, w, r), batch in groups.items()
        ],
    }


def observe(exp, rows, now):
    rows = [r for r in rows if r.get("provider") not in ("sim-agent", "offline", "legacy")]
    groups = {}
    eligible = True
    for risk in {row["risk"] for row in rows}:
        cohort = [r for r in rows if r["risk"] == risk and r["merged"]]
        before = [
            r for r in cohort if r["policy"] == exp.baseline_policy and r["start"] < exp.updated_at
        ]
        after = [
            r
            for r in cohort
            if r["policy"] == exp.candidate_policy and r["start"] >= exp.updated_at
        ]
        if not after:
            continue
        a, b = summary(before, now), summary(after, now)
        groups[risk] = {"before": a, "after": b}
        if any(r["regression"] for r in after) or (
            len(after) >= 3
            and before
            and b["total_repair_rounds"] / len(after) > a["total_repair_rounds"] / len(before) + 0.5
        ):
            return State.ROLLED_BACK, groups
        eligible = (
            eligible
            and min(a["observed"], b["observed"]) >= 10
            and len(after) == b["observed"]
            and a["human_coordination_avg"] > 0
            and b["human_coordination_avg"] <= 0.8 * a["human_coordination_avg"]
            and b["first_pass_acceptance_rate"] >= a["first_pass_acceptance_rate"]
            and b["regression_rate"] <= a["regression_rate"]
        )
    return (State.COMPLETED if groups and eligible else State.L2_OBSERVING), groups


def change(engine, eid, action, actor, seed=42):
    repo = engine.repo
    exp = repo.get_experiment(eid)
    if not exp:
        raise NotFoundError("Unknown experiment")
    if action == "eval-l1":
        if exp.state != State.APPROVED:
            raise GateBlockedError("Proposal requires approval")
        from forgecruise.l1 import run_l1

        a = run_l1(seed, exp.baseline_policy)
        b = run_l1(seed, exp.candidate_policy)
        passed = (
            a["passed"]
            and b["passed"]
            and b["first_pass_acceptance_rate"] >= a["first_pass_acceptance_rate"]
            and b["total_repair_rounds"] <= a["total_repair_rounds"]
            and b["scenarios"]["normal"]["duration_ms"] < a["scenarios"]["normal"]["duration_ms"]
        )
        next_state = State.L2_OBSERVING if passed else State.L1_FAILED
        patch = {"l1_report": {"baseline": a, "candidate": b, "passed": passed}}
    elif action == "evaluate" and exp.state == State.L2_OBSERVING:
        next_state, report = observe(exp, replay(repo, exp.project_id), engine.clock.now())
        patch = {"l2_report": report}
        if next_state == exp.state and report == exp.l2_report:
            return exp
    elif action == "rollback":
        if actor.role != ActorRole.ADMIN:
            raise ForbiddenError("Administrator required")
        next_state = State.ROLLED_BACK
        patch = {}
    else:
        raise ValidationError("Invalid experiment transition")
    with repo.transaction():
        if exp != repo.get_experiment(eid):
            raise GateBlockedError("Experiment changed during evaluation")
        if exp.state != next_state:
            patch["updated_at"] = engine.clock.now()
        new = exp.model_copy(update={**patch, "state": next_state})
        repo.save_experiment(new)
        engine._emit(
            event_type="PolicyEvaluated",
            project_id=exp.project_id,
            aggregate_id=eid,
            actor=actor.actor_id,
            data={"state": next_state},
        )
        return new
