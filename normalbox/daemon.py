"""Runs a function in a child process that outlives its parent process.

The parent waits until the child tells that it is ready, so that the
parent can report a failed start. After that, the child runs apart from
the terminal of the parent, and writes its output to a log.
"""

import contextlib
import os
import signal
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

from .errors import CommandError
from .files import PRIVATE_FILE_MODE, make_private_directory

_READY_MESSAGE = b"R"
_STDIN_FD = 0
_STDOUT_FD = 1
_STDERR_FD = 2
STOP_SIGNALS = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)


def _flush_standard_streams() -> None:
    """Flushes the standard output and the standard error, and ignores a failure of each."""
    for stream in (sys.stdout, sys.stderr):
        # After the terminal is closed, a write to it fails.
        with contextlib.suppress(OSError):
            stream.flush()


def _move_output_to(log_path: Path) -> None:
    """Writes the standard output and the standard error of this process to `log_path`.

    Raises CommandError when the log cannot be opened.
    """
    try:
        make_private_directory(log_path.parent)
        log_fd = os.open(
            log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, PRIVATE_FILE_MODE
        )
    except OSError as open_error:
        raise CommandError(f"cannot open {log_path}: {open_error}") from None
    _flush_standard_streams()
    # The descriptors are those of the process, because sys.stdout can be
    # replaced.
    os.dup2(log_fd, _STDOUT_FD)
    os.dup2(log_fd, _STDERR_FD)
    os.close(log_fd)


class StartCompletion:
    """Completes the start of the child, so that start_daemon returns in the parent."""

    def __init__(self, ready_fd: int, *, log_path: Path) -> None:
        self._ready_fd: int | None = ready_fd
        self._log_path = log_path

    def move_output_and_report_ready(self) -> None:
        """Moves the output of the child to the log, and then tells the parent that it is ready.

        The output moves first, so that it stops going to the terminal of the
        parent before start_daemon returns. An error that stops the move
        still goes to the terminal.

        Raises CommandError when the log cannot be opened. Raises RuntimeError
        when the method has already run, before it changes anything.
        """
        # A second call would empty the log, and would write to a descriptor
        # number that another file can have by then.
        if self._ready_fd is None:
            raise RuntimeError("the child has already reported that it is ready")
        _move_output_to(self._log_path)
        ready_fd, self._ready_fd = self._ready_fd, None
        # The parent can have exited when it was killed. The child continues
        # to run in that case.
        with contextlib.suppress(BrokenPipeError):
            os.write(ready_fd, _READY_MESSAGE)
        os.close(ready_fd)


def _detach_from_terminal(caller_signal_mask: set[signal.Signals]) -> None:
    # A handler that the child gets from the parent would only record a stop.
    # So the handlers are replaced before the mask of the caller unblocks the
    # stop signals. The new handlers are those of a new Python process, so a
    # SIGINT raises KeyboardInterrupt, and the other stop signals end the
    # child.
    for sig in STOP_SIGNALS:
        signal.signal(sig, signal.default_int_handler if sig == signal.SIGINT else signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_SETMASK, caller_signal_mask)
    os.setsid()
    null_fd = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null_fd, _STDIN_FD)
    os.close(null_fd)


def _run_child(
    serve: Callable[[StartCompletion], int],
    ready_fd: int,
    *,
    caller_signal_mask: set[signal.Signals],
    log_path: Path,
    failure_status: int,
) -> NoReturn:
    status = failure_status
    try:
        _detach_from_terminal(caller_signal_mask)
        status = serve(StartCompletion(ready_fd, log_path=log_path))
    except BaseException:
        with contextlib.suppress(OSError):
            traceback.print_exc()
    finally:
        _flush_standard_streams()
        os._exit(status)


# FIXME: Run the child under the systemd user manager, for example as a
# transient unit of `systemd-run --user`, so that systemd stops the child
# when it stops the user manager. setsid starts a new POSIX session, but
# the child stays in the cgroup of the logind session that started it,
# because a child process inherits the cgroup of its parent (cgroups(7)).
# systemd removes $XDG_RUNTIME_DIR when the last session of the user ends
# (pam_systemd(8)), and the child keeps its files in that directory.
# pam_systemd(8) and logind.conf(5) do not state that systemd stops such a
# child before that removal. A run under the user manager helps only if
# systemd stops the units of the user manager before that removal.
def start_daemon(
    serve: Callable[[StartCompletion], int], *, log_path: Path, failure_status: int
) -> int | None:
    """Runs `serve` in a child process, and waits until the child is ready or exits.

    `serve` must call StartCompletion.move_output_and_report_ready, which
    moves the output of the child to `log_path`, when it is ready. `serve`
    must return the exit status of the child.

    Until the child is ready or exits, SIGINT, SIGHUP and SIGTERM of this
    process reach the child as SIGTERM, also when they arrive before the
    fork ends. Then the handlers and the signal mask of this process are
    restored.

    Returns None when the child is ready. Returns the exit status of a child
    that exits before it is ready, and `failure_status` when that status is
    0 or a signal ends the child, because the start has failed in each case.
    `failure_status` is also the exit status of a child that raises.
    """
    child_pid: int | None = None
    stop_requested = False

    def stop_child(signum, frame):
        nonlocal stop_requested
        # The child does not exist yet, so the stop is recorded. The parent
        # sends it to the child after the fork.
        if child_pid is None:
            stop_requested = True
            return
        # The child stays until the waitpid below, so the kill finds it.
        os.kill(child_pid, signal.SIGTERM)

    # The child inherits the blocked stop signals, so a stop waits until the
    # child has replaced the handlers that it gets from the parent.
    caller_signal_mask = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    previous_handlers = {}
    try:
        # The handlers are set before the fork, so that no signal ends this
        # process and leaves the child without a report.
        for sig in STOP_SIGNALS:
            previous_handlers[sig] = signal.signal(sig, stop_child)
        ready_read, ready_write = os.pipe()
        _flush_standard_streams()
        try:
            pid = os.fork()
        except BaseException:
            os.close(ready_read)
            os.close(ready_write)
            raise
        if pid == 0:
            os.close(ready_read)
            _run_child(
                serve,
                ready_write,
                caller_signal_mask=caller_signal_mask,
                log_path=log_path,
                failure_status=failure_status,
            )
        child_pid = pid
        signal.pthread_sigmask(signal.SIG_SETMASK, caller_signal_mask)
        if stop_requested:
            os.kill(child_pid, signal.SIGTERM)
        os.close(ready_write)
        with os.fdopen(ready_read, "rb", buffering=0) as ready_file:
            # The child closes the pipe when it exits, so an empty read means
            # that the child exited before it was ready.
            message = ready_file.read(len(_READY_MESSAGE))
    finally:
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
        signal.pthread_sigmask(signal.SIG_SETMASK, caller_signal_mask)
    if message == _READY_MESSAGE:
        return None
    _, wait_status = os.waitpid(child_pid, 0)
    exit_code = os.waitstatus_to_exitcode(wait_status)
    return exit_code if exit_code > 0 else failure_status
