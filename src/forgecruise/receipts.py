"""Keep a durable cursor for commands crossing a network or worker boundary."""

from contextlib import contextmanager
from contextvars import ContextVar

_current = ContextVar("forgecruise_request", default=None)


@contextmanager
def receipt(identity, digest):
    handle = _current.set((identity, digest))
    try:
        yield
    finally:
        _current.reset(handle)


def checkpoint(repo, event):
    request = _current.get()
    if request is None:
        return
    identity, digest = request
    repo.save_idempotency_record(
        *identity,
        digest,
        202,
        {"eventId": event.id, "aggregate": event.aggregate, "seq": event.seq, "status": "recorded"},
        event.at,
    )
