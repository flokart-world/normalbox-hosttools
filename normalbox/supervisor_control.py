"""Carries the requests of the commands of normalbox to the supervisor of a workspace.

The supervisor listens on a unix socket in the runtime directory of the
workspace. Only the Unix user of the host can enter that directory. Each
connection carries 1 request and then 1 reply. Each of them is a JSON
object on 1 line. The module also defines the requests and the replies, so
that both sides read them from 1 place.
"""

import dataclasses
import fcntl
import json
import os
import socket
import socketserver
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Self

from .errors import CommandError
from .files import PRIVATE_FILE_MODE, make_private_directory
from .forward import Forward, ForwardChange
from .workspace import Workspace

CONTROL_SOCKET_NAME = "control.sock"
_SERVER_LOCK_NAME = "control.lock"
_MAX_MESSAGE_BYTES = 65536
_RECEIVE_SIZE = 4096
_MESSAGE_END = b"\n"
_LISTEN_BACKLOG = 8
_IO_TIMEOUT_IN_SECONDS = 5
_ACCEPT_RETRY_DELAY_IN_SECONDS = 1
_COMMAND_KEY = "command"
_CHANGE_KEY = "change"
_ERROR_KEY = "error"

ControlMessage = dict


class SupervisorUnreachable(Exception):
    """Raised when no supervisor listens on the socket of a workspace."""


class SupervisorTimeout(CommandError):
    """Raised when the supervisor does not reply in time."""


class ControlServerExists(Exception):
    """Raised when another server of a workspace exists."""


class ControlCommand(StrEnum):
    """A request that a command of normalbox sends to the supervisor."""

    STATUS = "status"
    OPEN = "open"
    STOP = "stop"
    FORWARD = "forward"


class WorkspaceState(StrEnum):
    """The state of a workspace that a supervisor holds."""

    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"


def build_request(command: ControlCommand) -> ControlMessage:
    """Returns the message of a request of `command`."""
    return {_COMMAND_KEY: command}


def parse_command(request: ControlMessage) -> ControlCommand:
    """Returns the command of `request`.

    Raises ValueError when the request names no known command.
    """
    name = request.get(_COMMAND_KEY)
    try:
        return ControlCommand(name)
    except ValueError:
        raise ValueError(f"unknown command {name!r}") from None


def build_forward_request(change: ForwardChange) -> ControlMessage:
    """Returns the message of a forward request that carries `change`."""
    return {**build_request(ControlCommand.FORWARD), _CHANGE_KEY: dataclasses.asdict(change)}


def _parse_forwards(items: list[dict]) -> tuple[Forward, ...]:
    return tuple(Forward(**item) for item in items)


def parse_forward_change(request: ControlMessage) -> ForwardChange:
    """Returns the change that the forward request `request` carries.

    Both ends of the socket come from this module, so the request is not
    checked.
    """
    change = request[_CHANGE_KEY]
    return ForwardChange(
        **{
            **change,
            "host_ports_to_delete": tuple(change["host_ports_to_delete"]),
            "forwards_to_create": _parse_forwards(change["forwards_to_create"]),
        }
    )


def build_error_reply(text: str) -> ControlMessage:
    """Returns the message of a reply that reports the error `text`."""
    return {_ERROR_KEY: text}


def find_error(reply: ControlMessage) -> str | None:
    """Returns the error that `reply` reports, or None when it reports none."""
    return reply.get(_ERROR_KEY)


@dataclass(frozen=True, kw_only=True)
class WarningSummary:
    """The warnings that a supervisor gave since the start."""

    count: int
    last: str | None


class _Reply:
    """Converts a reply, which is a dataclass, to its message and back.

    Both ends of the socket come from this module, so a message is not
    checked. A message of another form raises an exception.
    """

    def to_message(self) -> ControlMessage:
        """Returns the message of the reply."""
        return dataclasses.asdict(self)

    @classmethod
    def from_message(cls, message: ControlMessage) -> Self:
        """Returns the reply that `message` holds."""
        return cls(**message)


