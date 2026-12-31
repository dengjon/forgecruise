"""Opt-in exploratory research SPIKE governance commands (`research`)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import (
    UTC,
    datetime,
)
from typing import (
    Annotated,
    Any,
)

import typer
from rich.markup import escape as rich_escape

from forgecruise.cli._common import (
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    TargetRepoOpt,
    _emit_json,
    _fail,
    _load_workspace,
    _poll_intent_until_settled,
    _require_daemon_lock_holder,
    _resource_lock,
    console,
)
from forgecruise.config import (
    ConfigError,
    WorkspaceContext,
    authorize_control_actor,
    resolve_research_docs_paths,
)
from forgecruise.factory import (
    build_engine,
    build_research_paths,
    build_sandbox,
)
from forgecruise.models import (
    ControlIntentKind,
    ControlIntentStatus,
    SpecKind,
)
from forgecruise.projections import (
    open_readonly_runtime_store,
    redact_research_text,
    redact_text,
)
from forgecruise.scheduler import ProcessFileLock
from forgecruise.specs import (
    SpecNotFoundError,
    SpecValidationError,
)
from forgecruise.store import RuntimeStore


def _resolve_cli_research_docs(ctx: WorkspaceContext) -> Any:
    paths = build_research_paths(ctx)
    if paths is not None:
        return paths
    docs = resolve_research_docs_paths(ctx)
    from forgecruise.research.closeout import ResearchDocsContext

    return ResearchDocsContext(
        specs_root=ctx.specs_root,
        state_dir=ctx.state_dir,
        experiments_docs_dir=docs.experiments_dir,
        adr_docs_dir=docs.adr_dir,
        lessons_dir=ctx.lessons_dir,
    )


def cmd_research_policy_sha(
    backend: Annotated[
        str,
        typer.Argument(help="Research backend name from `research_policy.allowed_backends`."),
    ],
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Compute trusted `policy_sha` for `<backend>` from tracked policy + local binding."""
    from forgecruise.research.models import compute_research_policy_sha

    ctx, _spec_store, _lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        policy_sha = compute_research_policy_sha(
            backend=backend,
            policy=ctx.config.research_policy,
        )
    except (ValueError, TypeError, ConfigError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    payload = {
        "project_id": ctx.project_id or ctx.config.project_name,
        "backend": backend.strip(),
        "policy_sha": policy_sha,
        "enabled": ctx.config.research_policy.enabled,
        "allowed": backend.strip() in ctx.config.research_policy.allowed_backends,
        "has_binding": backend.strip() in ctx.config.research_policy.backend_bindings,
    }
    if json_mode:
        _emit_json(payload)
    else:
        console.print(
            f"[bold]{rich_escape(str(payload['backend']))}[/bold] policy_sha: "
            f"[green]{rich_escape(policy_sha)}[/green]"
        )


def cmd_research_show(
    spec_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Show read-only research attempt, verdict, budget, and decision telemetry for `spec_id`."""
    from forgecruise.research.closeout import show_research_status

    ctx, spec_store, _lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    proj_id = ctx.project_id or ctx.config.project_name
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        if store_res.store is None:
            try:
                spec = spec_store.get_spec(spec_id)
            except (SpecNotFoundError, SpecValidationError) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return
            data: dict[str, Any] = {
                "project_id": proj_id,
                "spec_id": spec.id,
                "title": redact_text(spec.title),
                "status": spec.status.value,
                "archived": spec.archived,
                "has_research_contract": spec.research is not None,
                "run_phase": None,
                "needs_human_gate": None,
                "attempt": None,
                "attempts_count": 0,
                "trials_count": 0,
                "budget": None,
                "decisions": [],
                "outbox": [],
            }
        else:
            try:
                data = show_research_status(
                    store=store_res.store,
                    spec_store=spec_store,
                    config=ctx.config,
                    project_id=proj_id,
                    spec_id=spec_id,
                )
            except (
                SpecNotFoundError,
                SpecValidationError,
                ValueError,
                ConfigError,
                sqlite3.Error,
                OSError,
            ) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    if json_mode:
        _emit_json(data)
    else:
        att = data.get("attempt")
        console.print(
            f"[bold]{rich_escape(str(data['spec_id']))}[/bold] — "
            f"{rich_escape(str(data['title']))} (status={rich_escape(str(data['status']))}, "
            f"run_phase={rich_escape(str(data.get('run_phase') or '-'))})"
        )
        if att:
            console.print(
                f"  Attempt: {rich_escape(str(att['attempt_id']))} "
                f"(epoch={att['epoch']}, substate={rich_escape(str(att['substate']))}, "
                f"rev={att['active_revision']})"
            )
            if att.get("admissible_actions"):
                console.print(
                    f"  Admissible actions: {rich_escape(', '.join(att['admissible_actions']))}"
                )


def cmd_research_preview(
    spec_id: str,
    action: Annotated[
        str,
        typer.Option(
            "--action",
            help="Synthesis decision action: promote, rewrite, drop, or defer.",
        ),
    ],
    to: Annotated[
        SpecKind | None,
        typer.Option(
            "--to",
            help="Follow-up Spec kind when `--action promote` (feat, fix, perf, refactor) "
            "or `--action rewrite` (feat, fix, perf, refactor, spike).",
        ),
    ] = None,
    reason: Annotated[
        str,
        typer.Option("--reason", help="Operator rationale bound into `decision_sha`."),
    ] = "",
    adr: Annotated[
        bool,
        typer.Option(
            "--adr",
            help="Include an optional proposed ADR when `--action promote` or `--action rewrite`.",
        ),
    ] = False,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Strictly non-mutating preview computing rendered files, reserved IDs, and `decision_sha`."""
    from forgecruise.research.closeout import ResearchCloseoutError, preview_research_decision

    ctx, spec_store, _lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    proj_id = ctx.project_id or ctx.config.project_name
    try:
        docs = _resolve_cli_research_docs(ctx)
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    store_res = open_readonly_runtime_store(ctx.runtime_db)
    if store_res.store is None:
        _fail(
            f"Runtime database unavailable for {spec_id.strip().upper()}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    try:
        preview_sandbox = build_sandbox(ctx) if action.strip().upper() == "PROMOTE" else None
        preview = preview_research_decision(
            store=store_res.store,
            spec_store=spec_store,
            config=ctx.config,
            docs=docs,
            sandbox=preview_sandbox,
            project_id=proj_id,
            spec_id=spec_id,
            action=action,
            target_kind=to,
            reason=reason,
            include_adr=adr,
        )
    except (
        ResearchCloseoutError,
        SpecNotFoundError,
        SpecValidationError,
        ValueError,
        ConfigError,
    ) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return
    finally:
        store_res.store.close()

    if json_mode:
        _emit_json(preview.to_dict())
    else:
        console.print(
            f"[bold]Preview {rich_escape(preview.action)}[/bold] for "
            f"[bold]{rich_escape(preview.spec_id)}[/bold] "
            f"(attempt={rich_escape(preview.attempt_id)}, rev={preview.active_revision})"
        )
        console.print(f"  decision_sha: [green]{rich_escape(preview.decision_sha)}[/green]")
        if preview.reserved_spec_id:
            console.print(f"  reserved_spec_id: {rich_escape(preview.reserved_spec_id)}")
        if preview.reserved_lesson_id:
            console.print(f"  reserved_lesson_id: {rich_escape(preview.reserved_lesson_id)}")
        for target_path, digest in preview.rendered_digests.items():
            console.print(f"  file: {rich_escape(target_path)} ({rich_escape(digest[:12])})")


def _replay_research_intent(
    ctx: WorkspaceContext,
    kind: ControlIntentKind,
    spec_id: str,
    request_id: str | None,
    wait: float,
    json_mode: bool,
) -> bool:
    """Resolve a retry before recapturing an attempt or rendering another decision."""
    if request_id is None:
        return False
    try:
        with RuntimeStore.for_inspection(ctx.runtime_db) as store:
            prior = store.get_intent_by_request_id(kind, spec_id, request_id)
            if prior is None:
                return False
            if wait and prior.status == ControlIntentStatus.PENDING:
                prior, _ = _poll_intent_until_settled(store, prior, wait)
    except (ValueError, sqlite3.Error, OSError) as exc:
        _fail(str(exc), json_mode=json_mode)
        return True
    failed = prior.status == ControlIntentStatus.FAILED
    if json_mode:
        result: dict[str, Any] = {
            "ok": not failed,
            "replayed": True,
            "spec_id": spec_id,
            "intent_id": prior.id,
            "kind": kind.value,
            "status": prior.status.value,
            "accepted": not failed,
            "completed": prior.status == ControlIntentStatus.APPLIED,
        }
        for key in ("attempt_id", "epoch", "action", "decision_sha"):
            if key in prior.payload:
                result[key] = prior.payload[key]
        if failed:
            result["error"] = redact_text(prior.error or "Research intent failed.")
        _emit_json(result)
    elif failed:
        _fail(prior.error or "Research intent failed.", json_mode=False)
    else:
        console.print(f"Replayed {kind.value} intent #{prior.id} ({prior.status.value}).")
    if failed:
        raise typer.Exit(code=1)
    return True


@contextmanager
def _direct_research_request(
    ctx: WorkspaceContext,
    store: RuntimeStore,
    *,
    kind: ControlIntentKind,
    spec_id: str,
    payload: dict[str, Any],
    actor: str | None,
    request_id: str | None,
    json_mode: bool,
) -> Iterator[None]:
    """Persist the pinned request before effects, leaving interrupted requests pending."""
    from forgecruise.research.closeout import ResearchCloseoutError

    if request_id is None:
        yield
        return
    with _resource_lock(
        ctx.state_dir / "intents.lock", mode="control", scope="intents", json_mode=json_mode
    ):
        # A late daemon client could have enqueued between lookup and acquiring intents.lock.
        if _replay_research_intent(ctx, kind, spec_id, request_id, 0, json_mode):
            raise typer.Exit()
        intent = store.enqueue_intent(
            kind=kind,
            spec_id=spec_id,
            project_id=ctx.project_id or ctx.config.project_name,
            payload=payload,
            actor=actor,
            request_id=request_id,
        )
    try:
        yield
    except (
        ResearchCloseoutError,
        SpecNotFoundError,
        SpecValidationError,
        ValueError,
        ConfigError,
    ) as exc:
        store.complete_intent(
            intent.id, status=ControlIntentStatus.FAILED, error=redact_research_text(str(exc))
        )
        raise
    else:
        store.complete_intent(intent.id, status=ControlIntentStatus.APPLIED)


def cmd_research_cancel(
    spec_id: str,
    attempt: Annotated[
        str | None,
        typer.Option("--attempt", help="Optional attempt_id pin (defaults to current attempt)."),
    ] = None,
    epoch: Annotated[
        int | None,
        typer.Option("--epoch", min=1, help="Optional epoch pin (defaults to current epoch)."),
    ] = None,
    reason: Annotated[
        str,
        typer.Option("--reason", help="Optional operator cancellation reason."),
    ] = "",
    actor: Annotated[
        str | None,
        typer.Option("--actor", help="Operator identity checked against `research_operators`."),
    ] = None,
    request_id: Annotated[
        str | None,
        typer.Option("--request-id", help="Optional caller idempotency key."),
    ] = None,
    wait: Annotated[
        float,
        typer.Option("--wait", min=0.0, max=120.0, help="Seconds to poll when daemon-queued."),
    ] = 0.0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Confirm cancellation of a research attempt bound to `(attempt_id, epoch)`."""
    from forgecruise.research.closeout import ResearchCloseoutError

    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    proj_id = ctx.project_id or ctx.config.project_name
    norm_id = spec_id.strip().upper()
    try:
        authorized_actor = authorize_control_actor(
            ctx.config, ControlIntentKind.RESEARCH_CANCEL, actor
        )
    except ValueError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    lock_path = ctx.state_dir / "orchestrator.lock"
    scope = f"project:{proj_id}"
    with ProcessFileLock(lock_path, mode="control", skip_if_locked=True, scope=scope) as lock:
        if lock.skipped and not _require_daemon_lock_holder(
            lock_path,
            lock,
            action_label=f"research cancel {norm_id}",
            scope=scope,
            json_mode=json_mode,
        ):
            return

        if _replay_research_intent(
            ctx,
            ControlIntentKind.RESEARCH_CANCEL,
            norm_id,
            request_id,
            wait if lock.skipped else 0,
            json_mode,
        ):
            return
        if not lock.skipped:
            try:
                with RuntimeStore(ctx.runtime_db) as store:
                    engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                    if request_id is not None:
                        current = store.get_latest_research_attempt(norm_id, project_id=proj_id)
                        if current is None:
                            raise ResearchCloseoutError(
                                f"Spec {norm_id} has no research attempt to cancel."
                            )
                        attempt = attempt.strip() if attempt is not None else current.attempt_id
                        epoch = epoch if epoch is not None else current.epoch
                        if (attempt, epoch) != (current.attempt_id, current.epoch):
                            raise ResearchCloseoutError(
                                f"Stale research cancel targeting ({attempt}, epoch={epoch}); "
                                f"current attempt is ({current.attempt_id}, epoch={current.epoch})."
                            )
                    with _direct_research_request(
                        ctx,
                        store,
                        kind=ControlIntentKind.RESEARCH_CANCEL,
                        spec_id=norm_id,
                        payload={"attempt_id": attempt, "epoch": epoch, "reason": reason},
                        actor=authorized_actor,
                        request_id=request_id,
                        json_mode=json_mode,
                    ):
                        result = engine.research_lane.cancel_research_spec(
                            norm_id,
                            attempt_id=attempt,
                            epoch=epoch,
                            actor=authorized_actor,
                            reason=reason,
                        )
            except (
                ResearchCloseoutError,
                SpecNotFoundError,
                SpecValidationError,
                ValueError,
                ConfigError,
                sqlite3.Error,
                OSError,
            ) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return
            if json_mode:
                _emit_json({"ok": True, **result.to_dict()})
            else:
                console.print(
                    f"[yellow]Cancelled research {rich_escape(result.spec_id)}[/yellow] "
                    f"({rich_escape(result.attempt_id)}, epoch={result.epoch}, "
                    f"phase={rich_escape(result.run_phase)})."
                )
            return

        # Capture current `(attempt_id, epoch)` at enqueue so stale cancels never hit replacements!
        captured_attempt_id = attempt.strip() if attempt is not None else None
        captured_epoch = epoch
        try:
            with RuntimeStore.for_inspection(ctx.runtime_db) as inspect_store:
                latest_att = inspect_store.get_latest_research_attempt(norm_id, project_id=proj_id)
                if captured_attempt_id is None:
                    if latest_att is None:
                        _fail(
                            f"Spec {norm_id} has no research attempt to cancel.",
                            json_mode=json_mode,
                            exit_code=1,
                        )
                        return
                    captured_attempt_id = latest_att.attempt_id
                    resolved_att = latest_att
                else:
                    looked_up = inspect_store.get_research_attempt(captured_attempt_id)
                    if (
                        looked_up is None
                        or looked_up.spec_id != norm_id
                        or looked_up.project_id != proj_id
                    ):
                        _fail(
                            f"Research attempt {captured_attempt_id!r} not found for "
                            f"{norm_id} (project={proj_id!r}).",
                            json_mode=json_mode,
                            exit_code=1,
                        )
                        return
                    resolved_att = looked_up
                if captured_epoch is None:
                    captured_epoch = resolved_att.epoch
                elif resolved_att.epoch != captured_epoch:
                    _fail(
                        f"Stale research cancel: attempt {resolved_att.attempt_id!r} has epoch "
                        f"{resolved_att.epoch}, not requested epoch {captured_epoch}.",
                        json_mode=json_mode,
                        exit_code=1,
                    )
                    return
                if latest_att is not None and (
                    latest_att.attempt_id != resolved_att.attempt_id
                    or latest_att.epoch != resolved_att.epoch
                ):
                    _fail(
                        f"Stale research cancel targeting ({resolved_att.attempt_id}, "
                        f"epoch={resolved_att.epoch}); current attempt is "
                        f"({latest_att.attempt_id}, epoch={latest_att.epoch}).",
                        json_mode=json_mode,
                        exit_code=1,
                    )
                    return

            with (
                _resource_lock(
                    ctx.state_dir / "intents.lock",
                    mode="control",
                    scope="intents",
                    json_mode=json_mode,
                ),
                RuntimeStore(ctx.runtime_db) as store,
            ):
                intent = store.enqueue_intent(
                    kind=ControlIntentKind.RESEARCH_CANCEL,
                    spec_id=norm_id,
                    project_id=proj_id,
                    payload={
                        "attempt_id": captured_attempt_id,
                        "epoch": captured_epoch,
                        "reason": reason,
                    },
                    actor=authorized_actor,
                    request_id=request_id,
                    dedupe_key=f"research-cancel:{captured_attempt_id}:{captured_epoch}",
                )
            if wait > 0:
                with RuntimeStore(ctx.runtime_db, read_only=True) as reader:
                    intent, _ = _poll_intent_until_settled(reader, intent, wait)
        except (
            ResearchCloseoutError,
            SpecNotFoundError,
            SpecValidationError,
            ValueError,
            ConfigError,
            sqlite3.Error,
            OSError,
        ) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    if intent.status == ControlIntentStatus.FAILED:
        _fail(
            intent.error or f"Daemon failed to cancel research for {norm_id}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    resp_q: dict[str, Any] = {
        "ok": True,
        "accepted": True,
        "intent_id": intent.id,
        "kind": intent.kind.value,
        "spec_id": intent.spec_id,
        "attempt_id": intent.payload["attempt_id"],
        "epoch": intent.payload["epoch"],
        "status": intent.status.value,
        "completed": intent.status == ControlIntentStatus.APPLIED,
    }
    if json_mode:
        _emit_json(resp_q)
    else:
        console.print(
            f"[cyan]Queued research cancel intent #{intent.id}[/cyan] for "
            f"{rich_escape(norm_id)} ({rich_escape(str(captured_attempt_id))}, "
            f"epoch={captured_epoch}, status={rich_escape(intent.status.value)})."
        )


def cmd_research_decide(
    spec_id: str,
    action: Annotated[
        str,
        typer.Option("--action", help="Synthesis action: promote, rewrite, drop, or defer."),
    ],
    revision: Annotated[
        int,
        typer.Option("--revision", min=0, help="Pinned `active_revision` from `research preview`."),
    ],
    decision_sha: Annotated[
        str,
        typer.Option("--decision-sha", help="Pinned `decision_sha` from `research preview`."),
    ],
    to: Annotated[
        SpecKind | None,
        typer.Option(
            "--to",
            help="Follow-up Spec kind when `--action promote` (feat, fix, perf, refactor) "
            "or `--action rewrite` (feat, fix, perf, refactor, spike).",
        ),
    ] = None,
    reason: Annotated[
        str,
        typer.Option("--reason", help="Operator decision rationale matching preview."),
    ] = "",
    adr: Annotated[
        bool,
        typer.Option(
            "--adr",
            help="Include proposed ADR when `--action promote` or `--action rewrite`.",
        ),
    ] = False,
    actor: Annotated[
        str | None,
        typer.Option("--actor", help="Operator identity checked against `research_deciders`."),
    ] = None,
    request_id: Annotated[
        str | None,
        typer.Option("--request-id", help="Optional caller idempotency key."),
    ] = None,
    wait: Annotated[
        float,
        typer.Option("--wait", min=0.0, max=120.0, help="Seconds to poll when daemon-queued."),
    ] = 0.0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Commit and materialize a pinned research decision (`PROMOTE`, `REWRITE`, `DROP`, `DEFER`)."""
    from forgecruise.research.closeout import ResearchCloseoutError

    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    proj_id = ctx.project_id or ctx.config.project_name
    norm_id = spec_id.strip().upper()
    clean_action = action.strip().upper()
    if clean_action not in {"PROMOTE", "REWRITE", "DROP", "DEFER"}:
        _fail(
            f"Unsupported research decision action: {action!r}. "
            "Expected promote, rewrite, drop, or defer.",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    if clean_action == "REWRITE" and to is None:
        _fail(
            "Action 'REWRITE' requires `--to <kind>` (e.g. feat, fix, perf, refactor, spike).",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    if clean_action == "PROMOTE":
        if to is None:
            _fail(
                "Action 'PROMOTE' requires `--to <kind>` (feat, fix, perf, or refactor).",
                json_mode=json_mode,
                exit_code=1,
            )
            return
        if to == SpecKind.SPIKE:
            _fail(
                "Invalid --to target kind for PROMOTE: 'spike'; "
                "expected feat, fix, perf, or refactor.",
                json_mode=json_mode,
                exit_code=1,
            )
            return
    if clean_action not in {"REWRITE", "PROMOTE"} and to is not None:
        _fail(
            f"--to is only valid for action 'promote' or 'rewrite', not {clean_action.lower()!r}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    try:
        authorized_actor = authorize_control_actor(
            ctx.config, ControlIntentKind.RESEARCH_DECIDE, actor
        )
    except ValueError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    lock_path = ctx.state_dir / "orchestrator.lock"
    scope = f"project:{proj_id}"
    with ProcessFileLock(lock_path, mode="control", skip_if_locked=True, scope=scope) as lock:
        if lock.skipped and not _require_daemon_lock_holder(
            lock_path,
            lock,
            action_label=f"research decide {norm_id}",
            scope=scope,
            json_mode=json_mode,
        ):
            return

        if _replay_research_intent(
            ctx,
            ControlIntentKind.RESEARCH_DECIDE,
            norm_id,
            request_id,
            wait if lock.skipped else 0,
            json_mode,
        ):
            return
        if not lock.skipped:
            try:
                with RuntimeStore(ctx.runtime_db) as store:
                    engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                    if engine.research_lane.paths is None:
                        engine.research_lane.paths = _resolve_cli_research_docs(ctx)
                    pinned_month = datetime.now(UTC).strftime("%Y-%m")
                    with _direct_research_request(
                        ctx,
                        store,
                        kind=ControlIntentKind.RESEARCH_DECIDE,
                        spec_id=norm_id,
                        payload={
                            "action": clean_action,
                            "revision": revision,
                            "decision_sha": decision_sha.strip().lower(),
                            "target_kind": to.value if to else None,
                            "reason": redact_research_text(reason.strip()),
                            "include_adr": adr,
                            "pinned_date": pinned_month,
                        },
                        actor=authorized_actor,
                        request_id=request_id,
                        json_mode=json_mode,
                    ):
                        res = engine.research_lane.decide(
                            norm_id,
                            action=clean_action,
                            expected_revision=revision,
                            expected_decision_sha=decision_sha,
                            target_kind=to,
                            reason=reason,
                            actor=authorized_actor,
                            include_adr=adr,
                            pinned_date_override=pinned_month,
                        )
            except (
                ResearchCloseoutError,
                SpecNotFoundError,
                SpecValidationError,
                ValueError,
                ConfigError,
                sqlite3.Error,
                OSError,
            ) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return
            if json_mode:
                _emit_json({"ok": True, **res.to_dict()})
            else:
                extra = f" -> created {res.created_spec_id}" if res.created_spec_id else ""
                console.print(
                    f"[green]Applied {rich_escape(res.action)}[/green] for "
                    f"[bold]{rich_escape(res.spec_id)}[/bold] (rev={res.revision}, "
                    f"phase={rich_escape(str(res.run_phase or '-'))}){rich_escape(extra)}."
                )
            return

        clean_sha = decision_sha.strip().lower()
        pinned_date: str | None = None
        try:
            from forgecruise.research.closeout import preview_research_decision

            docs = _resolve_cli_research_docs(ctx)
            with RuntimeStore.for_inspection(ctx.runtime_db) as inspect_store:
                already = next(
                    (
                        d
                        for d in inspect_store.list_research_decisions()
                        if str(d["decision_sha"]) == clean_sha
                    ),
                    None,
                )
                if already is None:
                    preview_sandbox = build_sandbox(ctx) if clean_action == "PROMOTE" else None
                    preview = preview_research_decision(
                        store=inspect_store,
                        spec_store=spec_store,
                        config=ctx.config,
                        docs=docs,
                        sandbox=preview_sandbox,
                        project_id=proj_id,
                        spec_id=norm_id,
                        action=clean_action,
                        target_kind=to,
                        reason=reason,
                        include_adr=adr,
                    )
                    if preview.active_revision != revision:
                        _fail(
                            f"Revision mismatch for {norm_id} ({preview.attempt_id}): "
                            f"expected --revision {revision}, live active_revision is "
                            f"{preview.active_revision}. Re-run `forgecruise research preview`.",
                            json_mode=json_mode,
                            exit_code=1,
                        )
                        return
                    if preview.decision_sha != clean_sha:
                        _fail(
                            f"decision_sha mismatch for {norm_id} ({preview.attempt_id}): "
                            f"expected {clean_sha}, computed {preview.decision_sha}. "
                            "Re-run `forgecruise research preview` with identical options.",
                            json_mode=json_mode,
                            exit_code=1,
                        )
                        return
                    pinned_date = preview.pinned_date

            with (
                _resource_lock(
                    ctx.state_dir / "intents.lock",
                    mode="control",
                    scope="intents",
                    json_mode=json_mode,
                ),
                RuntimeStore(ctx.runtime_db) as store,
            ):
                payload_dict: dict[str, Any] = {
                    "action": clean_action,
                    "revision": revision,
                    "decision_sha": clean_sha,
                    "target_kind": to.value if to else None,
                    "reason": redact_research_text(reason.strip()),
                    "include_adr": adr,
                }
                if pinned_date is not None:
                    payload_dict["pinned_date"] = pinned_date
                intent = store.enqueue_intent(
                    kind=ControlIntentKind.RESEARCH_DECIDE,
                    spec_id=norm_id,
                    project_id=proj_id,
                    payload=payload_dict,
                    actor=authorized_actor,
                    request_id=request_id,
                    dedupe_key=f"research-decide:{clean_sha}",
                )
            if wait > 0:
                with RuntimeStore(ctx.runtime_db, read_only=True) as reader:
                    intent, _ = _poll_intent_until_settled(reader, intent, wait)
        except (
            ResearchCloseoutError,
            SpecNotFoundError,
            SpecValidationError,
            ValueError,
            ConfigError,
            sqlite3.Error,
            OSError,
        ) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    if intent.status == ControlIntentStatus.FAILED:
        _fail(
            intent.error or f"Daemon failed to apply research decision for {norm_id}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    resp_dec: dict[str, Any] = {
        "ok": True,
        "accepted": True,
        "intent_id": intent.id,
        "kind": intent.kind.value,
        "spec_id": intent.spec_id,
        "action": intent.payload["action"],
        "decision_sha": intent.payload["decision_sha"],
        "status": intent.status.value,
        "completed": intent.status == ControlIntentStatus.APPLIED,
    }
    if json_mode:
        _emit_json(resp_dec)
    else:
        console.print(
            f"[cyan]Queued research decide intent #{intent.id}[/cyan] for "
            f"{rich_escape(norm_id)} ({rich_escape(clean_action)}, "
            f"status={rich_escape(intent.status.value)})."
        )


def register_research_commands(research_app: typer.Typer) -> None:
    """Register `research` subcommands (`policy-sha`, `show`, `preview`, `cancel`, `decide`)."""
    research_app.command("policy-sha")(cmd_research_policy_sha)
    research_app.command("show")(cmd_research_show)
    research_app.command("preview")(cmd_research_preview)
    research_app.command("cancel")(cmd_research_cancel)
    research_app.command("decide")(cmd_research_decide)


__all__ = [
    "cmd_research_cancel",
    "cmd_research_decide",
    "cmd_research_policy_sha",
    "cmd_research_preview",
    "cmd_research_show",
    "register_research_commands",
]
