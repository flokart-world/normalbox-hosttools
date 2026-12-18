"""Relays each connection of the profile of a workspace to the proxy of the app gateway.

The proxy reads HTTP. The relay of this module listens on the loopback
interface of the host. It forwards the bytes of a connection to the proxy,
and it reads no HTTP of that connection. It also writes no HTTP. When it
does not forward a connection, it closes the connection and sends no answer.
"""

import contextlib
import functools
import socket
import socketserver
import sys
import threading
import traceback
from collections.abc import Callable

from ..app_endpoint import AppEndpoint
from ..errors import CommandError
from ..event_conjunction import EventConjunction
from .proxy import connection as proxy_connection

_CONDITION_TIMEOUT_IN_SECONDS = 30
_CHUNK_SIZE_IN_BYTES = 65536
_SHUTDOWN_POLL_INTERVAL_IN_SECONDS = 0.5
_REPEATED_FAILURE_NOTE = "The app gateway does not repeat this warning until the failure ends"


class _FailureStreak:
    """The failures of 1 step of the connections that no success of that step separates.

    Gives a warning to `warn` only for the first failure of each streak. Any
    thread can call the methods.
    """

    def __init__(self, warn: Callable[[str], None]) -> None:
        self._warn = warn
        self._lock = threading.Lock()
        self._is_open = False

    def record_failure(self, text: str) -> None:
        with self._lock:
            if self._is_open:
                return
            self._is_open = True
        self._warn(f"{text} {_REPEATED_FAILURE_NOTE}")

    def end(self) -> None:
        """Ends the streak, because the step succeeded."""
        with self._lock:
            self._is_open = False


class _Handler(socketserver.BaseRequestHandler):
    """Relays 1 connection of a client to the proxy, or refuses it."""

    def __init__(
        self,
        request: socket.socket,
        client_address: object,
        server: socketserver.BaseServer,
        *,
        proxy_socket_address: tuple[str, int],
        condition: EventConjunction,
        unmet_condition_explanation: str,
        unmet_condition_streak: _FailureStreak,
        proxy_connect_failure_streak: _FailureStreak,
    ) -> None:
        # The constructor of the base class calls handle, so the fields must
        # exist before it runs.
        self._proxy_socket_address = proxy_socket_address
        self._condition = condition
        self._unmet_condition_explanation = unmet_condition_explanation
        self._unmet_condition_streak = unmet_condition_streak
        self._proxy_connect_failure_streak = proxy_connect_failure_streak
        super().__init__(request, client_address, server)

    def _wait_for_condition(self) -> bool:
        """Returns whether the condition is set at the end of a wait with the time limit.

        Warns of a wait that fails, unless the wait before it also failed.
        """
        if self._condition.wait(timeout_in_seconds=_CONDITION_TIMEOUT_IN_SECONDS):
            self._unmet_condition_streak.end()
            return True
        self._unmet_condition_streak.record_failure(
            "the app gateway closed a connection of the profile after a wait of"
            f" {_CONDITION_TIMEOUT_IN_SECONDS} seconds. {self._unmet_condition_explanation}"
        )
        return False

    def _forward(self, *, source: socket.socket, receiver: socket.socket) -> None:
        """Sends what `source` receives to `receiver` while the condition is met.

        Ends sending when the source ends. Ends both sockets when the
        condition is not met.
        """
        with contextlib.suppress(OSError):
            while chunk := source.recv(_CHUNK_SIZE_IN_BYTES):
                if not self._wait_for_condition():
                    # The thread of the other direction can wait in `recv`
                    # of the socket that it reads, or in `sendall` of the
                    # socket that it writes. The shutdown of both sockets
                    # ends either call.
                    for connection in (source, receiver):
                        with contextlib.suppress(OSError):
                            connection.shutdown(socket.SHUT_RDWR)
                    return
                receiver.sendall(chunk)
        with contextlib.suppress(OSError):
            receiver.shutdown(socket.SHUT_WR)

    def handle(self) -> None:
        client_socket: socket.socket = self.request
        if not self._wait_for_condition():
            return
        try:
            proxy_socket = proxy_connection.connect(self._proxy_socket_address)
        except proxy_connection.ConnectError as connect_error:
            self._proxy_connect_failure_streak.record_failure(f"{connect_error}.")
            return
        self._proxy_connect_failure_streak.end()
        with proxy_socket:
            to_proxy = threading.Thread(
                target=self._forward,
                kwargs={"source": client_socket, "receiver": proxy_socket},
                daemon=True,
            )
            to_proxy.start()
            self._forward(source=proxy_socket, receiver=client_socket)
            # The end of the proxy must also end the thread that reads the
            # client.
            with contextlib.suppress(OSError):
                client_socket.shutdown(socket.SHUT_RD)
            to_proxy.join()


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        *,
        socket_address: tuple[str, int],
        build_handler: Callable[..., socketserver.BaseRequestHandler],
        warn: Callable[[str], None],
    ) -> None:
        self._warn = warn
        super().__init__(socket_address, build_handler)

    def handle_error(self, request: object, client_address: object) -> None:
        # _forward suppresses the errors of a client or of a proxy that
        # ends its connection early, so each exception here is a defect of
        # the relay.
        self._warn(
            f"the app gateway failed on a connection: {sys.exception()!r}. The standard error"
            " stream has the traceback"
        )
        traceback.print_exc()


class Relay:
    """The relay of the app gateway of 1 run of a workspace."""

    def __init__(
        self,
        *,
        endpoint: AppEndpoint,
        proxy_socket_address: tuple[str, int],
        condition: EventConjunction,
        unmet_condition_explanation: str,
        warn: Callable[[str], None],
    ) -> None:
        """Starts to listen on the address of the gateway of `endpoint`.

        The relay connects each connection to `proxy_socket_address`. It
        forwards the bytes of a connection only while `condition` is set.
        While `condition` is not set, a new connection and the bytes of a
        connected one wait. When a wait reaches its time limit, the relay
        closes the connection, and it gives a warning with
        `unmet_condition_explanation` to `warn`. It does not repeat a warning
        of a failure until that failure ends.
        `warn` receives the defects of the relay and what it refuses, and
        must be callable from any thread.
        """
        build_handler = functools.partial(
            _Handler,
            proxy_socket_address=proxy_socket_address,
            condition=condition,
            unmet_condition_explanation=unmet_condition_explanation,
            unmet_condition_streak=_FailureStreak(warn),
            proxy_connect_failure_streak=_FailureStreak(warn),
        )
        try:
            self._server = _Server(
                socket_address=endpoint.gateway_socket_address,
                build_handler=build_handler,
                warn=warn,
            )
        except OSError as listen_error:
            raise CommandError(f"cannot listen on {endpoint.gateway_url}: {listen_error}") from None
        threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": _SHUTDOWN_POLL_INTERVAL_IN_SECONDS},
            daemon=True,
        ).start()

    def close(self) -> None:
        """Stops accepting connections.

        The connections that the relay forwards end when the process exits,
        or when the client or the proxy ends them.
        """
        self._server.shutdown()
        self._server.server_close()
