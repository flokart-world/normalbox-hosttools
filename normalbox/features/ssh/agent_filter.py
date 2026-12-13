"""Filters the requests of the box to an ssh-agent of the host.

The filter passes only the requests that list the keys and that sign. It
answers each request of another type with a failure, and the agent does
not receive that request.
"""

import contextlib
import enum
import os
import socket
import threading
import traceback
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from ...errors import CommandError
from ...files import PRIVATE_FILE_MODE
from ...terminal_text import quote_untrusted_path
from ..base import Worker

# The message types that RFC 9987 defines in section 8.
_REQUEST_IDENTITIES = 11
_SIGN_REQUEST = 13
_EXTENSION = 27
_FAILURE = 5

_PASSED_TYPES = frozenset({_REQUEST_IDENTITIES, _SIGN_REQUEST})
_LENGTH_SIZE_IN_BYTES = 4
_FAILURE_MESSAGE = (1).to_bytes(_LENGTH_SIZE_IN_BYTES, "big") + bytes([_FAILURE])
# ssh-agent of OpenSSH 10.0p2 ends a connection that sends a longer message
# (AGENT_MAX_LEN in ssh-agent.c).
_MAX_MESSAGE_LENGTH_IN_BYTES = 256 * 1024
# A program in the box chooses the number of its connections, and each
# connection takes a thread of the supervisor and a connection of the agent.
_MAX_CONNECTIONS = 32
_ACCEPT_RETRY_INTERVAL_IN_SECONDS = 1
_CONNECT_TIMEOUT_IN_SECONDS = 30


class _InvalidLengthError(Exception):
    def __init__(self, length: int) -> None:
        super().__init__(length)
        self.length = length


def _receive_exactly(sock: socket.socket, size: int) -> bytes | None:
    """Returns the next `size` bytes from `sock`, or None when the peer ended before them."""
    chunks = []
    remaining = size
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _receive_message(sock: socket.socket) -> bytes | None:
    """Returns the next message from `sock` with its length field, or None when the peer ended.

    Raises _InvalidLengthError when the message has no type or is longer
    than the limit.
    """
    length_field = _receive_exactly(sock, _LENGTH_SIZE_IN_BYTES)
    if length_field is None:
        return None
    length = int.from_bytes(length_field, "big")
    if not 1 <= length <= _MAX_MESSAGE_LENGTH_IN_BYTES:
        raise _InvalidLengthError(length)
    body = _receive_exactly(sock, length)
    return None if body is None else length_field + body


def _shut_down(sockets: Iterable[socket.socket]) -> None:
    for sock in sockets:
        sock.shutdown(socket.SHUT_RDWR)


class _ProblemKind(enum.Enum):
    INVALID_LENGTH_FROM_BOX = enum.auto()
    FAILURE_OF_AGENT = enum.auto()
    UNREACHABLE_AGENT = enum.auto()
    CONNECTION_OVER_LIMIT = enum.auto()
    ACCEPT_FAILURE = enum.auto()
    UNEXPECTED_ERROR = enum.auto()


class _Reporter:
    """Gives the warnings of the filter to `warn`, each of them once.

    A warning that repeats tells nothing new.
    """

    def __init__(self, warn: Callable[[str], None]) -> None:
        self._warn = warn
        self._lock = threading.Lock()
        self._refused_types: set[int] = set()
        self._reported_kinds: set[_ProblemKind] = set()

    def _warn_with_subject(self, predicate: str) -> None:
        self._warn(f"the filter of the ssh-agent {predicate}")

    def warn_of_refused_type(self, message_type: int) -> None:
        # ssh of OpenSSH 10.0p2 sends the extension session-bind@openssh.com
        # before each authentication with the agent, so a warning of it would
        # appear in each run.
        if message_type == _EXTENSION:
            return
        with self._lock:
            if message_type in self._refused_types:
                return
            self._refused_types.add(message_type)
        self._warn_with_subject(f"refused a request of the type {message_type} from a client")

    def warn_once(self, problem: str, *, kind: _ProblemKind) -> None:
        """Warns of `problem`, unless the reporter warned of a problem of `kind` before.

        `problem` continues a sentence whose subject is the filter.
        """
        with self._lock:
            if kind in self._reported_kinds:
                return
            self._reported_kinds.add(kind)
        self._warn_with_subject(problem)

    def suppress(self, kind: _ProblemKind) -> None:
        """Makes warn_once give no warning of `kind` from then on."""
        with self._lock:
            self._reported_kinds.add(kind)


