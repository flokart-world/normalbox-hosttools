"""The `normalbox` command.

`normalbox start` starts the workspace in a supervisor, which runs in a
child process that daemon.py starts. The supervisor keeps the workspace
running after `normalbox start` returns. The other subcommands send their
requests to the supervisor through control.py.
"""

import argparse
import contextlib
import fcntl
import os
import shutil
import signal
import struct
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from . import browser
from .callback_relay import BoxProcess, CallbackRelayRegistry
from .commands import capture_compose, run_checked, run_compose
from .compose import build_plan_draft, remove_plan_files, write_plan
from .config import Config, Feature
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
from .daemon import STOP_SIGNALS, StartCompletion, start_daemon
from .dind import stop_dind_containers
from .editor import token_url
from .errors import CommandError
from .files import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE, make_private_directory, write_atomically
from .image import base_build_command, layer_build_command
from .paths import make_app_state_home
from .releases import (
    NGINX_HISTORY_FILE_NAME,
    EditorRelease,
    EditorReleaseSource,
    ImageHistory,
    NginxImageSource,
)
from .supervisor import Supervisor
from .trust import TRUST_FILE_NAME, Trust, load_trust
from .workspace import NORMALBOX_DIR_NAME, Workspace

# FIXME: Move the lifecycle of a workspace, which includes the main thread of
# the supervisor process, to its own module, so that this module only parses
# the arguments and sends the requests. That module must also run the stop
# that a stop request starts, so that no caller has to pair the request_stop
# of Supervisor with a call of Supervisor.stop. It must also run the profile
# setup as a step of its own, so that the method of Supervisor that now runs
# the setup only starts to accept windows.

_READY_TIMEOUT_IN_SECONDS = 600
_READY_POLL_INTERVAL_IN_SECONDS = 2
_READY_REQUEST_TIMEOUT_IN_SECONDS = 5
_STOP_SCRIPT_TIMEOUT_IN_SECONDS = 120
_SHORT_COMMAND_TIMEOUT_IN_SECONDS = 30
# Ctrl+C cannot interrupt the commands, so a command that hangs in the
# cleanup is ended by this deadline.
_CLEANUP_COMMAND_TIMEOUT_IN_SECONDS = 300
# An open request waits until Chrome starts, which can take tens of seconds.
_SUPERVISOR_REQUEST_TIMEOUT_IN_SECONDS = 60
# The supervisor replies to a stop after the cleanup, so this limit covers
# the steps of the stop. Each step has a limit, such as
# _CLEANUP_COMMAND_TIMEOUT_IN_SECONDS, but the number of the Chromes and of
# the relays changes the sum, so this limit leaves a margin.
_STOP_REPLY_TIMEOUT_IN_SECONDS = 1200
_LOCK_RELEASE_TIMEOUT_IN_SECONDS = 30
_LOCK_POLL_INTERVAL_IN_SECONDS = 0.2
_MAX_LOCK_ATTEMPTS = 2
# struct flock of fcntl(2): l_type, l_whence, l_start, l_len and l_pid, in
# the native layout. On 64-bit Linux with Python 3.13, F_OFD_GETLK and
# F_OFD_SETLK accepted this layout.
_FLOCK_FORMAT = "hhqqi"
_LOCK_FILE_NAME = "lock"
_BOX_LOG_FILE_NAME = "box.log"
_SUPERVISOR_LOG_FILE_NAME = "supervisor.log"
_BOX_CHECK_INTERVAL_IN_SECONDS = 30
_BUILD_CONTEXT_PREFIX = ".context-"
_DOCKERFILE_NAME = "Dockerfile"
_STOP_SCRIPT_NAME = "stop.sh"
_BOX_SERVICE = "box"
_SUCCESS_STATUS = 0
_FAILURE_STATUS = 1
# The status that `systemctl status` gives for a unit that does not run.
_NOT_RUNNING_STATUS = 3
# 128 + SIGINT, the status that a shell gives to a command that SIGINT stops.
_INTERRUPTED_STATUS = 130


class _StopRequested(Exception):
    """Raised by a signal handler to run the cleanup."""


def _say(message: str, *, file: IO[str] | None = None) -> None:
    # After the terminal is closed, a write to it fails, and the cleanup
    # that runs then must continue.
    with contextlib.suppress(OSError):
        print(f"normalbox: {message}", file=file or sys.stdout, flush=True)


