"""The `normalbox` command.

The command parses its arguments, and sends a request to the supervisor of
the workspace through control.py. lifecycle.py runs a start, and a stop of a
workspace that has no supervisor.
"""

import argparse
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import browser, exit_status, lifecycle, workspace_lock
from .control import (
    ControlCommand,
    ControlMessage,
    OpenReply,
    StatusReply,
    StopReply,
    SupervisorTimeout,
    SupervisorUnreachable,
    WarningSummary,
    WorkspaceState,
    build_request,
    find_error,
    send_request,
)
from .editor import editor_responds
from .errors import CommandError
from .messages import say
from .trust import Trust, load_trust
from .workspace import Workspace

# An open request waits until Chrome starts, which can take tens of seconds.
_SUPERVISOR_REQUEST_TIMEOUT_IN_SECONDS = 60
_MAX_LOCK_ATTEMPTS = 2
_LOCK_RELEASE_TIMEOUT_IN_SECONDS = 30
_LOCK_POLL_INTERVAL_IN_SECONDS = 0.2


class _NotRunningError(CommandError):
    """Raised when no supervisor answers, and no process holds the lock of the workspace."""


class _SilentSupervisorError(CommandError):
    """Raised when no supervisor answers, and a process holds the lock of the workspace.

    The supervisor of such a workspace is starting or stopping.
    """


def _request(
    ws: Workspace, command: ControlCommand, *, timeout_in_seconds: float
) -> ControlMessage:
    """Sends `command` to the supervisor of `ws`, and returns the reply.

    Raises _NotRunningError or _SilentSupervisorError when no supervisor
    answers. Raises CommandError when the reply is an error.
    """
    try:
        reply = send_request(ws, build_request(command), timeout_in_seconds=timeout_in_seconds)
    except SupervisorUnreachable:
        if workspace_lock.lock_is_free(ws):
            raise _NotRunningError(f"{ws.name} is not running") from None
        raise _SilentSupervisorError(
            f"{ws.name} is starting or stopping, and its supervisor does not answer yet."
            " Try again later."
        ) from None
    error = find_error(reply)
    if error is not None:
        raise CommandError(error)
    return reply


def _request_status(ws: Workspace) -> StatusReply:
    """Returns the status that the supervisor of `ws` reports.

    Raises CommandError when no supervisor answers, or when the reply is an
    error.
    """
    reply = _request(
        ws, ControlCommand.STATUS, timeout_in_seconds=_SUPERVISOR_REQUEST_TIMEOUT_IN_SECONDS
    )
    return StatusReply.from_message(reply)


def _retry_after_lock_release(ws: Workspace, attempt: Callable[[], int]) -> int:
    """Calls `attempt`, which takes the lock of `ws` or asks the supervisor, and returns its status.

    Calls `attempt` again when it raises _NotRunningError. Raises
    _SilentSupervisorError when a process holds the lock and no supervisor
    answers. Raises CommandError when no attempt takes the lock or reaches the
    supervisor.
    """
    for _ in range(_MAX_LOCK_ATTEMPTS):
        try:
            return attempt()
        # No supervisor answers and the lock is free, so the holder of the
        # lock has released it after this process tried to take it.
        except _NotRunningError:
            continue
    raise CommandError(f"cannot take the lock of {ws.name}. Try again later.")


def _say_warnings(ws: Workspace, warnings: WarningSummary) -> None:
    """Tells the user about the warnings of the supervisor of `ws`, and says nothing without one."""
    if warnings.last is not None:
        say(
            f"the supervisor of {ws.name} has given warnings since the start. The count is"
            f" {warnings.count}, and the last one is {warnings.last!r}. See"
            f" {lifecycle.supervisor_log_path(ws)} for each one.",
            file=sys.stderr,
        )


def _report_already_running(ws: Workspace) -> int:
    status = _request_status(ws)
    if status.state != WorkspaceState.RUNNING:
        raise CommandError(f"{ws.name} is {status.state}. Try again later.")
    say(f"{ws.name} is already running")
    _say_warnings(ws, status.warnings)
    return exit_status.SUCCESS


def _start(ws: Workspace, trust: Trust, *, rebuild: bool) -> int:
    spec = lifecycle.StartSpec(
        ws=ws, trust=trust, config=ws.load_config(), port=ws.reserve_port(), rebuild=rebuild
    )
    return _retry_after_lock_release(
        ws,
        lambda: lifecycle.start(spec, if_lock_taken_by_other=lambda: _report_already_running(ws)),
    )


def _wait_for_lock_release(ws: Workspace) -> None:
    """Waits until no process holds the lock of `ws`.

    Raises CommandError when the lock is not released in time.
    """
    deadline = time.monotonic() + _LOCK_RELEASE_TIMEOUT_IN_SECONDS
    while not workspace_lock.lock_is_free(ws):
        if time.monotonic() >= deadline:
            raise CommandError(f"the supervisor of {ws.name} did not exit in time")
        time.sleep(_LOCK_POLL_INTERVAL_IN_SECONDS)


def _stop_supervisor(ws: Workspace) -> int:
    """Asks the supervisor of `ws` to stop, and returns the exit status.

    Raises _NotRunningError when no supervisor runs.
    """
    say(f"stopping {ws.name}")
    try:
        reply = _request(
            ws, ControlCommand.STOP, timeout_in_seconds=lifecycle.STOP_REPLY_TIMEOUT_IN_SECONDS
        )
    except SupervisorTimeout as timeout_error:
        raise CommandError(
            f"{timeout_error}. The cleanup can still run. Run `normalbox status`, and see"
            f" {lifecycle.supervisor_log_path(ws)}"
        ) from None
    all_steps_succeeded = StopReply.from_message(reply).all_steps_succeeded
    _wait_for_lock_release(ws)
    if not all_steps_succeeded:
        raise CommandError(
            f"{ws.name} stopped with problems. See {lifecycle.supervisor_log_path(ws)}"
        )
    say(f"{ws.name} stopped")
    return exit_status.SUCCESS


