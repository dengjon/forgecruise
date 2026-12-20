"""Portable SQL contract by default. Live PostgreSQL only on explicit DSN."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Barrier
from uuid import uuid4

import pytest

from forgecruise.errors import IdempotencyConflictError, LeaseStaleError
from forgecruise.models import HarnessEvent
from forgecruise.storage.postgres import PostgresPrototype


class OfflineContract(PostgresPrototype):
    """Exercise the same statements locally. Does not simulate PostgreSQL row locks."""

    def execute(self, query, params=()):
        return self.connection.execute(query.replace("%s", "?"), params)

    @contextmanager
    def transaction(self):
        name = "tx" + uuid4().hex
        self.execute("SAVEPOINT " + name)
        try:
            yield
        except BaseException:
            self.execute("ROLLBACK TO " + name)
            raise
        finally:
            self.execute("RELEASE " + name)


@pytest.fixture(params=["sqlite-contract", "postgres-live"])
def connect(request, tmp_path):
    if request.param == "sqlite-contract":

        def local():
            return OfflineContract(sqlite3.connect(tmp_path / "contract", isolation_level=None))

        yield local
        return
    dsn = os.getenv("FORGECRUISE_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("PostgreSQL integration needs an isolated test DSN")
    import psycopg

    schema = "pf_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute("CREATE SCHEMA " + schema)

        def live():
            repo = PostgresPrototype.connect(dsn)
            repo.execute("SET search_path TO " + schema)
            return repo

        try:
            yield live
        finally:
            admin.execute("DROP SCHEMA " + schema + " CASCADE")


def event():
    return HarnessEvent(
        id="event",
        project="p",
        aggregate="run",
        type="started",
        at=datetime.now(UTC),
        actor="worker",
    )


def test_atomic_rollback_and_event_replay(connect):
    repo = connect()
    try:
        repo.initialize()
        item = event()
        key = ("p", "actor", "write", "k")
        with pytest.raises(RuntimeError), repo.transaction():
            repo.claim("run", 0, "old")
            repo.append_event(item, lease=(1, "old"))
            repo.save_idempotency_record(*key, "d", 200, {}, item.at)
            raise RuntimeError("crash")
        assert repo.latest_event_seq() == 0
        assert repo.get_idempotency_record(*key) is None
        assert repo.claim("run", 0, "old") == 1
        assert repo.claim("run", 1, "new") == 2
        with pytest.raises(LeaseStaleError):
            repo.append_event(item, lease=(1, "old"))
        first = repo.append_event(item, lease=(2, "new"))
        assert first == repo.append_event(item)
        with pytest.raises(IdempotencyConflictError):
            repo.append_event(item.model_copy(update={"type": "changed"}))
        assert repo.latest_event_seq() == 1
        assert repo.list_events(project_id="p", aggregate_id="run") == [first]
        assert repo.list_events(after_seq=1) == []
        repo.save_idempotency_record(*key, "d", 200, {"first": True}, item.at)
        repo.save_idempotency_record(*key, "d", 201, {}, item.at)
        assert repo.get_idempotency_record(*key) == ("d", 200, {"first": True})
        with pytest.raises(IdempotencyConflictError):
            repo.save_idempotency_record(*key, "other", 200, {}, item.at)
    finally:
        repo.close()


def test_competing_workers(connect):
    repo = connect()
    repo.initialize()
    repo.claim("run", 0, "previous")
    race = Barrier(2)
    item = event()

    def worker(name):
        session = connect()
        try:
            race.wait(timeout=5)
            with session.transaction():
                epoch = session.claim("run", 1, name)
                session.append_event(item, lease=(epoch, name))
                session.save_idempotency_record(
                    "p", "actor", "write", "k", "d", 200, {"worker": name}, item.at
                )
            return name
        except LeaseStaleError:
            return None
        finally:
            session.close()

    try:
        with ThreadPoolExecutor(2) as pool:
            winners = list(filter(None, pool.map(worker, ["one", "two"])))
        assert len(winners) == 1
        assert repo.latest_event_seq() == 1
        assert repo.get_idempotency_record("p", "actor", "write", "k")[2] == {"worker": winners[0]}
    finally:
        repo.close()


def test_duplicate_command_concurrent(connect):
    repo = connect()
    repo.initialize()
    race = Barrier(2)
    item = event()

    def advance(session):
        epoch = session.claim("run", 0, "worker")
        session.append_event(item, lease=(epoch, "worker"))
        return 201, {"epoch": epoch}

    def worker():
        session = connect()
        try:
            race.wait(timeout=5)
            return session.run_once(
                project_id="p",
                actor="worker",
                operation="start",
                idempotency_key="k",
                request_digest="d",
                created_at=item.at,
                command=advance,
            )
        finally:
            session.close()

    try:
        with ThreadPoolExecutor(2) as pool:
            results = [pool.submit(worker) for _ in range(2)]
            assert [r.result() for r in results] == [(201, {"epoch": 1})] * 2
        assert repo.latest_event_seq() == 1
    finally:
        repo.close()
