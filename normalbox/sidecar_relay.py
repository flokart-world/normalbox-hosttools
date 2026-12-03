"""Relays connections on the host to a port in the box through a sidecar container.

A sidecar runs in the network namespace of the box, so it reaches a program
that listens on 127.0.0.1 in the box.
"""

import contextlib
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from typing import BinaryIO

_COPY_BUFFER_SIZE = 65536
_KEPT_ERROR_SIZE = 4096
# normalbox exits after close() even when the docker client of a sidecar does
# not end.
_CLOSE_WAIT_IN_SECONDS = 10
# The user and the group nobody of Alpine Linux, on which the image is based.
_NOBODY = "65534:65534"
_CONNECT_SCRIPT = (
    # nc runs the shell of -e with the connection as the input and the output
    # of the shell. So the shell saves the input and the output of the sidecar
    # as fd 7 and 8 before nc starts. The fds are above 3, because nc 1.37.0
    # closed fd 3.
    "exec 7<&0 8>&1; "
    # XXX: BusyBox nc 1.37.0 continued to run after the program in the box
    # closed the connection, until the input of nc ended. A client would then
    # wait for the end of a response that ends with the connection. The shell
    # of -e ends when the copy from the box ends, and the sidecar ends with
    # it.
    'exec nc 127.0.0.1 "$1" -e sh -c '
    # XXX: BusyBox cat 1.37.0 held the data from the connection until the
    # connection ended, so tee copies the data.
    '"tee <&7 8>&- & tee >&8"'
)


def build_sidecar_options(*, container_id: str) -> list[str]:
    """Returns the options of `docker run` that put a sidecar in the box without privileges.

    `container_id` is the container of the box. The image of the sidecar
    must be an image of Alpine Linux with BusyBox.
    """
    return [
        # The output of the sidecar carries the data of the connections,
        # which can hold secrets.
        "--log-driver",
        "none",
        # The shell is PID 1 without --init, and the kernel does not deliver
        # to it a signal that it does not handle. A sidecar is ended with
        # SIGTERM.
        "--init",
        "--network",
        f"container:{container_id}",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--user",
        _NOBODY,
    ]


def build_connect_command(*, port: int) -> list[str]:
    """Returns the command in a sidecar that connects its input and output to `port` in the box."""
    return ["sh", "-c", _CONNECT_SCRIPT, "sh", str(port)]


def _copy_to_sidecar(connection: socket.socket, sidecar_input: BinaryIO) -> None:
    try:
        while data := connection.recv(_COPY_BUFFER_SIZE):
            # The input is not buffered, and such a write can write a part of
            # the data.
            unwritten = memoryview(data)
            while unwritten:
                unwritten = unwritten[sidecar_input.write(unwritten) :]
    # The sidecar has ended, or the connection was reset.
    except OSError:
        pass
    finally:
        # FIXME: When the client closes the connection first, the end does
        # not reach the box, and the sidecar runs until the program in the box
        # closes the connection. The relay ends the sidecar at the latest when
        # it closes.
        with contextlib.suppress(OSError):
            sidecar_input.close()


def _keep_errors(sidecar_errors: BinaryIO, kept: bytearray) -> None:
    """Reads `sidecar_errors` to its end, and keeps the first bytes in `kept`."""
    # The sidecar would wait to write an error when nothing reads the pipe.
    while data := sidecar_errors.read(_COPY_BUFFER_SIZE):
        kept += data[: _KEPT_ERROR_SIZE - len(kept)]


def _copy_from_sidecar(sidecar_output: BinaryIO, connection: socket.socket) -> None:
    try:
        while data := sidecar_output.read(_COPY_BUFFER_SIZE):
            connection.sendall(data)
    # The client closed the connection.
    except OSError:
        pass


