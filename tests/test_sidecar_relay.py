import contextlib
import errno
import io
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from normalbox import sidecar_relay
from normalbox.docker_client import DockerClient
from tests.connections import (
    RECEIVE_SIZE,
    WAIT_IN_SECONDS,
    assert_port_in_use,
    free_port,
    open_connection,
    receive_all,
)
from tests.fake_docker import RUN_ARGUMENTS_SCRIPT, create_fake_docker_client

# docker run exits with this status when Docker itself fails.
_DOCKER_FAILED_STATUS = 125
_NAME = "the relay of the test"
_WARNING_POLL_INTERVAL_IN_SECONDS = 0.01


class _ShortWriter:
    def __init__(self):
        self.written = b""
        self.closed = False

    def write(self, data):
        self.written += bytes(data[:1])
        return 1

    def close(self):
        self.closed = True


class CopyTest(unittest.TestCase):
    def setUp(self):
        self.relay_side, self.client = socket.socketpair()
        self.addCleanup(self.relay_side.close)
        self.addCleanup(self.client.close)

    def test_writes_all_data_to_a_sidecar_that_takes_a_part(self):
        sidecar_input = _ShortWriter()
        self.client.sendall(b"GET /page HTTP/1.1\r\n\r\n")
        self.client.shutdown(socket.SHUT_WR)
        sidecar_relay._copy_to_sidecar(connection=self.relay_side, sidecar_input=sidecar_input)
        self.assertEqual(sidecar_input.written, b"GET /page HTTP/1.1\r\n\r\n")
        self.assertTrue(sidecar_input.closed)

    def test_stops_the_copy_to_a_sidecar_that_has_ended(self):
        sidecar_input = mock.Mock()
        sidecar_input.write.side_effect = BrokenPipeError
        self.client.sendall(b"GET / HTTP/1.1\r\n\r\n")
        sidecar_relay._copy_to_sidecar(connection=self.relay_side, sidecar_input=sidecar_input)
        sidecar_input.close.assert_called_once()

    def test_reads_all_errors_and_keeps_the_first_ones(self):
        # The errors are longer than 1 read of the copy.
        first_errors = b"a" * 4096
        sidecar_errors = io.BytesIO(first_errors + b"b" * sidecar_relay._COPY_BUFFER_SIZE * 2)
        kept = bytearray()
        sidecar_relay._keep_errors(sidecar_errors=sidecar_errors, kept=kept)
        self.assertEqual(kept, first_errors)
        self.assertEqual(sidecar_errors.read(), b"")

    def test_stops_the_copy_to_a_client_that_has_closed(self):
        self.client.close()
        # The output is longer than 1 read of the copy, so the copy has more
        # to read after the first write fails.
        sidecar_output = io.BytesIO(b"x" * sidecar_relay._COPY_BUFFER_SIZE * 2)
        sidecar_relay._copy_from_sidecar(sidecar_output=sidecar_output, connection=self.relay_side)
        self.assertLess(sidecar_output.tell(), len(sidecar_output.getvalue()))


class BuildConnectCommandTest(unittest.TestCase):
    def test_connects_to_the_port_on_the_loopback_address_of_the_box(self):
        self.assertEqual(
            sidecar_relay.build_connect_command(port=20000), ["ncat", "127.0.0.1", "20000"]
        )


class ListeningPortTest(unittest.TestCase):
    def setUp(self):
        self.port = free_port()

    def listen(self):
        host_port = sidecar_relay.ListeningPort(self.port)
        self.addCleanup(host_port.close)
        return host_port

    def test_holds_the_port_until_close(self):
        host_port = self.listen()
        assert_port_in_use(test=self, port=self.port)
        host_port.close()
        socket.create_server(("127.0.0.1", self.port)).close()

    def test_refuses_a_port_in_use_on_the_host(self):
        with (
            socket.create_server(("127.0.0.1", self.port)),
            self.assertRaises(OSError) as raised,
        ):
            sidecar_relay.ListeningPort(self.port)
        self.assertEqual(raised.exception.errno, errno.EADDRINUSE)

    def test_listens_without_a_block(self):
        self.assertFalse(os.get_blocking(self.listen()._socket.fileno()))

    def test_a_close_after_a_move_keeps_the_port(self):
        host_port = self.listen()
        moved = host_port._move()
        self.addCleanup(moved.close)
        host_port.close()
        assert_port_in_use(test=self, port=self.port)
        with self.assertRaisesRegex(ValueError, f"port {self.port} has moved"):
            host_port._move()


