"""The `normalbox` command.

The command parses its arguments, and sends a request to the supervisor of
the workspace through supervisor_control.py. lifecycle.py runs a start, and
a stop of a workspace that has no supervisor.
"""

import argparse
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import browser, exit_statuses, lifecycle, workspace_lock
from .builtin_registry import BUILTIN_REGISTRY
from .errors import CommandError
from .features.base import FeatureRegistry
from .forward import Forward, ForwardChange
from .log import say
from .supervisor_control import (
    ControlCommand,
    ControlMessage,
    ForwardReply,
    OpenReply,
    StatusReply,
    StopReply,
    SupervisorTimeout,
    SupervisorUnreachable,
    WarningSummary,
    WorkspaceState,
    build_forward_request,
    build_request,
    find_error,
    send_request_to_supervisor,
)
from .trust import Trust, load_trust
from .workspace import Workspace
from .workspace_dependency_set import resolve_workspace_dependency_set

# An open request waits until Chrome starts, which can take tens of seconds.
_SUPERVISOR_REQUEST_TIMEOUT_IN_SECONDS = 60
# The first create of a forward in a run can build the sidecar image, and the
# build can take minutes.
_FORWARD_REPLY_TIMEOUT_IN_SECONDS = 1200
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
    request: ControlMessage, *, ws: Workspace, timeout_in_seconds: float
) -> ControlMessage:
    """Sends `request` to the supervisor of `ws`, and returns the reply.

    Raises _NotRunningError or _SilentSupervisorError when no supervisor
    answers. Raises CommandError when the reply is an error.
    """
    try:
        reply = send_request_to_supervisor(request, ws=ws, timeout_in_seconds=timeout_in_seconds)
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
        build_request(ControlCommand.STATUS),
        ws=ws,
        timeout_in_seconds=_SUPERVISOR_REQUEST_TIMEOUT_IN_SECONDS,
    )
    return StatusReply.from_message(reply)


def _retry_after_lock_release(attempt: Callable[[], int], *, ws: Workspace) -> int:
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


def _say_warnings(warnings: WarningSummary, *, ws: Workspace) -> None:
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
    _say_warnings(status.warnings, ws=ws)
    return exit_statuses.SUCCESS


def _open(ws: Workspace) -> int:
    reply = OpenReply.from_message(
        _request(
            build_request(ControlCommand.OPEN),
            ws=ws,
            timeout_in_seconds=_SUPERVISOR_REQUEST_TIMEOUT_IN_SECONDS,
        )
    )
    _say_warnings(reply.warnings, ws=ws)
    return exit_statuses.SUCCESS


def _start(
    ws: Workspace,
    *,
    trust: Trust,
    feature_registry: FeatureRegistry,
    rebuild: bool,
    open_window: bool,
) -> int:
    """Returns the exit status of the start of `ws`, or of the open of a window after it.

    The status is that of the open when the start succeeds and `open_window`
    is true. Raises CommandError when the window does not open.
    """
    config = ws.load_guest_config()
    spec = lifecycle.StartSpec(
        ws=ws,
        trust=trust,
        config=config,
        workspace_dependency_set=resolve_workspace_dependency_set(
            flavor=ws.grant.flavor,
            requested_names=config.features,
            feature_registry=feature_registry,
        ),
        feature_registry=feature_registry,
        port=ws.reserve_port(),
        rebuild=rebuild,
    )
    status = _retry_after_lock_release(
        lambda: lifecycle.start(
            spec=spec, if_lock_taken_by_other=lambda: _report_already_running(ws)
        ),
        ws=ws,
    )
    if status != exit_statuses.SUCCESS or not open_window:
        return status
    try:
        return _open(ws)
    except CommandError as open_error:
        raise CommandError(
            f"{ws.name} is running, but no window of its app opened: {open_error}"
        ) from None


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
            build_request(ControlCommand.STOP),
            ws=ws,
            timeout_in_seconds=lifecycle.STOP_REPLY_TIMEOUT_IN_SECONDS,
        )
    except SupervisorTimeout as timeout_error:
        raise CommandError(
            f"{timeout_error}. The cleanup can still run. Run `normalbox status`, and see"
            f" {lifecycle.supervisor_log_path(ws)}"
        ) from None
    all_steps_succeeded = StopReply.from_message(reply).all_steps_succeeded
    _wait_for_lock_release(ws)
    # A process that a failed step leaves can keep the scope, so the wait
    # would only delay the report of the problems.
    if not all_steps_succeeded:
        raise CommandError(
            f"{ws.name} stopped with problems. See {lifecycle.supervisor_log_path(ws)}"
        )
    # The stop returns after the whole run has ended, and the scope is a part
    # of the run.
    lifecycle.wait_until_scope_is_gone(ws)
    say(f"{ws.name} stopped")
    return exit_statuses.SUCCESS