class SidecarRelay:
    """Relays each connection to a port on the host through a sidecar.

    The relay listens on 127.0.0.1 of the host. For each connection, it runs
    a command that connects its input and output to the box, such as a
    `docker run` of a sidecar.
    """

    def __init__(
        self,
        *,
        port: int,
        sidecar_command: Sequence[str],
        name: str,
        warn: Callable[[str], None],
        on_closed: Callable[[], None],
    ) -> None:
        """Starts relaying.

        `name` names the relay in the warnings, such as "the relay of port
        20000". The relay calls `on_closed` once, when the first close()
        ends, in the thread that closes the relay.

        Raises OSError when the port cannot be bound on the host.
        """
        self._listener = socket.create_server(("127.0.0.1", port))
        self._sidecar_command = list(sidecar_command)
        self._name = name
        self._warn = warn
        self._on_closed = on_closed
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._close_ended = threading.Event()
        self._sidecars: set[subprocess.Popen] = set()
        self._sidecars_ended_by_close: set[subprocess.Popen] = set()
        self._forwarders: set[threading.Thread] = set()
        # The thread is a daemon, so that normalbox can exit while a thread
        # waits for a client.
        threading.Thread(target=self._accept_until_closed, daemon=True).start()

    def is_closing(self) -> bool:
        """Returns whether a close has started."""
        return self._closing.is_set()

    def wait_until_closing(self, timeout_in_seconds: float) -> bool:
        """Waits until a close starts, and returns whether it has started.

        Waits for at most `timeout_in_seconds`.
        """
        return self._closing.wait(timeout_in_seconds)

    def close(self) -> None:
        """Stops accepting connections, and ends the sidecars.

        Waits until each connection has ended, for at most
        _CLOSE_WAIT_IN_SECONDS. A later call waits for the same end. A sidecar
        that this ends gives no warning.
        """
        with self._lock:
            first_call = not self._closing.is_set()
            if first_call:
                self._closing.set()
                # A sidecar that has ended by itself still warns of its
                # status.
                sidecars = [sidecar for sidecar in self._sidecars if sidecar.poll() is None]
                self._sidecars_ended_by_close.update(sidecars)
                forwarders = list(self._forwarders)
        if not first_call:
            self._close_ended.wait()
            return
        try:
            # On Linux, a close alone does not wake a thread that waits in
            # accept, but a shutdown does.
            with contextlib.suppress(OSError):
                self._listener.shutdown(socket.SHUT_RDWR)
            self._listener.close()
            # The docker client of Docker 29.10.1 sent its SIGTERM to the
            # sidecar, and the sidecar ended and was removed.
            for sidecar in sidecars:
                sidecar.terminate()
            deadline = time.monotonic() + _CLOSE_WAIT_IN_SECONDS
            for forwarder in forwarders:
                forwarder.join(max(0, deadline - time.monotonic()))
        finally:
            self._close_ended.set()
            self._on_closed()

    def warn_stopped(self, reason: object) -> None:
        """Warns that the relay stopped because of `reason`."""
        self._warn(f"{self._name} stopped: {reason}")

    def _start_sidecar(self) -> subprocess.Popen | None:
        """Returns a sidecar that runs, or None when the relay is closing.

        Raises OSError when the sidecar cannot start.
        """
        with self._lock:
            # close() ends only the sidecars that are in the set.
            if self._closing.is_set():
                return None
            sidecar = subprocess.Popen(
                self._sidecar_command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                # Ctrl+C in the terminal of normalbox reaches only normalbox,
                # and close() ends the sidecar.
                start_new_session=True,
            )
            self._sidecars.add(sidecar)
        return sidecar

    def _forward_through_sidecar(self, connection: socket.socket) -> None:
        with connection:
            try:
                sidecar = self._start_sidecar()
            except OSError as start_error:
                self._warn(f"cannot start {self._name}: {start_error}")
                return
            if sidecar is None:
                return
            errors = bytearray()
            try:
                with sidecar:
                    upload = threading.Thread(
                        target=_copy_to_sidecar, args=(connection, sidecar.stdin), daemon=True
                    )
                    error_reader = threading.Thread(
                        target=_keep_errors, args=(sidecar.stderr, errors), daemon=True
                    )
                    upload.start()
                    error_reader.start()
                    _copy_from_sidecar(sidecar.stdout, connection)
                    # A close alone does not wake the thread that waits in
                    # recv.
                    with contextlib.suppress(OSError):
                        connection.shutdown(socket.SHUT_RDWR)
                    upload.join()
                    error_reader.join()
            finally:
                with self._lock:
                    self._sidecars.discard(sidecar)
                    ended_by_close = sidecar in self._sidecars_ended_by_close
            if sidecar.returncode != 0 and not ended_by_close:
                details = errors.decode(errors="replace").strip()
                self._warn(
                    f"{self._name} exited with status {sidecar.returncode}"
                    + (f": {details}" if details else "")
                )

    def _run_forwarder(self, connection: socket.socket) -> None:
        try:
            self._forward_through_sidecar(connection)
        finally:
            with self._lock:
                self._forwarders.discard(threading.current_thread())

    def _accept_until_closed(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError as accept_error:
                if not self._closing.is_set():
                    self.warn_stopped(accept_error)
                    self.close()
                return
            forwarder = threading.Thread(
                target=self._run_forwarder, args=(connection,), daemon=True
            )
            with self._lock:
                # close() waits only for the threads that are in the set.
                if self._closing.is_set():
                    connection.close()
                    return
                # The thread is started before it enters the set, because
                # close() cannot wait for a thread that has not started. The
                # thread leaves the set under the same lock, so it leaves the
                # set after it enters.
                forwarder.start()
                self._forwarders.add(forwarder)
