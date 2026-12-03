"""Relays connections on the host to a port in the box through a sidecar container.

A sidecar runs in the network namespace of the box, so it reaches a program
that listens on 127.0.0.1 in the box.
"""

import contextlib
import errno
import select
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import BinaryIO

_COPY_BUFFER_SIZE = 65536
_KEPT_ERROR_SIZE = 4096
# normalbox exits after release() even when the docker client of a sidecar
# does not end.
_RELEASE_WAIT_IN_SECONDS = 10
# The user and the group nobody of Alpine Linux, on which the image is based.
_NOBODY = "65534:65534"
# accept(2) of Linux man-pages 6.19 gives these errors when the process or
# the system has no free descriptor or memory. The relay expects such a
# shortage to end, for example when connections close, so it waits and
# accepts again.
_SHORTAGE_ACCEPT_ERRORS = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM})
_SHORTAGE_WAIT_IN_SECONDS = 1
# Each of these errors ends at most 1 connection, and the listener stays
# usable, so the relay accepts again at once. EAGAIN comes when the connection
# that poll(2) reported has left the queue. accept(2) of Linux man-pages 6.19
# asks a program to treat the network errors of TCP/IP in this set like
# EAGAIN, because Linux gives the pending errors of the new socket as the
# error of accept. The kernel gives ECONNABORTED when it cannot read the
# address of a connection that it has taken from the queue:
# https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/tree/net/socket.c?id=d06ce6f1eb5eeffd4ebcfde345dc34a98131d106#n2068
_IMMEDIATELY_RETRIED_ACCEPT_ERRORS = frozenset(
    {
        errno.EAGAIN,
        errno.ECONNABORTED,
        errno.ENETDOWN,
        errno.EPROTO,
        errno.ENOPROTOOPT,
        errno.EHOSTDOWN,
        errno.ENONET,
        errno.EHOSTUNREACH,
        errno.EOPNOTSUPP,
        errno.ENETUNREACH,
    }
)