def _stop(ws: Workspace, *, trust: Trust, feature_registry: FeatureRegistry) -> int:
    return _retry_after_lock_release(
        lambda: lifecycle.clean_up_leftover(
            ws=ws,
            trust=trust,
            feature_registry=feature_registry,
            if_lock_taken_by_other=lambda: _stop_supervisor(ws),
        ),
        ws=ws,
    )


def _restart(
    ws: Workspace,
    *,
    trust: Trust,
    feature_registry: FeatureRegistry,
    rebuild: bool,
    open_window: bool,
) -> int:
    status = _stop(ws, trust=trust, feature_registry=feature_registry)
    if status != exit_statuses.SUCCESS:
        return status
    return _start(
        ws, trust=trust, feature_registry=feature_registry, rebuild=rebuild, open_window=open_window
    )


def _describe_app(*, ws: Workspace, status: StatusReply, feature_registry: FeatureRegistry) -> str:
    # The app can fail while its box runs, and the watch of the box finds a
    # stopped box only at its next check, so the status asks the app.
    if status.state != WorkspaceState.RUNNING:
        return "not checked"
    # The app comes from the run, because trust.yaml can give the workspace
    # another flavor while it runs.
    try:
        app = feature_registry.require_app(status.app_name)
    except CommandError as app_error:
        return f"not checked, because {app_error}"
    try:
        token = ws.token_path.read_text()
    except FileNotFoundError:
        return "no token"
    except OSError as read_error:
        return f"cannot read the token: {read_error}"
    return "responds" if app.responds(port=status.port, token=token) else "does not respond"


def _describe_stopped(ws: Workspace) -> str:
    leftover = lifecycle.find_leftover(ws)
    if leftover is None:
        return f"{ws.name}: stopped"
    orphan_window_warning = browser.build_orphan_window_warning(ws.name)
    return f"{ws.name}: stopped, but {leftover}. Run `normalbox stop`. {orphan_window_warning}"


def _print_status(*, ws: Workspace, feature_registry: FeatureRegistry) -> int:
    status = _request_status(ws)
    print(f"{ws.name}: {status.state}")
    app_description = _describe_app(ws=ws, status=status, feature_registry=feature_registry)
    print(f"  app: 127.0.0.1:{status.port} ({app_description})")
    if status.started_at is not None:
        print(f"  running since: {status.started_at}")
    print(f"  Chrome: {'running' if status.chrome_running else 'not running'}")
    for forward in status.forwards:
        print(f"  forward: {forward}")
    if status.warnings.last is None:
        print("  warnings: none")
    else:
        print(f"  warnings: {status.warnings.count}. The last one: {status.warnings.last}")
    print(f"  log: {lifecycle.supervisor_log_path(ws)}")
    return exit_statuses.SUCCESS


def _status(*, ws: Workspace, feature_registry: FeatureRegistry) -> int:
    # The status does not take the lock, so that it cannot make a start or
    # a stop fail.
    try:
        return _print_status(ws=ws, feature_registry=feature_registry)
    except _NotRunningError:
        print(_describe_stopped(ws))
        return exit_statuses.NOT_RUNNING
    except _SilentSupervisorError:
        print(f"{ws.name}: starting or stopping")
        return exit_statuses.SUCCESS


def _forward(*, ws: Workspace, change: ForwardChange, list_forwards: bool) -> int:
    """Asks the supervisor of `ws` to apply `change`, and returns the exit status.

    Prints the forwards after `change` when `list_forwards` is true.
    """
    try:
        reply = _request(
            build_forward_request(change),
            ws=ws,
            timeout_in_seconds=_FORWARD_REPLY_TIMEOUT_IN_SECONDS,
        )
    except SupervisorTimeout as timeout_error:
        raise CommandError(
            f"{timeout_error}. The change can still be applied. Run `normalbox status`, and see"
            f" {lifecycle.supervisor_log_path(ws)}"
        ) from None
    if list_forwards:
        for forward in ForwardReply.from_message(reply).forwards:
            print(forward)
    return exit_statuses.SUCCESS


def _parse_port(text: str) -> int:
    """Returns the port number that `text` holds.

    Does not check the range of the port. Raises argparse.ArgumentTypeError
    when `text` is not made of ASCII digits.
    """
    if not (text.isascii() and text.isdigit()):
        raise argparse.ArgumentTypeError(f"{text!r} is not a port number")
    return int(text)


def _parse_forward(text: str) -> Forward:
    """Returns the forward that `text` holds in the form `[<host-port>:]<box-port>`.

    Raises argparse.ArgumentTypeError when `text` does not have the form.
    """
    host_text, separator, box_text = text.rpartition(":")
    try:
        box_port = _parse_port(box_text)
        host_port = _parse_port(host_text) if separator else box_port
    except argparse.ArgumentTypeError:
        raise argparse.ArgumentTypeError(
            f"{text!r} does not have the form [HOST_PORT:]BOX_PORT"
        ) from None
    return Forward(host_port=host_port, box_port=box_port)


