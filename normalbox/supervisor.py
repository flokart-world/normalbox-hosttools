"""Answers the control requests of a supervisor, and keeps the Chromes that the answers start."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime

from . import browser
from .control import (
    ControlCommand,
    ControlConnection,
    ControlMessage,
    ControlServer,
    ControlServerExists,
    ForwardReply,
    OpenReply,
    StatusReply,
    StopReply,
    WarningSummary,
    WorkspaceState,
    build_error_reply,
    control_socket_path,
    parse_command,
    parse_forward_change,
)
from .errors import CommandError
from .features.base import App
from .forward import ForwardRegistry
from .workspace import Workspace

_CHROME_CLOSE_TIMEOUT_IN_SECONDS = 10
_SHUTDOWN_POLL_INTERVAL_IN_SECONDS = 0.5


def _build_starting_text(ws: Workspace) -> str:
    """Returns the text that refuses a request because `ws` is starting."""
    return f"{ws.name} is starting. Try again later."


def _build_stopping_text(ws: Workspace) -> str:
    """Returns the text that refuses a request because `ws` is stopping."""
    return f"{ws.name} is stopping"


class _EditorChromeRegistry:
    """Holds each Chrome that the supervisor started until it exits, so that a stop can close it."""

    def __init__(self, ws: Workspace, *, warn: Callable[[str], None]) -> None:
        self._ws = ws
        self._warn = warn
        self._chromes_lock = threading.Lock()
        self._chromes: set[browser.EditorChrome] = set()
        self._start_window: Callable[[], browser.EditorChrome] | None = None
        self._closed = False

    def any_running(self) -> bool:
        with self._chromes_lock:
            return bool(self._chromes)

    def _wait_for(self, editor_chrome: browser.EditorChrome) -> None:
        try:
            editor_chrome.wait()
        except CommandError as exit_error:
            self._warn(str(exit_error))
        finally:
            with self._chromes_lock:
                self._chromes.discard(editor_chrome)

    def _close(self, editor_chrome: browser.EditorChrome) -> bool:
        """Closes `editor_chrome`, and returns whether it exited in time.

        A failure becomes a warning.
        """
        orphan_window_warning = browser.build_orphan_window_warning(self._ws.name)
        try:
            if editor_chrome.close(timeout_in_seconds=_CHROME_CLOSE_TIMEOUT_IN_SECONDS):
                return True
        except Exception as close_error:
            self._warn(
                f"cannot close Chrome of {self._ws.name}: {close_error!r}. {orphan_window_warning}"
            )
            return False
        self._warn(
            f"Chrome of {self._ws.name} did not exit in {_CHROME_CLOSE_TIMEOUT_IN_SECONDS}"
            f" seconds, so normalbox ended its process. {orphan_window_warning}"
        )
        return False

    def accept_windows(
        self,
        launcher: browser.ChromeLauncher,
        *,
        app: App,
        port: int,
        before_open: Callable[[str], None],
    ) -> None:
        """Lets open start Chrome with `launcher` and a window of `app` on `port`."""

        def start_window() -> browser.EditorChrome:
            return browser.start_editor_window(
                launcher, app=app, port=port, before_open=before_open, warn=self._warn
            )

        with self._chromes_lock:
            self._start_window = start_window

    def open(self) -> None:
        """Starts Chrome with a window of the editor, and keeps the Chrome until it exits.

        Raises CommandError when Chrome cannot start, before accept_windows,
        or after close_all.
        """
        with self._chromes_lock:
            if self._closed:
                raise CommandError(_build_stopping_text(self._ws))
            start_window = self._start_window
        if start_window is None:
            raise CommandError(_build_starting_text(self._ws))
        # The start can take a long time, and the lock would delay a status
        # and a stop for that time.
        editor_chrome = start_window()
        with self._chromes_lock:
            closed_during_start = self._closed
            if not closed_during_start:
                self._chromes.add(editor_chrome)
        if closed_during_start:
            # close_all has run without this Chrome. The wait releases what
            # the start of the Chrome holds.
            self._close(editor_chrome)
            self._wait_for(editor_chrome)
            raise CommandError(_build_stopping_text(self._ws))
        threading.Thread(target=self._wait_for, args=(editor_chrome,), daemon=True).start()

    def close_all(self) -> bool:
        """Closes each Chrome, and makes open fail from then on.

        Returns whether each Chrome exited in time. A failure with 1 Chrome
        becomes a warning, and the others are still closed.
        """
        with self._chromes_lock:
            self._closed = True
            editor_chromes = list(self._chromes)
        results = [self._close(editor_chrome) for editor_chrome in editor_chromes]
        return all(results)


class SupervisorContext:
    """Holds the state of the run of a supervisor, and answers the requests on its socket."""

    def __init__(
        self,
        ws: Workspace,
        *,
        port: int,
        request_stop: Callable[[], None],
        print_warning: Callable[[str], None],
    ) -> None:
        """Starts to answer on the socket of `ws` in the state STARTING.

        `request_stop` must start the stop of the workspace, and that stop must
        call SupervisorContext.stop. Otherwise each stop request waits for its
        reply without an end. The context calls `request_stop` from a thread of
        its server, and calls it 1 time at most. The caller calls stop, and not
        this class, because the caller must prepare the process for the stop
        first. For example, it ignores the stop signals, so that the cleanup
        runs to the end.

        Raises CommandError when the socket cannot be created.
        """
        self._ws = ws
        self._port = port
        self._request_stop = request_stop
        self._print_warning = print_warning
        self._warning_lock = threading.Lock()
        self._warnings = WarningSummary(count=0, last=None)
        self._state_lock = threading.Lock()
        self._state = WorkspaceState.STARTING
        self._started_at: datetime | None = None
        self._forward_registry: ForwardRegistry | None = None
        self._editor_chromes = _EditorChromeRegistry(ws, warn=self.warn)
        self._stop_requested = False
        self._stopped = threading.Event()
        self._all_steps_succeeded = False
        try:
            self._server = ControlServer(
                ws,
                handle=self._handle_and_report_failure,
                report_accept_error=lambda accept_error: self.warn(
                    f"cannot accept a request: {accept_error}"
                ),
            )
        except (OSError, ControlServerExists) as listen_error:
            raise CommandError(
                f"cannot listen on {control_socket_path(ws)}: {listen_error}"
            ) from None
        self._reply_builders: dict[ControlCommand, Callable[[], ControlMessage]] = {
            ControlCommand.STATUS: self._describe,
            ControlCommand.OPEN: self._open,
        }
        threading.Thread(target=self._serve, daemon=True).start()

    def warn(self, message: str) -> None:
        """Counts the warning `message` for the status, and gives it to `print_warning`.

        Any thread can call this method.
        """
        with self._warning_lock:
            self._warnings = WarningSummary(count=self._warnings.count + 1, last=message)
        self._print_warning(message)

    def _request_stop_once(self) -> None:
        with self._state_lock:
            first = not self._stop_requested
            self._stop_requested = True
        if first:
            self._request_stop()

    def _read_warning_summary(self) -> WarningSummary:
        with self._warning_lock:
            return self._warnings

    def _describe(self) -> ControlMessage:
        warnings = self._read_warning_summary()
        with self._state_lock:
            state = self._state
            started_at = self._started_at.isoformat() if self._started_at else None
            forward_registry = self._forward_registry
        return StatusReply(
            state=state,
            app_name=self._ws.grant.flavor.app_name,
            port=self._port,
            started_at=started_at,
            chrome_running=self._editor_chromes.any_running(),
            warnings=warnings,
            forwards=() if forward_registry is None else forward_registry.snapshot(),
        ).to_message()

    def _open(self) -> ControlMessage:
        try:
            self._editor_chromes.open()
        except CommandError as open_error:
            return build_error_reply(str(open_error))
        return OpenReply(warnings=self._read_warning_summary()).to_message()

    def _forward(self, request: ControlMessage) -> ControlMessage:
        change = parse_forward_change(request)
        with self._state_lock:
            state = self._state
            forward_registry = self._forward_registry
        if state == WorkspaceState.STOPPING:
            return build_error_reply(_build_stopping_text(self._ws))
        if forward_registry is None:
            return build_error_reply(_build_starting_text(self._ws))
        try:
            forwards = forward_registry.apply(change)
        except CommandError as change_error:
            return build_error_reply(str(change_error))
        return ForwardReply(forwards=forwards).to_message()

    def _serve(self) -> None:
        try:
            self._server.serve_forever(poll_interval=_SHUTDOWN_POLL_INTERVAL_IN_SECONDS)
        # Without the server, no command can reach the supervisor, so the
        # workspace stops.
        except Exception as serve_error:
            self.warn(f"stopping {self._ws.name}, because its server ended: {serve_error!r}")
            self._request_stop_once()

    def _dispatch(self, connection: ControlConnection) -> None:
        """Replies to the request of `connection`."""
        request = connection.read_request()
        try:
            command = parse_command(request)
        except ValueError as command_error:
            connection.reply(build_error_reply(str(command_error)))
            return
        if command == ControlCommand.STOP:
            self._request_stop_once()
            self._stopped.wait()
            connection.reply(StopReply(all_steps_succeeded=self._all_steps_succeeded).to_message())
            return
        if command == ControlCommand.FORWARD:
            connection.reply(self._forward(request))
            return
        build_reply = self._reply_builders[command]
        connection.reply(build_reply())

    def _handle_and_report_failure(self, connection: ControlConnection) -> None:
        """Answers the request of `connection`, and warns of a failure in place of raising it."""
        try:
            self._dispatch(connection)
        except Exception as request_error:
            self.warn(f"cannot answer a request: {request_error!r}")

    def enter_running(
        self,
        *,
        launcher: browser.ChromeLauncher,
        app: App,
        before_open: Callable[[str], None],
        forward_registry: ForwardRegistry,
    ) -> None:
        """Moves to the state RUNNING.

        In the state RUNNING, an open request starts Chrome with `launcher` and
        a window of `app`, a forward request changes `forward_registry`, and a
        status request lists the forwards of `forward_registry`. The profile of
        `launcher` must hold the token that `app` accepts.
        """
        self._editor_chromes.accept_windows(
            launcher, app=app, port=self._port, before_open=before_open
        )
        with self._state_lock:
            self._started_at = datetime.now(UTC)
            self._state = WorkspaceState.RUNNING
            self._forward_registry = forward_registry

    def stop(self, clean_up: Callable[[], bool]) -> bool:
        """Stops the workspace with the cleanup `clean_up`, and stops answering.

        `clean_up` must return whether it succeeded. Returns whether each
        Chrome exited in time and `clean_up` succeeded, and each stop request
        gets the same result. An open request and a forward request fail from
        the start of the method. Each Chrome that the supervisor started is
        closed before `clean_up` runs.
        """
        with self._state_lock:
            self._state = WorkspaceState.STOPPING
        try:
            chromes_closed = self._editor_chromes.close_all()
            self._all_steps_succeeded = clean_up() and chromes_closed
        finally:
            self._stopped.set()
            self._server.shutdown()
            self._server.server_close()
        return self._all_steps_succeeded
