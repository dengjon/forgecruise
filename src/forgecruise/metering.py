"""Reserve before execution and settle known usage before advancing the run."""

from forgecruise.budget import BudgetViolation, token_limit, wall_limit
from forgecruise.errors import ForgeCruiseError, LeaseStaleError
from forgecruise.models import AttemptState, ExceptionRootCause, RunState
from forgecruise.state import _new_id


class Metering:
    def _meter_phase(self, run, phase, actor, invoke):
        key = _new_id(phase)
        with self.repo.transaction():
            current = self.repo.get_run(run.run_id)
            if current.lease_epoch != run.lease_epoch or current.state != run.state:
                return current, None
            if self.repo.execute("SELECT 1 FROM outstanding_usage WHERE run_id=?", (run.run_id,)):
                raise LeaseStaleError("Unsettled reservation")
            tokens = token_limit(current)
            wall = wall_limit(current)
            if min(tokens, wall) < 1:
                return self._trip_budget_fuse(
                    current, BudgetViolation("remaining", 1, 0, "No reservable budget"), actor=actor
                )[0], None
            self.repo.execute(
                "INSERT INTO phase_reservations VALUES(?,?,?,?)", (key, run.run_id, tokens, wall)
            )

        self.heartbeat = self.clock.now()
        result = None
        error = None
        try:
            result = invoke(current)
        except (ForgeCruiseError, OSError, ValueError) as exc:
            error = exc
        report = dict(getattr(error, "details", {}))
        if phase == "plan":
            report = {**(self.agent.inspect(run.run_id + ":plan") or {}), **report}
        used = getattr(result, "tokens_used", report.get("tokens_used", 0))
        elapsed = getattr(result, "wall_ms", report.get("wall_ms", 0))
        unknown = (
            str(error) == "Missing provider usage"
            or report.get("error") == "Missing provider usage"
        )
        with self.repo.transaction():
            current = self.repo.get_run(run.run_id)
            if not self.repo.execute("SELECT 1 FROM phase_reservations WHERE attempt_id=?", (key,)):
                return current, None
            current, violation = self._record_and_guard_budget(
                current,
                attempt_id=key,
                seq=4 if unknown else 1,
                actor=actor,
                wall_ms_delta=elapsed,
                tokens_delta=used,
            )
            if unknown:
                self.repo.execute(
                    "UPDATE phase_reservations SET tokens=?,wall_ms=? WHERE attempt_id=?",
                    (max(0, tokens - used), max(0, wall - elapsed), key),
                )
                if not violation and current.state != RunState.CLOSED:
                    current, _ = self._block_run_with_exception(
                        current,
                        root_cause=ExceptionRootCause.INFRA_FAILURE,
                        scope_key="meter:" + run.run_id,
                        summary="Provider usage unavailable",
                        details={"phase": phase},
                        recovery_condition="Reconcile provider usage",
                        actor=actor,
                    )
                return current, None
            self.repo.execute("DELETE FROM phase_reservations WHERE attempt_id=?", (key,))
            if violation or current.lease_epoch != run.lease_epoch or current.state != run.state:
                return current, None
        if error:
            raise error
        return current, result

    def _settle_interrupted(self, run, actor, *, cancel=False):
        """Charge only outstanding amounts, once, including interrupted non-node calls."""
        for row in self.repo.execute(
            "SELECT * FROM outstanding_usage WHERE run_id=?", (run.run_id,)
        ):
            key = row["attempt_id"]
            run, _ = self._record_and_guard_budget(
                run,
                attempt_id=key,
                seq=1,
                actor=actor,
                wall_ms_delta=row["wall_ms"],
                tokens_delta=row["tokens"],
                guard=False,
            )
            ticket = self.repo.get_attempt(key)
            if ticket:
                self.repo.save_attempt(
                    ticket.model_copy(
                        update={
                            "state": AttemptState.CANCELLED if cancel else AttemptState.FAILED,
                            "error": "Interrupted, reservation charged",
                            "ended_at": self.clock.now(),
                        }
                    )
                )
        self.repo.execute("DELETE FROM reservations WHERE run_id=?", (run.run_id,))
        self.repo.execute("DELETE FROM phase_reservations WHERE run_id=?", (run.run_id,))
        return run
