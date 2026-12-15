import threading
from collections.abc import Callable
from datetime import UTC, datetime

from .app_chrome_owner import AppChromeGone, AppChromeOwner
from .errors import CommandError
from .forward import ForwardRegistry
from .supervisor_control import (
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
from .terminal_text import quote_untrusted_path
from .workspace import Workspace

_MAX_SUMMARIZED_WARNING_LENGTH = 1000
_SHUTDOWN_POLL_INTERVAL_IN_SECONDS = 0.5


def _build_starting_text(ws: Workspace) -> str:
    return f"{ws.name} is starting. Try again later."


def _build_stopping_text(ws: Workspace) -> str:
    return f"{ws.name} is stopping"


def _shorten_for_summary(warning: str) -> str:
    if len(warning) <= _MAX_SUMMARIZED_WARNING_LENGTH:
        return warning
    omitted = len(warning) - _MAX_SUMMARIZED_WARNING_LENGTH
    return (
        f"{warning[:_MAX_SUMMARIZED_WARNING_LENGTH]}... The log holds {omitted} more character(s)."
    )


class SupervisorContext:
    def _read_warning_summary(self) -> WarningSummary:
        with self._warning_lock:
            return self._warnings

    def _describe(self) -> ControlMessage:
        warnings = self._read_warning_summary()
        with self._state_lock:
            state = self._state
            started_at = self._started_at.isoformat() if self._started_at else None
            app_chrome_owner = self._app_chrome_owner
            forward_registry = self._forward_registry
        return StatusReply(
            state=state,
            app_name=self._ws.grant.flavor.app_name,
            gateway_port=self._gateway_port,
            started_at=started_at,
            chrome_running=app_chrome_owner is not None and app_chrome_owner.any_running(),
            warnings=warnings,
            forwards=() if forward_registry is None else forward_registry.snapshot(),
        ).to_message()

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

    def _request_stop_once(self) -> None:
        with self._state_lock:
            is_first_request = not self._stop_requested
            self._stop_requested = True
        if is_first_request:
            self._request_stop()

    def _dispatch(self, connection: ControlConnection) -> None:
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

    def warn(self, message: str) -> None:
        """Counts the warning `message` for the status, and gives it to `print_warning`.

        Any thread can call this method.
        """
        with self._warning_lock:
            self._warnings = WarningSummary(
                count=self._warnings.count + 1, last=_shorten_for_summary(message)
            )
        self._print_warning(message)

    def _handle_and_report_failure(self, connection: ControlConnection) -> None:
        try:
            self._dispatch(connection)
        except Exception as request_error:
            self.warn(f"cannot answer a request: {request_error!r}")

    def _open(self) -> ControlMessage:
        with self._state_lock:
            state = self._state
            app_chrome_owner = self._app_chrome_owner
        if state == WorkspaceState.STOPPING:
            return build_error_reply(_build_stopping_text(self._ws))
        if app_chrome_owner is None:
            return build_error_reply(_build_starting_text(self._ws))
        try:
            app_chrome_owner.open_window()
        except AppChromeGone:
            return build_error_reply(_build_stopping_text(self._ws))
        except CommandError as open_error:
            return build_error_reply(str(open_error))
        return OpenReply(warnings=self._read_warning_summary()).to_message()

    def _serve(self) -> None:
        try:
            self._server.serve_forever(poll_interval=_SHUTDOWN_POLL_INTERVAL_IN_SECONDS)
        # Without the server, no command can reach the supervisor, so the
        # workspace stops.
        except Exception as serve_error:
            self.warn(f"stopping {self._ws.name}, because its server ended: {serve_error!r}")
            self._request_stop_once()

    def __init__(
        self,
        *,
        ws: Workspace,
        gateway_port: int,
        request_stop: Callable[[], None],
        print_warning: Callable[[str], None],
    ) -> None:
        """Starts to answer on the socket of `ws` in the state STARTING.

        `request_stop` must start the stop of the workspace, and that stop must
        call SupervisorContext.stop. Otherwise each stop request waits for its
        reply without an end. The context calls `request_stop` from a thread of
        its server, and calls it at most once. The caller calls stop, and not
        this class, because the caller must prepare the process for the stop
        first. For example, it ignores the stop signals, so that the cleanup
        runs to the end.
        """
        self._ws = ws
        self._gateway_port = gateway_port
        self._request_stop = request_stop
        self._print_warning = print_warning
        self._warning_lock = threading.Lock()
        self._warnings = WarningSummary(count=0, last=None)
        self._state_lock = threading.Lock()
        self._state = WorkspaceState.STARTING
        self._started_at: datetime | None = None
        self._forward_registry: ForwardRegistry | None = None
        self._app_chrome_owner: AppChromeOwner | None = None
        self._stop_requested = False
        self._stopped = threading.Event()
        self._all_steps_succeeded = False
        try:
            self._server = ControlServer(
                ws=ws,
                handle=self._handle_and_report_failure,
                report_accept_error=lambda accept_error: self.warn(
                    f"cannot accept a request: {accept_error}"
                ),
            )
        except (OSError, ControlServerExists) as listen_error:
            raise CommandError(
                f"cannot listen on {quote_untrusted_path(control_socket_path(ws))}: {listen_error}"
            ) from None
        self._reply_builders: dict[ControlCommand, Callable[[], ControlMessage]] = {
            ControlCommand.STATUS: self._describe,
            ControlCommand.OPEN: self._open,
        }
        threading.Thread(target=self._serve, daemon=True).start()

    def enter_running(
        self,
        *,
        app_chrome_owner: AppChromeOwner,
        forward_registry: ForwardRegistry,
    ) -> None:
        """Moves to the state RUNNING.

        The context opens each window with `app_chrome_owner`. The profile of
        its Chrome processes must hold the token that the app accepts.
        """
        with self._state_lock:
            self._app_chrome_owner = app_chrome_owner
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
            app_chrome_owner = self._app_chrome_owner
        try:
            chromes_closed = app_chrome_owner is None or app_chrome_owner.close_all()
            self._all_steps_succeeded = clean_up() and chromes_closed
        finally:
            self._stopped.set()
            self._server.shutdown()
            self._server.server_close()
        return self._all_steps_succeeded