class SidecarRelayTest(unittest.TestCase):
    def setUp(self):
        self.warnings = []
        self.port = free_port()

    def release_and_close(self, relay):
        # The test may have released the host port.
        with contextlib.suppress(ValueError):
            relay.release().close()

    def start_relay(self, *, sidecar_command, host_port=None, docker_client=None):
        # The client records the starts of the sidecars of the last relay.
        self.docker_client = mock.Mock(
            wraps=docker_client or create_fake_docker_client(self, script=RUN_ARGUMENTS_SCRIPT)
        )
        relay = sidecar_relay.SidecarRelay(
            host_port=sidecar_relay.ListeningPort(self.port) if host_port is None else host_port,
            docker_client=self.docker_client,
            sidecar_arguments=sidecar_command,
            name=_NAME,
            warn=self.warnings.append,
        )
        self.addCleanup(self.release_and_close, relay)
        return relay

    def connect(self):
        return open_connection(test=self, port=self.port)

    def wait_for_a_warning(self):
        deadline = time.monotonic() + WAIT_IN_SECONDS
        while not self.warnings:
            self.assertLess(time.monotonic(), deadline, "the relay gave no warning")
            time.sleep(_WARNING_POLL_INTERVAL_IN_SECONDS)

    def test_relays_a_connection_through_the_sidecar(self):
        self.start_relay(sidecar_command=["cat"])
        connection = self.connect()
        connection.sendall(b"GET /page?query=1 HTTP/1.1\r\n\r\n")
        connection.shutdown(socket.SHUT_WR)
        self.assertEqual(receive_all(connection), b"GET /page?query=1 HTTP/1.1\r\n\r\n")
        self.assertEqual(self.warnings, [])

    def test_closes_the_connection_when_the_sidecar_ends(self):
        # The test does not end its side of the connection.
        self.start_relay(sidecar_command=["sh", "-c", "echo response"])
        connection = self.connect()
        self.assertEqual(receive_all(connection), b"response\n")
        self.assertEqual(self.warnings, [])

    def test_takes_the_ownership_of_the_host_port(self):
        host_port = sidecar_relay.ListeningPort(self.port)
        self.start_relay(sidecar_command=["cat"], host_port=host_port)
        host_port.close()
        assert_port_in_use(test=self, port=self.port)
        with self.assertRaisesRegex(ValueError, f"port {self.port} has moved"):
            self.start_relay(sidecar_command=["cat"], host_port=host_port)

    def test_release_returns_the_host_port_that_still_listens(self):
        first = self.start_relay(sidecar_command=["sh", "-c", "echo first"])
        self.assertEqual(receive_all(self.connect()), b"first\n")
        host_port = first.release()
        self.assertTrue(first.is_stopped())
        # The host port still listens, so a client can connect before the
        # next relay starts.
        waiting_connection = self.connect()
        self.start_relay(sidecar_command=["sh", "-c", "echo second"], host_port=host_port)
        self.assertEqual(receive_all(waiting_connection), b"second\n")
        self.assertEqual(self.warnings, [])

    def test_a_second_release_raises(self):
        relay = self.start_relay(sidecar_command=["cat"])
        relay.release().close()
        with self.assertRaisesRegex(ValueError, f"port {self.port} has moved"):
            relay.release()

    def test_wait_until_stopped_returns_when_a_release_starts(self):
        relay = self.start_relay(sidecar_command=["cat"])
        self.assertFalse(relay.wait_until_stopped(0.01))
        releaser = threading.Timer(0.01, lambda: relay.release().close())
        releaser.start()
        self.assertTrue(relay.wait_until_stopped(WAIT_IN_SECONDS))
        releaser.join()

    def test_stops_and_keeps_the_host_port_when_the_accept_fails(self):
        not_permitted = OSError(errno.EPERM, "Operation not permitted")
        with mock.patch.object(socket.socket, "accept", side_effect=not_permitted):
            relay = self.start_relay(sidecar_command=["cat"])
            # The relay accepts when a client waits.
            self.connect()
            self.assertTrue(relay.wait_until_stopped(WAIT_IN_SECONDS))
            relay._acceptor.thread.join(WAIT_IN_SECONDS)
            self.assertFalse(relay._acceptor.thread.is_alive())
        assert_port_in_use(test=self, port=self.port)
        relay.release().close()
        self.assertEqual(self.warnings, [f"{_NAME} stopped: [Errno 1] Operation not permitted"])

    def test_retries_after_an_error_of_a_connection_in_the_queue(self):
        accept = socket.socket.accept
        errors = [
            ConnectionAbortedError(errno.ECONNABORTED, "Software caused connection abort"),
            OSError(errno.ENETUNREACH, "Network is unreachable"),
        ]

        def fail_before_the_accept(listener):
            if errors:
                raise errors.pop(0)
            return accept(listener)

        with mock.patch.object(socket.socket, "accept", fail_before_the_accept):
            relay = self.start_relay(sidecar_command=["sh", "-c", "echo response"])
            # Each error leaves the connection in the queue in this test, so
            # the relay accepts it after the retries.
            connection = self.connect()
            self.assertEqual(receive_all(connection), b"response\n")
        self.assertEqual(errors, [])
        self.assertFalse(relay.is_stopped())
        self.assertEqual(self.warnings, [])

    def test_stops_and_keeps_the_host_port_when_the_thread_cannot_start(self):
        created_pairs = []
        create_pair = socket.socketpair

        def record_pair():
            pair = create_pair()
            created_pairs.append(pair)
            return pair

        with (
            mock.patch.object(sidecar_relay.socket, "socketpair", record_pair),
            mock.patch.object(
                threading.Thread, "start", side_effect=RuntimeError("can't start new thread")
            ),
        ):
            relay = self.start_relay(sidecar_command=["cat"])
        self.assertTrue(relay.is_stopped())
        self.assertEqual(self.warnings, [f"{_NAME} stopped: cannot start: can't start new thread"])
        self.assertEqual(len(created_pairs), 1)
        for wake_socket in created_pairs[0]:
            self.assertEqual(wake_socket.fileno(), -1)
        assert_port_in_use(test=self, port=self.port)
        relay.release().close()

    def test_stops_when_the_sockets_to_wake_cannot_be_created(self):
        too_many_files = OSError(errno.EMFILE, "Too many open files")
        with mock.patch.object(sidecar_relay.socket, "socketpair", side_effect=too_many_files):
            relay = self.start_relay(sidecar_command=["cat"])
        self.assertTrue(relay.is_stopped())
        self.assertEqual(
            self.warnings, [f"{_NAME} stopped: cannot start: [Errno 24] Too many open files"]
        )
        relay.release().close()

    def test_accepts_again_after_a_shortage_with_1_warning(self):
        self.enterContext(mock.patch.object(sidecar_relay, "_SHORTAGE_WAIT_IN_SECONDS", 0.01))
        accept = socket.socket.accept
        errors = [OSError(errno.EMFILE, "Too many open files") for _ in range(3)]

        def fail_during_the_shortage(listener):
            if errors:
                raise errors.pop(0)
            return accept(listener)

        with mock.patch.object(socket.socket, "accept", fail_during_the_shortage):
            relay = self.start_relay(sidecar_command=["sh", "-c", "echo response"])
            connection = self.connect()
            self.assertEqual(receive_all(connection), b"response\n")
        self.assertFalse(relay.is_stopped())
        self.assertEqual(
            self.warnings,
            [
                f"{_NAME} cannot accept a connection, and tries again every 0.01 second:"
                " [Errno 24] Too many open files"
            ],
        )

    def test_release_ends_the_wait_after_a_shortage(self):
        self.enterContext(mock.patch.object(sidecar_relay, "_SHORTAGE_WAIT_IN_SECONDS", 60))
        too_many_files = OSError(errno.EMFILE, "Too many open files")
        with mock.patch.object(socket.socket, "accept", side_effect=too_many_files):
            relay = self.start_relay(sidecar_command=["cat"])
            self.connect()
            self.wait_for_a_warning()
            release_start_time = time.monotonic()
            relay.release().close()
        self.assertLess(time.monotonic() - release_start_time, WAIT_IN_SECONDS)
        self.assertFalse(relay._acceptor.thread.is_alive())

    def test_release_ends_the_sidecars(self):
        relay = self.start_relay(sidecar_command=["sh", "-c", "echo running; exec sleep 60"])
        connection = self.connect()
        self.assertEqual(connection.recv(RECEIVE_SIZE), b"running\n")
        relay.release().close()
        self.assertEqual(receive_all(connection), b"")
        self.assertEqual(self.warnings, [])

    def test_release_stops_waiting_for_a_sidecar_that_does_not_end(self):
        self.enterContext(mock.patch.object(sidecar_relay, "_RELEASE_WAIT_IN_SECONDS", 0.1))
        ended = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ended"
        relay = self.start_relay(
            sidecar_command=[
                "sh",
                "-c",
                f"trap '' TERM; echo running; until [ -e {ended} ]; do sleep 0.01; done",
            ]
        )
        connection = self.connect()
        self.assertEqual(connection.recv(RECEIVE_SIZE), b"running\n")
        relay.release().close()
        # The sidecar still runs, so the connection has not ended.
        connection.setblocking(False)
        with self.assertRaises(BlockingIOError):
            connection.recv(RECEIVE_SIZE)
        connection.setblocking(True)
        ended.touch()
        self.assertEqual(receive_all(connection), b"")

    def test_closes_a_connection_that_is_accepted_during_the_release(self):
        relay = None
        create_thread = threading.Thread
        releasers = []
        releases = []
        stops_seen_by_the_factory = []

        def create_thread_after_a_release(*args, target=None, **kwargs):
            # The release starts after the accept, and before the relay
            # starts the copy of the connection.
            if relay is not None and target == relay._run_forwarder:
                releaser = create_thread(target=lambda: releases.append(relay.release()))
                releasers.append(releaser)
                releaser.start()
                # The factory runs in the thread that accepts, so the test
                # thread checks the result.
                stops_seen_by_the_factory.append(relay.wait_until_stopped(WAIT_IN_SECONDS))
            return create_thread(*args, target=target, **kwargs)

        with mock.patch.object(sidecar_relay.threading, "Thread", create_thread_after_a_release):
            relay = self.start_relay(sidecar_command=["cat"])
            connection = self.connect()
            self.assertEqual(receive_all(connection), b"")
        self.assertEqual(stops_seen_by_the_factory, [True])
        releasers[0].join(WAIT_IN_SECONDS)
        self.assertFalse(releasers[0].is_alive())
        releases[0].close()
        self.docker_client.start_with_pipes.assert_not_called()
        self.assertEqual(self.warnings, [])

    def test_starts_no_sidecar_after_the_release(self):
        relay = self.start_relay(sidecar_command=["cat"])
        relay.release().close()
        accepted, client = socket.socketpair()
        self.addCleanup(client.close)
        relay._forward_through_sidecar(accepted)
        self.docker_client.start_with_pipes.assert_not_called()
        self.assertEqual(receive_all(client), b"")

    def test_warns_with_the_errors_of_a_failed_sidecar(self):
        relay = self.start_relay(
            sidecar_command=[
                "sh",
                "-c",
                f"echo 'Unable to find image' >&2; exit {_DOCKER_FAILED_STATUS}",
            ]
        )
        connection = self.connect()
        self.assertEqual(receive_all(connection), b"")
        # XXX: A release right after the end of the connection can lose the
        # warning, because of the FIXME in SidecarRelay.release. Remove this
        # wait when the FIXME is fixed.
        self.wait_for_a_warning()
        relay.release().close()
        self.assertEqual(
            self.warnings,
            [f"{_NAME} exited with status {_DOCKER_FAILED_STATUS}: 'Unable to find image'"],
        )

    def test_warns_when_the_sidecar_cannot_start(self):
        empty_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.start_relay(
            sidecar_command=["cat"], docker_client=DockerClient(environment={"PATH": empty_dir})
        )
        connection = self.connect()
        # The relay warns before it closes the connection.
        self.assertEqual(receive_all(connection), b"")
        self.assertEqual(len(self.warnings), 1)
        self.assertTrue(self.warnings[0].startswith(f"cannot start {_NAME}: "))


if __name__ == "__main__":
    unittest.main()