@dataclass(frozen=True, kw_only=True)
class StatusReply(_Reply):
    """The reply to a status request."""

    state: WorkspaceState
    # The name of the feature whose app the run started.
    app_name: str
    port: int
    started_at: str | None
    chrome_running: bool
    warnings: WarningSummary
    # In the order of the host ports. The forwards are empty until the
    # workspace runs.
    forwards: tuple[Forward, ...]

    @classmethod
    def from_message(cls, message: ControlMessage) -> Self:
        return cls(
            **{
                **message,
                "state": WorkspaceState(message["state"]),
                "warnings": WarningSummary(**message["warnings"]),
                "forwards": _parse_forwards(message["forwards"]),
            }
        )


@dataclass(frozen=True)
class OpenReply(_Reply):
    """The reply to an open request."""

    warnings: WarningSummary

    @classmethod
    def from_message(cls, message: ControlMessage) -> Self:
        return cls(warnings=WarningSummary(**message["warnings"]))


@dataclass(frozen=True)
class StopReply(_Reply):
    """The reply to a stop request.

    The supervisor sends this reply after the cleanup.

    The workspace has stopped also when a step of the stop failed.
    """

    all_steps_succeeded: bool


@dataclass(frozen=True)
class ForwardReply(_Reply):
    """The reply to a forward request."""

    # The forwards right after the change, in the order of the host ports.
    forwards: tuple[Forward, ...]

    @classmethod
    def from_message(cls, message: ControlMessage) -> Self:
        return cls(forwards=_parse_forwards(message["forwards"]))


def control_socket_path(ws: Workspace) -> Path:
    """Returns the path of the socket of the supervisor of `ws`."""
    return ws.runtime_dir / CONTROL_SOCKET_NAME


def _send_message(message: ControlMessage, *, sock: socket.socket) -> None:
    sock.sendall(json.dumps(message).encode() + _MESSAGE_END)


def _receive_message(sock: socket.socket) -> ControlMessage:
    """Returns the message that the peer sends on `sock`.

    Raises ConnectionError when the peer closes the connection before the
    end of the message, ValueError when the message is too long or is not a
    JSON object, and OSError when the socket cannot be read.
    """
    data = b""
    while not data.endswith(_MESSAGE_END):
        chunk = sock.recv(_RECEIVE_SIZE)
        if not chunk:
            raise ConnectionError("the connection closed before the end of the message")
        data += chunk
        if len(data) > _MAX_MESSAGE_BYTES:
            raise ValueError(f"the message is longer than {_MAX_MESSAGE_BYTES} bytes")
    message = json.loads(data)
    if not isinstance(message, dict):
        raise ValueError("the message is not a JSON object")
    return message


def send_request_to_supervisor(
    request: ControlMessage, *, ws: Workspace, timeout_in_seconds: float
) -> ControlMessage:
    """Sends `request` to the supervisor of `ws`, and returns the reply.

    `timeout_in_seconds` limits each wait for the socket.

    Raises SupervisorUnreachable when no supervisor listens on the socket.
    Raises CommandError when the socket cannot be used, or when the
    supervisor does not reply in time or closes the connection first. A
    reply that is not valid raises its ValueError unchanged, because the
    supervisor uses this module, and such a reply indicates a bug.
    """
    path = control_socket_path(ws)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_in_seconds)
        try:
            sock.connect(os.fspath(path))
        # A supervisor that was killed leaves its socket, and a connection to
        # that socket is refused.
        except (FileNotFoundError, ConnectionRefusedError):
            raise SupervisorUnreachable() from None
        except OSError as connect_error:
            raise CommandError(f"cannot connect to {path}: {connect_error}") from None
        try:
            _send_message(request, sock=sock)
            return _receive_message(sock)
        except TimeoutError:
            raise SupervisorTimeout(f"the supervisor of {ws.name} did not reply in time") from None
        except OSError as reply_error:
            raise CommandError(
                f"no reply from the supervisor of {ws.name}: {reply_error}"
            ) from None


