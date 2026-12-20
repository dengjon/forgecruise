"""Optional PostgreSQL concurrency prototype. Not a complete StateRepository.

A connection belongs to one worker. Supply an isolated database/schema for the
pilot. No connection, installation, or schema change happens during import.
"""

from __future__ import annotations

import json
from contextlib import contextmanager

from forgecruise.errors import IdempotencyConflictError, LeaseStaleError
from forgecruise.models import HarnessEvent

DDL = (
    """CREATE TABLE IF NOT EXISTS pf_leases (
           run_id TEXT PRIMARY KEY, epoch BIGINT NOT NULL CHECK(epoch>0), owner TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS pf_cursor (
           stream TEXT PRIMARY KEY, seq BIGINT NOT NULL
       )""",
    """INSERT INTO pf_cursor VALUES ('outbox',0) ON CONFLICT(stream) DO NOTHING""",
    """CREATE TABLE IF NOT EXISTS pf_events (
           seq BIGINT PRIMARY KEY, event_id TEXT UNIQUE NOT NULL,
           project_id TEXT NOT NULL, aggregate_id TEXT NOT NULL, payload TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS pf_commands (
           project_id TEXT NOT NULL, actor TEXT NOT NULL, operation TEXT NOT NULL,
           command_key TEXT NOT NULL, digest TEXT NOT NULL, status INTEGER NOT NULL,
           response TEXT NOT NULL, created_at TEXT NOT NULL,
           PRIMARY KEY(project_id,actor,operation,command_key)
       )""",
)


class PostgresPrototype:
    def __init__(self, connection):
        self.connection = connection

    @classmethod
    def connect(cls, dsn):
        import psycopg

        return cls(psycopg.connect(dsn, autocommit=True))

    def close(self):
        self.connection.close()

    def execute(self, query, params=()):
        return self.connection.execute(query, params)

    @contextmanager
    def transaction(self):
        # psycopg nests savepoints. Group claim, command and event in one outer transaction.
        with self.connection.transaction():
            yield

    def initialize(self):
        with self.transaction():
            for statement in DDL:
                self.execute(statement)

    def claim(self, run_id, expected_epoch, owner):
        """Compare-and-swap. Epoch zero explicitly requests a new lease."""
        if not owner or expected_epoch < 0:
            raise ValueError("Invalid lease")
        with self.transaction():
            if expected_epoch == 0:
                row = self.execute(
                    """INSERT INTO pf_leases VALUES (%s,1,%s)
                    ON CONFLICT (run_id) DO NOTHING RETURNING epoch""",
                    (run_id, owner),
                ).fetchone()
            else:
                row = self.execute(
                    """UPDATE pf_leases SET epoch=epoch+1,owner=%s
                    WHERE run_id=%s AND epoch=%s RETURNING epoch""",
                    (owner, run_id, expected_epoch),
                ).fetchone()
            if not row:
                raise LeaseStaleError("Concurrent lease change")
            return row[0]

    def append_event(self, event: HarnessEvent, *, lease=None) -> HarnessEvent:
        with self.transaction():
            if lease:
                epoch, owner = lease
                # Lock through commit, so revocation cannot interleave with the event.
                locked = self.execute(
                    """UPDATE pf_leases SET epoch=epoch
                    WHERE run_id=%s AND epoch=%s AND owner=%s RETURNING epoch""",
                    (event.aggregate, epoch, owner),
                ).fetchone()
                if not locked:
                    raise LeaseStaleError("Expired event writer")
            # A sequence alone could expose event N+1 before event N commits.
            seq = self.execute("""UPDATE pf_cursor SET seq=seq+1 WHERE stream='outbox'
                                RETURNING seq""").fetchone()[0]
            assigned = event.model_copy(update={"seq": seq})
            inserted = self.execute(
                """INSERT INTO pf_events VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT(event_id) DO NOTHING RETURNING seq""",
                (
                    seq,
                    event.id,
                    event.project,
                    event.aggregate,
                    assigned.model_dump_json(by_alias=True),
                ),
            ).fetchone()
            if inserted:
                return assigned
            payload = self.execute(
                "SELECT payload FROM pf_events WHERE event_id=%s", (event.id,)
            ).fetchone()[0]
            existing = HarnessEvent.model_validate_json(payload)
            if existing.model_copy(update={"seq": seq}) != assigned:
                raise IdempotencyConflictError("Event identity reused")
            self.execute("UPDATE pf_cursor SET seq=seq-1 WHERE stream='outbox'")
            return existing

    def list_events(self, *, after_seq=0, project_id=None, aggregate_id=None, limit=1000):
        query = "SELECT payload FROM pf_events WHERE seq>%s"
        params = [after_seq]
        if project_id is not None:
            query += " AND project_id=%s"
            params.append(project_id)
        if aggregate_id is not None:
            query += " AND aggregate_id=%s"
            params.append(aggregate_id)
        rows = self.execute(query + " ORDER BY seq LIMIT %s", (*params, limit)).fetchall()
        return [HarnessEvent.model_validate_json(row[0]) for row in rows]

    def latest_event_seq(self):
        return self.execute("SELECT seq FROM pf_cursor WHERE stream='outbox'").fetchone()[0]

    def get_idempotency_record(self, project_id, actor, operation, idempotency_key):
        row = self.execute(
            """SELECT digest,status,response FROM pf_commands
            WHERE project_id=%s AND actor=%s AND operation=%s AND command_key=%s""",
            (project_id, actor, operation, idempotency_key),
        ).fetchone()
        return (row[0], row[1], json.loads(row[2])) if row else None

    def save_idempotency_record(
        self,
        project_id,
        actor,
        operation,
        idempotency_key,
        request_digest,
        status_code,
        response_body,
        created_at,
    ):
        key = (project_id, actor, operation, idempotency_key)
        with self.transaction():
            self.execute(
                """INSERT INTO pf_commands VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(project_id,actor,operation,command_key) DO NOTHING""",
                (
                    *key,
                    request_digest,
                    status_code,
                    json.dumps(response_body),
                    created_at.isoformat(),
                ),
            )
            if self.get_idempotency_record(*key)[0] != request_digest:
                raise IdempotencyConflictError("Command key reused with another digest")

    def run_once(
        self, *, project_id, actor, operation, idempotency_key, request_digest, created_at, command
    ):
        """Reserve before executing a DB-only command. No network effects in the callback."""
        key = (project_id, actor, operation, idempotency_key)
        with self.transaction():
            reserved = self.execute(
                """INSERT INTO pf_commands VALUES (%s,%s,%s,%s,%s,0,'{}',%s)
                ON CONFLICT(project_id,actor,operation,command_key) DO NOTHING
                RETURNING command_key""",
                (*key, request_digest, created_at.isoformat()),
            ).fetchone()
            if reserved is None:
                digest, status, response = self.get_idempotency_record(*key)
                if digest != request_digest or status == 0:
                    raise IdempotencyConflictError("Conflicting or recursive command")
                return status, response
            status, response = command(self)
            if not isinstance(response, dict) or not 100 <= status < 600:
                raise ValueError("Invalid command response")
            self.execute(
                """UPDATE pf_commands SET status=%s,response=%s WHERE
                project_id=%s AND actor=%s AND operation=%s AND command_key=%s""",
                (status, json.dumps(response), *key),
            )
            return status, response
