"""The `normalbox` command."""

import argparse
import contextlib
import fcntl
import os
import shutil
import signal
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from . import browser
from .callback_relay import BoxProcess, CallbackRelayRegistry
from .commands import capture_compose, run_checked, run_compose
from .compose import build_plan_draft, remove_plan_files, write_plan
from .config import Config, Feature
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
from .trust import TRUST_FILE_NAME, Trust, load_trust
from .workspace import NORMALBOX_DIR_NAME, Workspace

_READY_TIMEOUT_IN_SECONDS = 600
_READY_POLL_INTERVAL_IN_SECONDS = 2
_READY_REQUEST_TIMEOUT_IN_SECONDS = 5
_STOP_SCRIPT_TIMEOUT_IN_SECONDS = 120
_SHORT_COMMAND_TIMEOUT_IN_SECONDS = 30
# Ctrl+C cannot interrupt the commands, so a command that hangs in the
# cleanup is ended by this deadline.
_CLEANUP_COMMAND_TIMEOUT_IN_SECONDS = 300
_LOCK_FILE_NAME = "lock"
_BOX_LOG_FILE_NAME = "box.log"
_BUILD_CONTEXT_PREFIX = ".context-"
_DOCKERFILE_NAME = "Dockerfile"
_STOP_SCRIPT_NAME = "stop.sh"
_BOX_SERVICE = "box"
_SUCCESS_STATUS = 0
_FAILURE_STATUS = 1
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


@contextlib.contextmanager
def _hold_lock(ws: Workspace) -> Iterator[bool]:
    """Takes the lock of `ws` for the `with` block, and yields whether it was taken.

    The lock is not taken when another run holds it.
    """
    make_private_directory(ws.runtime_dir)
    with open(ws.runtime_dir / _LOCK_FILE_NAME, "w") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _install_signal_handlers() -> None:
    def handler(signum, frame):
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
        (
            "remove the launch page and the profile setup marker",
            lambda: browser.remove_profile_setup_files(ws),
        ),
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


def _ignore_stop_signals() -> None:
    # The cleanup must finish even when the person presses Ctrl+C again or
    # closes the terminal.
    for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.SIG_IGN)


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


def _down(ws: Workspace, trust: Trust) -> int:
    with _hold_lock(ws) as locked:
        if not locked:
            raise CommandError(f"{ws.name} is running. Close its window to stop it.")
        return _down_locked(ws, trust)


def _open_another_window(ws: Workspace, port: int) -> int:
    try:
        token = ws.token_path.read_text()
    except FileNotFoundError:
        token = None
    # The other run writes the token file before the editor starts, and
    # removes it when it cleans up.
    if token is None or not _editor_responds(port, token):
        raise CommandError(f"{ws.name} is starting or stopping. Try again later.")
    # Another run owns the containers. Chrome passes the request for a
    # window to the running browser of the profile and then exits, so this
    # run does not wait, and the other run does the cleanup.
    browser.open_another_window(ws, port=port)
    _say(f"{ws.name} is already running. Opened another window.")
    return _SUCCESS_STATUS


def _ignore_link(url: str) -> None:
    pass


def _run_locked(ws: Workspace, *, trust: Trust, config: Config, port: int, rebuild: bool) -> int:
    _install_signal_handlers()
    relays: CallbackRelayRegistry | None = None
    try:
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
        _build_images(ws, config, release, rebuild=rebuild)
        if plan.relay_image is not None:
            # The image must be on the host before a callback arrives, but
            # Compose pulls only the images of its services.
            run_checked(["docker", "pull", "--quiet", plan.relay_image])
        compose_file = write_plan(ws, plan)
        run_compose(ws.project, ["-f", str(compose_file), "up", "-d", "--remove-orphans"])
        _wait_ready(ws, port, token)
        _say(f"{ws.name} is ready on 127.0.0.1:{port}. Close the window to stop.")
        before_open = _ignore_link
        if plan.relay_image is not None:
            relays = CallbackRelayRegistry(
                origins=ws.grant.callback_origins,
                image=plan.relay_image,
                open_box=lambda: _open_box_process(ws),
                warn=_warn,
            )
            before_open = relays.start_relay_for
        browser.run_editor_window(ws, port=port, token=token, before_open=before_open, warn=_warn)
    except (_StopRequested, KeyboardInterrupt):
        _say("stopping", file=sys.stderr)
    finally:
        _ignore_stop_signals()
        # Compose does not manage the sidecars of the relays, so the relays
        # end them before the cleanup.
        relays_closed = relays is None or _run_cleanup_step(
            "close the relays of the callbacks", relays.close
        )
        cleaned = _cleanup(ws, config, trust)
    return _SUCCESS_STATUS if relays_closed and cleaned else _FAILURE_STATUS


def _run(ws: Workspace, trust: Trust, *, rebuild: bool) -> int:
    config = ws.load_config()
    port = ws.reserve_port()
    with _hold_lock(ws) as locked:
        if not locked:
            return _open_another_window(ws, port)
        return _run_locked(ws, trust=trust, config=config, port=port, rebuild=rebuild)


def main(argv: list[str] | None = None) -> int:
    """Runs the command and returns the exit status."""
    parser = argparse.ArgumentParser(
        prog="normalbox",
        description="Starts a workspace, opens its editor and cleans up when"
        " the editor window is closed.",
    )
    parser.add_argument("dir", help="the directory of the workspace")
    parser.add_argument(
        "--down", action="store_true", help="only clean up a workspace that a failed run left"
    )
    parser.add_argument("--rebuild", action="store_true", help="build the images without the cache")
    args = parser.parse_args(argv)
    try:
        trust = load_trust()
        ws = Workspace(trust.find_grant(args.dir))
        if args.down:
            return _down(ws, trust)
        return _run(ws, trust, rebuild=args.rebuild)
    except CommandError as error:
        _say(str(error), file=sys.stderr)
        return _FAILURE_STATUS
    except KeyboardInterrupt:
        # _run cleans up after an interrupt that comes after it takes the
        # lock, and the cleanup ignores interrupts. An interrupt here
        # therefore leaves no partial cleanup.
        return _INTERRUPTED_STATUS