class ControlConnection:
    """A connection that carries 1 request to the supervisor."""

    def __init__(self, sock: socket.socket) -> None:
        self._socket = sock
        self._socket.settimeout(_IO_TIMEOUT_IN_SECONDS)

    def read_request(self) -> ControlMessage:
        """Returns the request.

        Raises ConnectionError, ValueError or OSError when no valid request
        arrives in time.
        """
        return _receive_message(self._socket)

    def reply(self, message: ControlMessage) -> None:
        """Sends the reply.

        Raises OSError when the socket cannot be written.
        """
        _send_message(message, sock=self._socket)


def _take_server_lock(path: Path) -> int:
    """Takes the lock at `path` for a server, and returns its descriptor.

    Raises ControlServerExists when another server holds the lock, and
    OSError when the lock cannot be taken.
    """
    lock_fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, PRIVATE_FILE_MODE)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        raise ControlServerExists(f"another server holds {path}") from None
    except BaseException:
        os.close(lock_fd)
        raise
    return lock_fd


class ControlServer(socketserver.ThreadingUnixStreamServer):
    """The socket on which the supervisor of a workspace listens.

    serve_forever gives each connection to `handle` in a thread of its own,
    and closes the connection after `handle` returns. serve_forever gives
    the first error of each series of failed accepts to
    `report_accept_error`, and then tries the next accept. server_close
    waits until each of the threads ends, and removes the socket.

    Only 1 server of a workspace may exist at a time. Each server holds a
    lock from its constructor to server_close, so the constructor refuses to
    start while another server exists, also in another process. The holder
    of the lock removes the socket that a killed server left.
    """

    request_queue_size = _LISTEN_BACKLOG

    def _release_lock(self) -> None:
        # A failed bind runs both server_close and the cleanup of the
        # constructor, so this method can run 2 times.
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def __init__(
        self,
        *,
        ws: Workspace,
        handle: Callable[[ControlConnection], None],
        report_accept_error: Callable[[OSError], None],
    ) -> None:
        """Listens on the socket of `ws`.

        Raises ControlServerExists when another server of `ws` exists, and
        OSError when the lock or the socket cannot be created.
        """
        self._path = control_socket_path(ws)
        self._handle = handle
        self._report_accept_error = report_accept_error
        self._accept_failing = False
        make_private_directory(self._path.parent)
        self._lock_fd = _take_server_lock(self._path.parent / _SERVER_LOCK_NAME)
        try:
            self._path.unlink(missing_ok=True)
            super().__init__(os.fspath(self._path), socketserver.BaseRequestHandler)
        except BaseException:
            self._release_lock()
            raise

    # BaseServer._handle_request_noblock of socketserver returns without a
    # report when get_request raises OSError (Python 3.13).
    def get_request(self) -> tuple[socket.socket, object]:
        try:
            accepted = super().get_request()
        except OSError as accept_error:
            # The cause of the error, such as a lack of descriptors, can last,
            # and report_accept_error must then get 1 call for the cause, not
            # 1 call for each retry.
            if not self._accept_failing:
                self._accept_failing = True
                self._report_accept_error(accept_error)
            # While the cause lasts, the next accept would fail at once. The
            # wait also delays a shutdown by up to this time.
            time.sleep(_ACCEPT_RETRY_DELAY_IN_SECONDS)
            raise
        self._accept_failing = False
        return accepted

    # The connection goes to `handle` and not to a handler class, so that the
    # state of the supervisor stays in 1 object.
    def finish_request(self, request: socket.socket, client_address: object) -> None:
        self._handle(ControlConnection(request))

    def server_close(self) -> None:
        super().server_close()
        self._path.unlink(missing_ok=True)
        self._release_lock()