def build_sidecar_options(*, container_id: str) -> list[str]:
    """Returns the options of `docker run` that put a sidecar in the box without privileges.

    `container_id` is the container of the box. The image of the sidecar
    must be an image that has ncat in its path.
    """
    return [
        # The output of the sidecar carries the data of the connections,
        # which can hold secrets.
        "--log-driver",
        "none",
        # The command is PID 1 without --init, and the kernel does not
        # deliver to it a signal that it does not handle. A sidecar is ended
        # with SIGTERM.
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
    """Returns the command in a sidecar that connects its input and output to `port` in the box.

    The caller must run the command with the -i of docker run or of docker
    exec. Then the command passes the end of its input to the box, and ends
    when the box closes the connection.
    """
    # The reference of ncat states that ncat shuts down its side of the
    # connection when the end of its input reaches it, unless --no-shutdown is
    # given:
    # https://nmap.org/book/ncat-man-misc-options.html
    # The docker client calls CloseWrite when its input ends:
    # https://github.com/docker/cli/blob/06daa0c677202e6c84d39c0dbca35982ffefb8ed/cli/command/container/hijack.go#L194-L195
    # The daemon then closes the input of the command, with StdinOnce for
    # docker run:
    # https://github.com/moby/moby/blob/d23bee97c735fac08d63e062928ec429d392e239/daemon/attach.go#L49
    # and with CloseStdin for docker exec:
    # https://github.com/moby/moby/blob/d23bee97c735fac08d63e062928ec429d392e239/daemon/exec.go#L291
    # A case in which the end did not arrive was fixed as a bug in Docker
    # 1.12.5:
    # https://github.com/moby/moby/issues/29421
    return ["ncat", "127.0.0.1", str(port)]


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


class ListeningPort:
    """A port on 127.0.0.1 of the host that normalbox listens on.

    No other process can bind the port while the object holds it. A
    connection to the port waits in the queue of the port until a relay
    accepts it. The object holds the port until close(), or until the port
    moves to a relay.
    """

    def __init__(self, number: int) -> None:
        """Binds the port of `number`, and listens on it.

        Raises OSError when the port cannot be bound.
        """
        listener = socket.create_server(("127.0.0.1", number))
        # A relay accepts after poll(2) reports a connection, and accept(2) of
        # Linux man-pages 6.19 states that the connection can leave the queue
        # before the accept. A socket that blocks would then wait in the
        # accept until the next client connects.
        listener.setblocking(False)
        self.number = number
        self._socket: socket.socket | None = listener

    @classmethod
    def _wrap(cls, number: int, listener: socket.socket) -> "ListeningPort":
        """Returns an object that holds `listener`, which listens on the port of `number`."""
        # The port is bound already, so the object skips __init__.
        wrapped = cls.__new__(cls)
        wrapped.number = number
        wrapped._socket = listener
        return wrapped

    def close(self) -> None:
        """Stops listening, and frees the port, unless the port has moved to a relay."""
        if self._socket is not None:
            listener, self._socket = self._socket, None
            listener.close()

    def _move(self) -> "ListeningPort":
        """Returns a new object that holds the port, and leaves this object without the port.

        Raises ValueError when the port has moved.
        """
        if self._socket is None:
            raise ValueError(f"port {self.number} has moved to another owner")
        listener, self._socket = self._socket, None
        return ListeningPort._wrap(self.number, listener)


@dataclass(frozen=True)
class _Acceptor:
    """The thread that accepts the connections of a relay, and the sockets that wake it."""

    thread: threading.Thread
    # A close of the writer wakes the thread that waits for a client.
    wake_reader: socket.socket
    wake_writer: socket.socket

    def stop(self) -> None:
        """Wakes the thread, and returns after the thread has ended."""
        self.wake_writer.close()
        self.thread.join()
        self.wake_reader.close()


class SidecarRelay:
    """Relays each connection to a port on the host through a sidecar.

    For each connection, the relay runs a command that connects its input and
    output to the box, such as a `docker run` of a sidecar. After an error of
    an accept that ends only 1 connection, the relay accepts again at once.
    When the host has no free descriptor or memory for a connection, the relay
    warns, and accepts again after a wait. The relay stops at the other errors
    of an accept, and warns. A relay that has stopped holds its host port until
    release().
    """

    def __init__(
        self,
        host_port: ListeningPort,
        *,
        sidecar_command: Sequence[str],
        name: str,
        warn: Callable[[str], None],
    ) -> None:
        """Takes the ownership of `host_port`, and starts to relay the connections to it.

        `name` names the relay in the warnings, such as "the relay of port
        20000". When the relay cannot start, it warns, and stops.

        Raises ValueError when `host_port` has moved to another owner.
        """
        self._host_port = host_port._move()
        self._sidecar_command = list(sidecar_command)
        self._name = name
        self._warn = warn
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._sidecars: set[subprocess.Popen] = set()
        self._sidecars_ended_by_release: set[subprocess.Popen] = set()
        self._forwarders: set[threading.Thread] = set()
        # None when the relay cannot start.
        self._acceptor: _Acceptor | None = None
        try:
            wake_reader, wake_writer = socket.socketpair()
        except OSError as start_error:
            self._stop_at_start(start_error)
            return
        # The thread is a daemon, so that normalbox can exit while a thread
        # waits for a client.
        thread = threading.Thread(
            target=self._accept_until_stopped,
            kwargs={"listener": self._host_port._socket, "wake_reader": wake_reader},
            daemon=True,
        )
        try:
            thread.start()
        except RuntimeError as start_error:
            wake_reader.close()
            wake_writer.close()
            self._stop_at_start(start_error)
            return
        self._acceptor = _Acceptor(thread=thread, wake_reader=wake_reader, wake_writer=wake_writer)

    def _stop_at_start(self, start_error: Exception) -> None:
        self._stopped.set()
        self.warn_stopped(f"cannot start: {start_error}")

    def is_stopped(self) -> bool:
        """Returns whether the relay has stopped accepting connections."""
        return self._stopped.is_set()

    def wait_until_stopped(self, timeout_in_seconds: float) -> bool:
        """Waits until the relay stops accepting connections, and returns whether it has stopped.

        Waits for at most `timeout_in_seconds`.
        """
        return self._stopped.wait(timeout_in_seconds)

    def release(self) -> ListeningPort:
        """Stops relaying, and returns the host port without closing it.

        Returns after the relay has stopped accepting. Ends each command of a
        connection with SIGTERM, and waits until each connection has ended,
        for at most _RELEASE_WAIT_IN_SECONDS. A sidecar that this ends gives
        no warning. A connection that arrives after the call waits in the
        queue of the host port.

        Raises ValueError when the relay has released the host port before.
        """
        with self._lock:
            host_port = self._host_port._move()
            self._stopped.set()
            # A sidecar that has ended by itself still warns of its status.
            sidecars = [sidecar for sidecar in self._sidecars if sidecar.poll() is None]
            self._sidecars_ended_by_release.update(sidecars)
            forwarders = list(self._forwarders)
        if self._acceptor is not None:
            self._acceptor.stop()
        for sidecar in sidecars:
            sidecar.terminate()
        deadline = time.monotonic() + _RELEASE_WAIT_IN_SECONDS
        for forwarder in forwarders:
            forwarder.join(max(0, deadline - time.monotonic()))
        return host_port

    def warn_stopped(self, reason: object) -> None:
        """Warns that the relay stopped because of `reason`."""
        self._warn(f"{self._name} stopped: {reason}")

    def _start_sidecar(self) -> subprocess.Popen | None:
        """Returns a sidecar that runs, or None when the relay has stopped.

        Raises OSError when the sidecar cannot start.
        """
        with self._lock:
            # release() ends only the sidecars that are in the set.
            if self._stopped.is_set():
                return None
            sidecar = subprocess.Popen(
                self._sidecar_command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                # Ctrl+C in the terminal of normalbox reaches only normalbox,
                # and release() ends the sidecar.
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
                    ended_by_release = sidecar in self._sidecars_ended_by_release
            if sidecar.returncode != 0 and not ended_by_release:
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

    def _accept(self, listener: socket.socket) -> socket.socket | None:
        """Returns a connection, or None when no connection waits or the relay has stopped.

        Raises OSError when the accept fails.
        """
        with self._lock:
            # A connection that arrives after the release stays in the queue
            # of the host port.
            if self._stopped.is_set():
                return None
            try:
                connection, _ = listener.accept()
            except OSError as accept_error:
                if accept_error.errno in _IMMEDIATELY_RETRIED_ACCEPT_ERRORS:
                    return None
                raise
        return connection

    def _accept_until_stopped(self, *, listener: socket.socket, wake_reader: socket.socket) -> None:
        poller = select.poll()
        poller.register(listener, select.POLLIN)
        poller.register(wake_reader, select.POLLIN)
        shortage_warned = False
        while True:
            poller.poll()
            try:
                connection = self._accept(listener)
            except OSError as accept_error:
                if accept_error.errno in _SHORTAGE_ACCEPT_ERRORS:
                    if not shortage_warned:
                        self._warn(
                            f"{self._name} cannot accept a connection, and tries again every"
                            f" {_SHORTAGE_WAIT_IN_SECONDS} second: {accept_error}"
                        )
                        shortage_warned = True
                    # The kernel reserves the descriptor, and allocates the
                    # socket and its file, before it takes a connection from
                    # the queue. The connection stays in the queue during a
                    # shortage, so the wait does not poll the listener:
                    # https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/tree/net/socket.c?id=d06ce6f1eb5eeffd4ebcfde345dc34a98131d106#n2095
                    # https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/tree/net/socket.c?id=d06ce6f1eb5eeffd4ebcfde345dc34a98131d106#n2038
                    # A release ends the wait.
                    self._stopped.wait(_SHORTAGE_WAIT_IN_SECONDS)
                    continue
                # The relay stops at the other errors, because they come from
                # the listener and not from 1 connection in the queue, so they
                # stay when the relay accepts again. For example, the kernel
                # checks the permission to accept before it takes a connection
                # from the queue, so the EPERM of a security module comes from
                # the listener:
                # https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/tree/net/socket.c?id=d06ce6f1eb5eeffd4ebcfde345dc34a98131d106#n2056
                with self._lock:
                    released = self._stopped.is_set()
                    self._stopped.set()
                if not released:
                    self.warn_stopped(accept_error)
                return
            if connection is None:
                if self._stopped.is_set():
                    return
                continue
            shortage_warned = False
            forwarder = threading.Thread(
                target=self._run_forwarder, args=(connection,), daemon=True
            )
            with self._lock:
                # release() waits only for the threads that are in the set.
                if self._stopped.is_set():
                    connection.close()
                    return
                # The thread is started before it enters the set, because
                # release() cannot wait for a thread that has not started. The
                # thread leaves the set under the same lock, so it leaves the
                # set after it enters.
                forwarder.start()
                self._forwarders.add(forwarder)
