"""Linux-only subprocess entrypoint for commands that can detach their children.

A separate process owns the subreaper so parallel workers never reap one
another's children. Only unreaped direct children are signalled.
"""

import ctypes
import os
import signal
import sys
import time
from contextlib import suppress
from pathlib import Path
from types import FrameType


def main() -> int:
    pr_set_child_subreaper = 36
    if ctypes.CDLL(None).prctl(pr_set_child_subreaper, 1, 0, 0, 0) != 0:
        raise RuntimeError("Cannot supervise detached descendants")
    children = Path("/proc/thread-self/children")
    children.read_text()
    stopping = False

    def request_stop(_signal: int, _frame: FrameType | None) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    leader = os.fork()
    if leader == 0:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
        os.execvp(sys.argv[1], sys.argv[1:])

    # Do not keep the child's stdin pipe open after it exits.
    os.close(0)
    result = 143
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return result
        if pid == leader:
            result = os.waitstatus_to_exitcode(status)
            stopping = True
        if stopping:
            # No intervening wait between enumerating children and signalling
            # them, so none of these PIDs can be recycled.
            for raw in children.read_text().split():
                with suppress(ProcessLookupError):
                    os.kill(int(raw), signal.SIGKILL)
        if not pid:
            time.sleep(0.005)


if __name__ == "__main__":
    sys.exit(main())