def _warn(message: str) -> None:
    _say(f"warning: {message}", file=sys.stderr)


def _pack_whole_file_lock(lock_type: int) -> bytes:
    # l_start 0 and l_len 0 cover the whole file, and an OFD lock must have
    # l_pid 0 (fcntl(2)).
    return struct.pack(_FLOCK_FORMAT, lock_type, os.SEEK_SET, 0, 0, 0)


@contextlib.contextmanager
def _hold_lock(ws: Workspace) -> Iterator[bool]:
    """Takes the lock of `ws` for the `with` block, and yields whether it was taken.

    The lock is not taken when another process holds it.
    """
    make_private_directory(ws.runtime_dir)
    with open(ws.runtime_dir / _LOCK_FILE_NAME, "w") as lock_file:
        try:
            # An open file description lock stays with a forked child, and
            # can be queried without taking it.
            fcntl.fcntl(lock_file, fcntl.F_OFD_SETLK, _pack_whole_file_lock(fcntl.F_WRLCK))
        except (BlockingIOError, PermissionError):
            yield False
            return
        yield True


def _ignore_stop_signals() -> None:
    # The cleanup must finish even when the person presses Ctrl+C again or
    # closes the terminal.
    for sig in STOP_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)


def _install_signal_handlers() -> None:
    def handler(signum, frame):
        # A second signal before the cleanup would end the stop without the
        # cleanup.
        _ignore_stop_signals()
        raise _StopRequested()

    signal.signal(signal.SIGHUP, handler)
    signal.signal(signal.SIGTERM, handler)


def _build_images(ws: Workspace, config: Config, release: EditorRelease, *, rebuild: bool) -> None:
    # The Docker client follows a symbolic link in the path of the build
    # context and of the Dockerfile (Docker Buildx v0.39.1), and an AI can
    # make such a link at any time. The build therefore reads a copy that
    # only this user can write.
    make_private_directory(ws.runtime_dir)
    with tempfile.TemporaryDirectory(dir=ws.runtime_dir, prefix=_BUILD_CONTEXT_PREFIX) as name:
        context_dir = Path(name)
        ws.copy_normalbox_dir(context_dir)
        dockerfile = context_dir / _DOCKERFILE_NAME
        if not dockerfile.is_file():
            raise CommandError(f"{ws.root / NORMALBOX_DIR_NAME / _DOCKERFILE_NAME} does not exist")
        run_checked(
            base_build_command(ws, dockerfile=dockerfile, context_dir=context_dir, no_cache=rebuild)
        )
    with layer_build_command(ws, config, release, no_cache=rebuild) as command:
        run_checked(command)