def _add_start_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--rebuild", action="store_true", help="build the images without the cache")
    parser.add_argument(
        "--open",
        action="store_true",
        dest="open_window",
        help="open a window of the app after the start, also when the workspace already runs",
    )


def _add_forward_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-c",
        "--create",
        action="append",
        default=[],
        type=_parse_forward,
        metavar="[HOST_PORT:]BOX_PORT",
        help="forward HOST_PORT on 127.0.0.1 of the host to BOX_PORT on 127.0.0.1 of the box."
        " HOST_PORT is BOX_PORT when it is omitted",
    )
    parser.add_argument(
        "-d",
        "--delete",
        action="append",
        default=[],
        type=_parse_port,
        metavar="HOST_PORT",
        help="delete the forward from HOST_PORT",
    )
    parser.add_argument("-D", "--delete-all", action="store_true", help="delete every forward")
    parser.add_argument(
        "-l", "--list", action="store_true", help="list the forwards after the change"
    )


def _build_forward_change(args: argparse.Namespace) -> ForwardChange:
    return ForwardChange(
        delete_all=args.delete_all,
        host_ports_to_delete=tuple(args.delete),
        forwards_to_create=tuple(args.create),
    )


@dataclass(frozen=True, kw_only=True)
class _Invocation:
    """What a subcommand runs with."""

    ws: Workspace
    trust: Trust
    feature_registry: FeatureRegistry
    args: argparse.Namespace


@dataclass(frozen=True, kw_only=True)
class _Subcommand:
    help: str
    run: Callable[[_Invocation], int]
    add_options: Callable[[argparse.ArgumentParser], None] | None = None


_SUBCOMMANDS = {
    "start": _Subcommand(
        help="builds the images, starts the containers and returns when the app is ready",
        run=lambda invocation: _start(
            invocation.ws,
            trust=invocation.trust,
            feature_registry=invocation.feature_registry,
            rebuild=invocation.args.rebuild,
            open_window=invocation.args.open_window,
        ),
        add_options=_add_start_options,
    ),
    "restart": _Subcommand(
        help="stops the workspace if it runs, and starts it",
        run=lambda invocation: _restart(
            invocation.ws,
            trust=invocation.trust,
            feature_registry=invocation.feature_registry,
            rebuild=invocation.args.rebuild,
            open_window=invocation.args.open_window,
        ),
        add_options=_add_start_options,
    ),
    "stop": _Subcommand(
        help="closes the windows and cleans up, also after a failed run",
        run=lambda invocation: _stop(
            invocation.ws, trust=invocation.trust, feature_registry=invocation.feature_registry
        ),
    ),
    "status": _Subcommand(
        help="shows whether the workspace runs. The status is"
        f" {exit_statuses.NOT_RUNNING} when it does not run",
        run=lambda invocation: _status(
            ws=invocation.ws, feature_registry=invocation.feature_registry
        ),
    ),
    "open": _Subcommand(
        help="opens a window of the app of a running workspace",
        run=lambda invocation: _open(invocation.ws),
    ),
    "forward": _Subcommand(
        help="changes the forwards of ports from the host to a running workspace. It applies"
        " -D, -d and -c in this order, and changes nothing when a part fails",
        run=lambda invocation: _forward(
            ws=invocation.ws,
            change=_build_forward_change(invocation.args),
            list_forwards=invocation.args.list,
        ),
        add_options=_add_forward_options,
    ),
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="normalbox",
        description="Starts and stops a workspace, opens windows of its app, and forwards"
        " its ports to the host.",
    )
    workspace_parser = argparse.ArgumentParser(add_help=False)
    workspace_parser.add_argument("dir", help="the directory of the workspace")
    subparsers = parser.add_subparsers(required=True)
    for name, subcommand in _SUBCOMMANDS.items():
        subparser = subparsers.add_parser(name, parents=[workspace_parser], help=subcommand.help)
        if subcommand.add_options is not None:
            subcommand.add_options(subparser)
        subparser.set_defaults(run=subcommand.run)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Runs the command and returns the exit status."""
    args = _build_parser().parse_args(argv)
    try:
        # TODO: Add the custom features that the host defines in
        # ~/.config/normalbox/features/, and check that each of them has a
        # valid name that no other feature has.
        feature_registry = BUILTIN_REGISTRY
        trust = load_trust(feature_registry)
        ws = Workspace(trust.find_grant(args.dir))
        return args.run(
            _Invocation(ws=ws, trust=trust, feature_registry=feature_registry, args=args)
        )
    except CommandError as error:
        say(str(error), file=sys.stderr)
        return exit_statuses.FAILURE
    except KeyboardInterrupt:
        # A command that changes the workspace ignores interrupts in its
        # cleanup, and the start passes them to the supervisor. An interrupt
        # here therefore leaves no partial cleanup.
        return exit_statuses.INTERRUPTED