def _stop(ws: Workspace, trust: Trust) -> int:
    return _retry_after_lock_release(
        ws,
        lambda: lifecycle.clean_up_leftover(
            ws, trust, if_lock_taken_by_other=lambda: _stop_supervisor(ws)
        ),
    )


def _restart(ws: Workspace, trust: Trust, *, rebuild: bool) -> int:
    status = _stop(ws, trust)
    if status != exit_status.SUCCESS:
        return status
    return _start(ws, trust, rebuild=rebuild)


def _describe_editor(ws: Workspace, status: StatusReply) -> str:
    # The editor can fail while its box runs, and the watch of the box finds
    # a stopped box only at its next check, so the status asks the editor.
    if status.state != WorkspaceState.RUNNING:
        return "not checked"
    try:
        token = ws.token_path.read_text()
    except FileNotFoundError:
        return "no token"
    except OSError as read_error:
        return f"cannot read the token: {read_error}"
    return "responds" if editor_responds(status.port, token) else "does not respond"


def _describe_stopped(ws: Workspace) -> str:
    leftover = lifecycle.find_leftover(ws)
    if leftover is None:
        return f"{ws.name}: stopped"
    orphan_window_warning = browser.build_orphan_window_warning(ws.name)
    return f"{ws.name}: stopped, but {leftover}. Run `normalbox stop`. {orphan_window_warning}"


def _print_status(ws: Workspace) -> int:
    status = _request_status(ws)
    print(f"{ws.name}: {status.state}")
    print(f"  editor: 127.0.0.1:{status.port} ({_describe_editor(ws, status)})")
    if status.started_at is not None:
        print(f"  running since: {status.started_at}")
    print(f"  Chrome: {'running' if status.chrome_running else 'not running'}")
    if status.warnings.last is None:
        print("  warnings: none")
    else:
        print(f"  warnings: {status.warnings.count}. The last one: {status.warnings.last}")
    print(f"  log: {lifecycle.supervisor_log_path(ws)}")
    return exit_status.SUCCESS


def _status(ws: Workspace) -> int:
    # The status does not take the lock, so that it cannot make a start or
    # a stop fail.
    try:
        return _print_status(ws)
    except _NotRunningError:
        print(_describe_stopped(ws))
        return exit_status.NOT_RUNNING
    except _SilentSupervisorError:
        print(f"{ws.name}: starting or stopping")
        return exit_status.SUCCESS


def _open(ws: Workspace) -> int:
    reply = OpenReply.from_message(
        _request(ws, ControlCommand.OPEN, timeout_in_seconds=_SUPERVISOR_REQUEST_TIMEOUT_IN_SECONDS)
    )
    _say_warnings(ws, reply.warnings)
    return exit_status.SUCCESS


@dataclass(frozen=True)
class _Subcommand:
    help: str
    run: Callable[[Workspace, Trust, argparse.Namespace], int]
    builds_images: bool = False


_SUBCOMMANDS = {
    "start": _Subcommand(
        help="builds the images, starts the containers and returns when the editor is ready",
        run=lambda ws, trust, args: _start(ws, trust, rebuild=args.rebuild),
        builds_images=True,
    ),
    "restart": _Subcommand(
        help="stops the workspace if it runs, and starts it",
        run=lambda ws, trust, args: _restart(ws, trust, rebuild=args.rebuild),
        builds_images=True,
    ),
    "stop": _Subcommand(
        help="closes the windows and cleans up, also after a failed run",
        run=lambda ws, trust, args: _stop(ws, trust),
    ),
    "status": _Subcommand(
        help="shows whether the workspace runs. The status is"
        f" {exit_status.NOT_RUNNING} when it does not run",
        run=lambda ws, trust, args: _status(ws),
    ),
    "open": _Subcommand(
        help="opens a window of the editor of a running workspace",
        run=lambda ws, trust, args: _open(ws),
    ),
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="normalbox",
        description="Starts and stops a workspace, and opens windows of its editor.",
    )
    workspace_parser = argparse.ArgumentParser(add_help=False)
    workspace_parser.add_argument("dir", help="the directory of the workspace")
    rebuild_option_parser = argparse.ArgumentParser(add_help=False)
    rebuild_option_parser.add_argument(
        "--rebuild", action="store_true", help="build the images without the cache"
    )
    subparsers = parser.add_subparsers(required=True)
    for name, subcommand in _SUBCOMMANDS.items():
        parents = (
            [workspace_parser, rebuild_option_parser]
            if subcommand.builds_images
            else [workspace_parser]
        )
        subparser = subparsers.add_parser(name, parents=parents, help=subcommand.help)
        subparser.set_defaults(run=subcommand.run)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Runs the command and returns the exit status."""
    args = _build_parser().parse_args(argv)
    try:
        trust = load_trust()
        ws = Workspace(trust.find_grant(args.dir))
        return args.run(ws, trust, args)
    except CommandError as error:
        say(str(error), file=sys.stderr)
        return exit_status.FAILURE
    except KeyboardInterrupt:
        # A command that changes the workspace ignores interrupts in its
        # cleanup, and the start passes them to the supervisor. An interrupt
        # here therefore leaves no partial cleanup.
        return exit_status.INTERRUPTED