class _ConnectionRegistry:
    """Holds the sockets of each open connection, so that end_all can end the connections."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sockets: set[socket.socket] = set()
        self._ending = False

    @contextlib.contextmanager
    def hold(
        self, *, client_connection: socket.socket, agent_connection: socket.socket
    ) -> Iterator[None]:
        sockets = {client_connection, agent_connection}
        with self._lock:
            self._sockets |= sockets
            # end_all has run without these sockets.
            if self._ending:
                _shut_down(sockets)
        try:
            yield
        finally:
            with self._lock:
                self._sockets -= sockets

    def end_all(self) -> None:
        """Ends each connection, so that its thread returns."""
        with self._lock:
            self._ending = True
            _shut_down(self._sockets)


class _ConnectionRelay:
    """Serves the connections of the clients, each with its own connection to the agent."""

    def __init__(
        self, *, agent_socket: Path, reporter: _Reporter, registry: _ConnectionRegistry
    ) -> None:
        self._agent_socket = agent_socket
        self._reporter = reporter
        self._registry = registry

    def _receive_request(self, client_connection: socket.socket) -> bytes | None:
        """Returns the next request of `client_connection`, or None when the connection must end."""
        try:
            return _receive_message(client_connection)
        except _InvalidLengthError as invalid_length:
            self._reporter.warn_once(
                "ended a connection from a client, because a message"
                f" had the length {invalid_length.length}",
                kind=_ProblemKind.INVALID_LENGTH_FROM_BOX,
            )
        except OSError:
            # A client can end its connection at any time.
            pass
        return None

    def _ask_agent(self, *, agent_connection: socket.socket, request: bytes) -> bytes | None:
        """Returns the answer of the agent to `request`, or None when the connection must end."""
        try:
            agent_connection.sendall(request)
            reply = _receive_message(agent_connection)
        except _InvalidLengthError as invalid_length:
            problem = f"sent a message of the length {invalid_length.length}"
        except OSError as agent_error:
            problem = f"failed: {agent_error}"
        else:
            if reply is not None:
                return reply
            problem = "ended the connection before its answer"
        self._reporter.warn_once(
            "ended a connection from a client, because the agent"
            f" {quote_untrusted_path(self._agent_socket)} {problem}",
            kind=_ProblemKind.FAILURE_OF_AGENT,
        )
        return None

    def _answer_requests(
        self, *, client_connection: socket.socket, agent_connection: socket.socket
    ) -> None:
        while (request := self._receive_request(client_connection)) is not None:
            message_type = request[_LENGTH_SIZE_IN_BYTES]
            if message_type in _PASSED_TYPES:
                reply = self._ask_agent(agent_connection=agent_connection, request=request)
                if reply is None:
                    return
            else:
                self._reporter.warn_of_refused_type(message_type)
                reply = _FAILURE_MESSAGE
            try:
                client_connection.sendall(reply)
            except OSError:
                return

    def serve(self, client_connection: socket.socket) -> None:
        """Answers the requests of `client_connection` until 1 of the 2 connections ends."""
        with (
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as agent_connection,
            self._registry.hold(
                client_connection=client_connection, agent_connection=agent_connection
            ),
        ):
            # Without a limit, a connect to a socket with a full queue waits
            # indefinitely.
            agent_connection.settimeout(_CONNECT_TIMEOUT_IN_SECONDS)
            try:
                agent_connection.connect(os.fspath(self._agent_socket))
            except OSError as connect_error:
                self._reporter.warn_once(
                    f"cannot connect to {quote_untrusted_path(self._agent_socket)}:"
                    f" {connect_error}",
                    kind=_ProblemKind.UNREACHABLE_AGENT,
                )
                return
            # An agent can wait for the user before it answers.
            agent_connection.settimeout(None)
            self._answer_requests(
                client_connection=client_connection, agent_connection=agent_connection
            )


class _Listener:
    """Accepts the connections of the clients, and serves each in its own thread."""

    def __init__(
        self,
        *,
        filter_socket: Path,
        relay: _ConnectionRelay,
        registry: _ConnectionRegistry,
        reporter: _Reporter,
    ) -> None:
        """Starts to accept connections on the new socket `filter_socket`.

        Raises CommandError when it cannot.
        """
        self._relay = relay
        self._registry = registry
        self._reporter = reporter
        self._connection_slots = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        self._threads: list[threading.Thread] = []
        self._stopping = threading.Event()
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._accept_thread = threading.Thread(target=self._accept_connections, daemon=True)
        try:
            self._socket.bind(os.fspath(filter_socket))
            # The agent gives the use of its keys to each client, so only the
            # Unix user of the host may connect.
            os.chmod(filter_socket, PRIVATE_FILE_MODE)
            self._socket.listen()
            self._accept_thread.start()
        except (OSError, RuntimeError) as start_error:
            self._socket.close()
            raise CommandError(
                f"cannot start the filter on {quote_untrusted_path(filter_socket)}: {start_error}"
            ) from None

    def _warn_of_unexpected_error(self, error: Exception) -> None:
        self._reporter.warn_once(
            f"failed on a connection: {error!r}", kind=_ProblemKind.UNEXPECTED_ERROR
        )
        # A later error can be another defect, so the log gets each of them.
        traceback.print_exception(error)

    def _serve_connection(self, client_connection: socket.socket) -> None:
        try:
            with client_connection:
                self._relay.serve(client_connection)
        # An exception here is a defect of the filter. Without the warning,
        # only the log of the supervisor shows it.
        except Exception as serve_error:
            self._warn_of_unexpected_error(serve_error)
        finally:
            self._connection_slots.release()

    def _start_connection(self, client_connection: socket.socket) -> None:
        if not self._connection_slots.acquire(blocking=False):
            self._reporter.warn_once(
                "refused a connection from a client, because the"
                f" limit of its connections is {_MAX_CONNECTIONS}",
                kind=_ProblemKind.CONNECTION_OVER_LIMIT,
            )
            client_connection.close()
            return
        thread = threading.Thread(target=self._serve_connection, args=(client_connection,))
        try:
            thread.start()
        except RuntimeError as start_error:
            self._connection_slots.release()
            client_connection.close()
            self._warn_of_unexpected_error(start_error)
            return
        self._threads = [*(other for other in self._threads if other.is_alive()), thread]

    def _accept_connections(self) -> None:
        while not self._stopping.is_set():
            try:
                client_connection, _ = self._socket.accept()
            except OSError as accept_error:
                if self._stopping.is_set():
                    return
                self._reporter.warn_once(
                    f"cannot accept a connection from a client: {accept_error}",
                    kind=_ProblemKind.ACCEPT_FAILURE,
                )
                # The same failure can repeat immediately, for example when
                # the process has no free file descriptor.
                self._stopping.wait(_ACCEPT_RETRY_INTERVAL_IN_SECONDS)
                continue
            try:
                self._start_connection(client_connection)
            # An exception that ends this thread leaves a socket that accepts
            # no connection, and a client gets no answer.
            except Exception as start_error:
                client_connection.close()
                self._warn_of_unexpected_error(start_error)

    def close(self) -> None:
        """Stops accepting connections, and ends the connections.

        Returns after the threads of the listener ended.
        """
        self._stopping.set()
        # On Linux 6.18, the shutdown of a socket that listens ends an accept
        # that waits on the socket.
        self._socket.shutdown(socket.SHUT_RDWR)
        self._accept_thread.join()
        # The end of a connection to the agent is no failure of the agent
        # from here on.
        self._reporter.suppress(_ProblemKind.FAILURE_OF_AGENT)
        self._registry.end_all()
        for thread in self._threads:
            thread.join()
        self._socket.close()


class AgentFilter(Worker):
    def __init__(self, *, exposed: Path, original: Path, warn: Callable[[str], None]) -> None:
        self._exposed = exposed
        self._original = original
        self._warn = warn

    def __enter__(self) -> None:
        reporter = _Reporter(self._warn)
        registry = _ConnectionRegistry()
        self._listener = _Listener(
            filter_socket=self._exposed,
            relay=_ConnectionRelay(
                agent_socket=self._original, reporter=reporter, registry=registry
            ),
            registry=registry,
            reporter=reporter,
        )

    def __exit__(self, *exception_details: object) -> None:
        self._listener.close()