def _running_box_id(ws: Workspace) -> str | None:
    """Returns the id of the container of the box of `ws`, or None when the box does not run.

    Raises CommandError when Compose fails.
    """
    output = capture_compose(
        ws.project,
        ["ps", "-q", "--status", "running", _BOX_SERVICE],
        timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    return output.strip() or None


def _box_running(ws: Workspace) -> bool:
    """Returns whether the box of `ws` runs.

    Raises CommandError when Compose fails.
    """
    return _running_box_id(ws) is not None


def _open_box_process(ws: Workspace) -> BoxProcess:
    """Returns the main process of the box of `ws`.

    Raises CommandError when the box does not run, or when Compose or Docker
    fails.
    """
    container_id = _running_box_id(ws)
    if container_id is None:
        raise CommandError("the box does not run")
    return BoxProcess.open(container_id, timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _editor_responds(port: int, token: str) -> bool:
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        # The check uses the address that the port is published on, because
        # localhost can resolve to ::1 first.
        status = opener.open(
            token_url(port, token, host="127.0.0.1"),
            timeout=_READY_REQUEST_TIMEOUT_IN_SECONDS,
        ).status
    except urllib.error.HTTPError as http_error:
        status = http_error.code
    except OSError:
        return False
    # On VS Code 1.148.0, serve-web returned 202 while it downloaded the
    # server, and then a redirect to the workbench.
    return status in (200, 302)


def _save_box_log(ws: Workspace) -> Path:
    """Saves the log of the box in the state directory, and returns the path of the file.

    Raises CommandError when the log cannot be read or written.
    """
    log = capture_compose(
        ws.project,
        ["logs", "--no-color", _BOX_SERVICE],
        timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    path = ws.state_dir / _BOX_LOG_FILE_NAME
    try:
        make_private_directory(ws.state_dir)
        # The log holds whatever the box printed, which can include the
        # token.
        write_atomically(path, log, mode=PRIVATE_FILE_MODE)
    except OSError as write_error:
        raise CommandError(f"cannot write {path}: {write_error}") from None
    return path


def _wait_ready(ws: Workspace, port: int, token: str) -> None:
    deadline = time.monotonic() + _READY_TIMEOUT_IN_SECONDS
    _say("waiting for the editor")
    while time.monotonic() < deadline:
        if _editor_responds(port, token):
            return
        if not _box_running(ws):
            # The cleanup removes the container and its log, so the log is
            # saved first.
            try:
                log_note = f"See its log in {_save_box_log(ws)}"
            except CommandError as save_error:
                log_note = f"Its log cannot be saved: {save_error}"
            raise CommandError(f"the container stopped. {log_note}")
        time.sleep(_READY_POLL_INTERVAL_IN_SECONDS)
    raise CommandError("the editor did not start in time")


def _run_stop_script(ws: Workspace) -> None:
    # The script runs in the box, so it cannot run when the box has stopped.
    # The step after it stops the containers on dind in any case.
    if not _box_running(ws):
        return
    stop_script = f"{ws.container_root}/{NORMALBOX_DIR_NAME}/{_STOP_SCRIPT_NAME}"
    args = [
        "exec",
        "-T",
        _BOX_SERVICE,
        "bash",
        "-c",
        'if [ -f "$1" ]; then cd "$2" && bash "$1"; fi',
        "bash",
        stop_script,
        ws.container_root,
    ]
    # The services on dind are defined by files that the AI can write. Those
    # files are used only inside the container, because the Compose client
    # reads build contexts on the machine that runs it.
    run_compose(ws.project, args, timeout_in_seconds=_STOP_SCRIPT_TIMEOUT_IN_SECONDS)


def _stop_granted_dind(ws: Workspace, trust: Trust) -> None:
    if trust.dind_root is None:
        raise CommandError(f"{TRUST_FILE_NAME} has no dind_root")
    stop_dind_containers(
        ws.name, trust.dind_root, timeout_in_seconds=_CLEANUP_COMMAND_TIMEOUT_IN_SECONDS
    )


def _remove_build_contexts(ws: Workspace) -> None:
    # A run that is killed during the build leaves its copy.
    for context_dir in ws.runtime_dir.glob(f"{_BUILD_CONTEXT_PREFIX}*"):
        # The copy keeps the modes of the directories, and rmtree cannot
        # empty a directory without the write permission.
        for directory, _, _ in os.walk(context_dir):
            os.chmod(directory, PRIVATE_DIR_MODE)
        shutil.rmtree(context_dir)


def _run_cleanup_step(description: str, step: Callable[[], None]) -> bool:
    """Runs `step`, and returns whether it succeeded.

    A failure becomes a warning, so that the later steps still run.
    """
    try:
        step()
    except (CommandError, OSError) as step_error:
        _warn(f"cannot {description}: {step_error}")
        return False
    return True


def _cleanup(ws: Workspace, config: Config, trust: Trust) -> bool:
    """Removes the files and the containers of a run, and returns whether every step succeeded."""
    _say("cleaning up")
    # The files hold the tokens. They are removed first, so that a cleanup
    # that stops in a later step leaves no token.
    steps: list[tuple[str, Callable[[], None]]] = [
        ("remove the files of the run", lambda: remove_plan_files(ws)),
        ("remove the token", ws.remove_token),
        ("remove the launch page", lambda: browser.remove_launch_page(ws)),
        ("remove the copies of the build context", lambda: _remove_build_contexts(ws)),
    ]
    if Feature.DIND in config.features:
        steps.append((f"run {_STOP_SCRIPT_NAME}", lambda: _run_stop_script(ws)))
        steps.append(
            (
                "stop the containers on dind",
                lambda: _stop_granted_dind(ws, trust),
            )
        )
    steps.append(
        (
            "remove the containers",
            lambda: run_compose(
                ws.project,
                ["down", "--remove-orphans"],
                timeout_in_seconds=_CLEANUP_COMMAND_TIMEOUT_IN_SECONDS,
            ),
        )
    )
    results = [_run_cleanup_step(description, step) for description, step in steps]
    return all(results)


def _down_locked(ws: Workspace, trust: Trust) -> int:
    try:
        config = ws.load_config()
        config_loaded = True
    except CommandError as config_error:
        _warn(f"{config_error}. Cleaning up without dind.")
        config = Config()
        config_loaded = False
    _ignore_stop_signals()
    cleaned = _cleanup(ws, config, trust)
    # Without the configuration, the steps of dind were skipped, so the
    # cleanup is not complete.
    return _SUCCESS_STATUS if cleaned and config_loaded else _FAILURE_STATUS


def _lock_is_free(ws: Workspace) -> bool:
    """Returns whether no process holds the lock of `ws` at the time of the call.

    The check does not take the lock.
    """
    try:
        with open(ws.runtime_dir / _LOCK_FILE_NAME) as lock_file:
            holder = fcntl.fcntl(lock_file, fcntl.F_OFD_GETLK, _pack_whole_file_lock(fcntl.F_WRLCK))
    except FileNotFoundError:
        return True
    lock_type, *_ = struct.unpack(_FLOCK_FORMAT, holder)
    return lock_type == fcntl.F_UNLCK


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
        if _lock_is_free(ws):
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


def _ignore_link(url: str) -> None:
    pass


def _request_own_stop() -> None:
    """Sends SIGTERM to this process, which stops the workspace."""
    os.kill(os.getpid(), signal.SIGTERM)


def _watch_box(ws: Workspace, *, warn: Callable[[str], None]) -> None:
    """Checks the box of `ws` until a stop request ends the call, and warns 1 time when it stops.

    A failure of the check becomes a warning too, 1 time for each kind.
    """
    reported: set[str] = set()
    while True:
        time.sleep(_BOX_CHECK_INTERVAL_IN_SECONDS)
        try:
            problem = None if _box_running(ws) else f"the box of {ws.name} has stopped"
        except CommandError as check_error:
            problem = f"cannot check the box of {ws.name}: {check_error}"
        # The status shows the count of the warnings, which a repeated
        # warning would inflate.
        if problem is not None and problem not in reported:
            reported.add(problem)
            warn(problem)


def _supervisor_log_path(ws: Workspace) -> Path:
    return ws.state_dir / _SUPERVISOR_LOG_FILE_NAME


@dataclass(frozen=True)
class _StartSpec:
    ws: Workspace
    trust: Trust
    config: Config
    port: int
    rebuild: bool


def _supervise(spec: _StartSpec, *, completion: StartCompletion) -> int:
    """Starts the workspace, completes the start with `completion`, and serves until a stop.

    Returns the exit status. Raises CommandError when the start fails, after
    the cleanup.
    """
    ws, trust, config, port = spec.ws, spec.trust, spec.config, spec.port
    _install_signal_handlers()
    supervisor: Supervisor | None = None
    relays: CallbackRelayRegistry | None = None
    ready = False
    try:
        supervisor = Supervisor(ws, port=port, request_stop=_request_own_stop, print_warning=_warn)
        token = ws.issue_token()
        draft = build_plan_draft(ws, config, trust=trust, port=port)
        now = datetime.now(UTC)
        release = EditorReleaseSource(cooldown=trust.cooldown.vscode, now=now).select()
        plan = draft.finish(
            nginx_image_source=NginxImageSource(
                cooldown=trust.cooldown.nginx,
                history=ImageHistory(make_app_state_home() / NGINX_HISTORY_FILE_NAME),
                now=now,
            ),
        )
        for warning in plan.warnings:
            _warn(warning)
        _build_images(ws, config, release, rebuild=spec.rebuild)
        if plan.relay_image is not None:
            # The image must be on the host before a callback arrives, but
            # Compose pulls only the images of its services.
            run_checked(["docker", "pull", "--quiet", plan.relay_image])
        compose_file = write_plan(ws, plan)
        run_compose(ws.project, ["-f", str(compose_file), "up", "-d", "--remove-orphans"])
        _wait_ready(ws, port, token)
        launcher = browser.prepare_launcher(ws)
        before_open = _ignore_link
        if plan.relay_image is not None:
            relays = CallbackRelayRegistry(
                origins=ws.grant.callback_origins,
                image=plan.relay_image,
                open_box=lambda: _open_box_process(ws),
                warn=supervisor.warn,
            )
            before_open = relays.start_relay_for
        supervisor.set_up_profile_and_accept_windows(
            launcher=launcher, token=token, before_open=before_open
        )
        completion.move_output_and_report_ready()
        ready = True
        _say(f"{ws.name} is ready on 127.0.0.1:{port}")
        _watch_box(ws, warn=supervisor.warn)
    except (_StopRequested, KeyboardInterrupt):
        _say("stopping", file=sys.stderr)
    finally:
        _ignore_stop_signals()

        def close_relays_and_clean_up() -> bool:
            # Compose does not manage the sidecars of the relays, so the
            # relays end them before the cleanup.
            relays_closed = relays is None or _run_cleanup_step(
                "close the relays of the callbacks", relays.close
            )
            return _cleanup(ws, config, trust) and relays_closed

        all_steps_succeeded = (
            close_relays_and_clean_up()
            if supervisor is None
            else supervisor.stop(close_relays_and_clean_up)
        )
    if not all_steps_succeeded:
        return _FAILURE_STATUS
    # A start that a stop request ended did not start the workspace.
    return _SUCCESS_STATUS if ready else _INTERRUPTED_STATUS


def _run_as_owner_or_ask_owner(
    ws: Workspace, *, if_lock_taken: Callable[[], int], if_lock_not_taken: Callable[[], int]
) -> int:
    """Runs `if_lock_taken` when this process takes the lock of `ws`, or `if_lock_not_taken`.

    Returns the status that the callable returns.

    Raises _SilentSupervisorError when a process holds the lock and no
    supervisor answers. Raises CommandError when no attempt takes the lock or
    reaches the supervisor.
    """
    for _ in range(_MAX_LOCK_ATTEMPTS):
        with _hold_lock(ws) as locked:
            if locked:
                return if_lock_taken()
        try:
            return if_lock_not_taken()
        # No supervisor answers and the lock is free, so the holder of the
        # lock has released it after this process tried to take it.
        except _NotRunningError:
            continue
    raise CommandError(f"cannot take the lock of {ws.name}. Try again later.")


def _say_warnings(ws: Workspace, warnings: WarningSummary) -> None:
    """Tells the user about the warnings of the supervisor of `ws`, and says nothing without one."""
    if warnings.last is not None:
        _say(
            f"the supervisor of {ws.name} has given warnings since the start. The count is"
            f" {warnings.count}, and the last one is {warnings.last!r}. See"
            f" {_supervisor_log_path(ws)} for each one.",
            file=sys.stderr,
        )


def _report_already_running(ws: Workspace) -> int:
    status = _request_status(ws)
    if status.state != WorkspaceState.RUNNING:
        raise CommandError(f"{ws.name} is {status.state}. Try again later.")
    _say(f"{ws.name} is already running")
    _say_warnings(ws, status.warnings)
    return _SUCCESS_STATUS


def _start(ws: Workspace, trust: Trust, *, rebuild: bool) -> int:
    config = ws.load_config()
    port = ws.reserve_port()
    spec = _StartSpec(ws=ws, trust=trust, config=config, port=port, rebuild=rebuild)

    def serve(completion: StartCompletion) -> int:
        try:
            return _supervise(spec, completion=completion)
        except CommandError as error:
            _say(str(error), file=sys.stderr)
            return _FAILURE_STATUS

    def start_supervisor() -> int:
        # The child keeps the lock that this process holds until the child
        # exits, which is after its cleanup.
        child_exit_status = start_daemon(
            serve, log_path=_supervisor_log_path(ws), failure_status=_FAILURE_STATUS
        )
        if child_exit_status is not None:
            return child_exit_status
        _say(f"{ws.name} is ready. Open a window with `normalbox open`.")
        _say(f"The log of the supervisor is in {_supervisor_log_path(ws)}")
        return _SUCCESS_STATUS

    return _run_as_owner_or_ask_owner(
        ws, if_lock_taken=start_supervisor, if_lock_not_taken=lambda: _report_already_running(ws)
    )


def _wait_for_lock_release(ws: Workspace) -> None:
    """Waits until no process holds the lock of `ws`.

    Raises CommandError when the lock is not released in time.
    """
    deadline = time.monotonic() + _LOCK_RELEASE_TIMEOUT_IN_SECONDS
    while not _lock_is_free(ws):
        if time.monotonic() >= deadline:
            raise CommandError(f"the supervisor of {ws.name} did not exit in time")
        time.sleep(_LOCK_POLL_INTERVAL_IN_SECONDS)


def _find_leftover(ws: Workspace) -> str | None:
    """Returns what a run of `ws` left, or None when it left nothing.

    When the containers cannot be listed, the result says so, because they
    may remain.
    """
    try:
        containers = capture_compose(
            ws.project, ["ps", "-a", "-q"], timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS
        )
    except CommandError as list_error:
        return f"the containers cannot be listed: {list_error}"
    # The cleanup removes the files of the run first, and the containers
    # last. A cleanup that stopped therefore leaves containers. A run that
    # was killed before the containers started leaves the token.
    if containers.strip():
        return "a run left containers"
    if ws.token_path.exists():
        return "a run left files"
    return None


def _stop_supervisor(ws: Workspace) -> int:
    """Asks the supervisor of `ws` to stop, and returns the exit status.

    Raises _NotRunningError when no supervisor runs.
    """
    _say(f"stopping {ws.name}")
    try:
        reply = _request(ws, ControlCommand.STOP, timeout_in_seconds=_STOP_REPLY_TIMEOUT_IN_SECONDS)
    except SupervisorTimeout as timeout_error:
        raise CommandError(
            f"{timeout_error}. The cleanup can still run. Run `normalbox status`, and see"
            f" {_supervisor_log_path(ws)}"
        ) from None
    all_steps_succeeded = StopReply.from_message(reply).all_steps_succeeded
    _wait_for_lock_release(ws)
    if not all_steps_succeeded:
        raise CommandError(f"{ws.name} stopped with problems. See {_supervisor_log_path(ws)}")
    _say(f"{ws.name} stopped")
    return _SUCCESS_STATUS


def _stop(ws: Workspace, trust: Trust) -> int:
    def clean_up_leftover() -> int:
        leftover = _find_leftover(ws)
        if leftover is None:
            _say(f"{ws.name} is not running")
            return _SUCCESS_STATUS
        # Each step of the cleanup runs even when Docker fails, so the files
        # are removed also when the containers cannot be listed.
        _say(f"{ws.name} is not running, but {leftover}")
        _warn(browser.build_orphan_window_warning(ws.name))
        return _down_locked(ws, trust)

    return _run_as_owner_or_ask_owner(
        ws, if_lock_taken=clean_up_leftover, if_lock_not_taken=lambda: _stop_supervisor(ws)
    )


def _restart(ws: Workspace, trust: Trust, *, rebuild: bool) -> int:
    status = _stop(ws, trust)
    if status != _SUCCESS_STATUS:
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
    return "responds" if _editor_responds(status.port, token) else "does not respond"


def _describe_stopped(ws: Workspace) -> str:
    leftover = _find_leftover(ws)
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
    print(f"  log: {_supervisor_log_path(ws)}")
    return _SUCCESS_STATUS


def _status(ws: Workspace) -> int:
    # The status does not take the lock, so that it cannot make a start or
    # a stop fail.
    try:
        return _print_status(ws)
    except _NotRunningError:
        print(_describe_stopped(ws))
        return _NOT_RUNNING_STATUS
    except _SilentSupervisorError:
        print(f"{ws.name}: starting or stopping")
        return _SUCCESS_STATUS


def _open(ws: Workspace) -> int:
    reply = OpenReply.from_message(
        _request(ws, ControlCommand.OPEN, timeout_in_seconds=_SUPERVISOR_REQUEST_TIMEOUT_IN_SECONDS)
    )
    _say_warnings(ws, reply.warnings)
    return _SUCCESS_STATUS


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
        f" {_NOT_RUNNING_STATUS} when it does not run",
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
        _say(str(error), file=sys.stderr)
        return _FAILURE_STATUS
    except KeyboardInterrupt:
        # A command that changes the workspace ignores interrupts in its
        # cleanup, and the start passes them to the supervisor. An interrupt
        # here therefore leaves no partial cleanup.
        return _INTERRUPTED_STATUS
