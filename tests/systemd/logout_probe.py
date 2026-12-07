"""Checks that the end of the last session of the user stops a process in a scope of normalbox.

tests/systemd/run.sh runs the probe in a session of a user who has no
other session. The probe moves itself into a scope, as `normalbox start`
does, and starts a child that stays in the scope. The child writes
"waiting" to the report file. When the user manager stops the scope, the
child checks the runtime directory at the signal and again after a delay.
It writes "ok" to the report when the directory exists at both checks, and
a description of the problem otherwise. The child writes the traceback of
an unexpected exception to the report too. The probe itself exits after
the child is ready, so that the session can end.

Usage: python3 -m tests.systemd.logout_probe <report-file>
"""

import os
import signal
import sys
import time
import traceback
from pathlib import Path
from typing import NoReturn

from normalbox import user_scopes

_SCOPE = "normalbox-logout-probe.scope"
_READY_MESSAGE = b"R"
_WAIT_INTERVAL_IN_SECONDS = 60
_STANDARD_FDS = (0, 1, 2)
# The cleanup of the supervisor runs after SIGTERM, so the runtime
# directory must stay for a time after the signal.
_CLEANUP_IN_SECONDS = 3


def _run_child(*, report: Path, runtime_dir: Path, ready_fd: int) -> NoReturn:
    os.setsid()
    # A descriptor that stays open would keep docker exec waiting after the
    # session has ended.
    null_fd = os.open(os.devnull, os.O_RDWR)
    for fd in _STANDARD_FDS:
        os.dup2(null_fd, fd)
    os.close(null_fd)

    def report_stop(signum, frame):
        at_signal = runtime_dir.is_dir()
        time.sleep(_CLEANUP_IN_SECONDS)
        after_delay = runtime_dir.is_dir()
        if at_signal and after_delay:
            result = "ok"
        else:
            result = (
                f"the runtime directory exists at SIGTERM: {at_signal}, and"
                f" {_CLEANUP_IN_SECONDS} seconds after it: {after_delay}"
            )
        report.write_text(result)
        os._exit(os.EX_OK)

    signal.signal(signal.SIGTERM, report_stop)
    report.write_text("waiting")
    os.write(ready_fd, _READY_MESSAGE)
    os.close(ready_fd)
    while True:
        time.sleep(_WAIT_INTERVAL_IN_SECONDS)


def main() -> None:
    report = Path(sys.argv[1])
    runtime_dir = Path(os.environ["XDG_RUNTIME_DIR"])
    user_scopes.enter_scope(_SCOPE)
    ready_read, ready_write = os.pipe()
    if os.fork() == 0:
        try:
            os.close(ready_read)
            _run_child(report=report, runtime_dir=runtime_dir, ready_fd=ready_write)
        except BaseException:
            # The standard error of the child is /dev/null.
            report.write_text(traceback.format_exc())
        finally:
            os._exit(os.EX_SOFTWARE)
    os.close(ready_write)
    with os.fdopen(ready_read, "rb") as ready_file:
        if ready_file.read(len(_READY_MESSAGE)) != _READY_MESSAGE:
            sys.exit(f"the child of the probe exited before it was ready. See {report}")


if __name__ == "__main__":
    main()
