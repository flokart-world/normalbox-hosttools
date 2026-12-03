import errno
import io
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from normalbox import sidecar_relay

from tests.connections import RECEIVE_SIZE, WAIT_IN_SECONDS, free_port, open_connection, receive_all

# docker run exits with this status when Docker itself fails.
_DOCKER_FAILED_STATUS = 125
_NAME = "the relay of the test"


class _ShortWriter:
    """Represents the input of a sidecar that takes 1 byte at each write."""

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
        sidecar_relay._copy_to_sidecar(self.relay_side, sidecar_input)
        self.assertEqual(sidecar_input.written, b"GET /page HTTP/1.1\r\n\r\n")
        self.assertTrue(sidecar_input.closed)

    def test_stops_the_copy_to_a_sidecar_that_has_ended(self):
        sidecar_input = mock.Mock()
        sidecar_input.write.side_effect = BrokenPipeError
        self.client.sendall(b"GET / HTTP/1.1\r\n\r\n")
        sidecar_relay._copy_to_sidecar(self.relay_side, sidecar_input)
        sidecar_input.close.assert_called_once()

    def test_reads_all_errors_and_keeps_the_first_ones(self):
        # The errors are longer than 1 read of the copy.
        first_errors = b"a" * 4096
        sidecar_errors = io.BytesIO(first_errors + b"b" * sidecar_relay._COPY_BUFFER_SIZE * 2)
        kept = bytearray()
        sidecar_relay._keep_errors(sidecar_errors, kept)
        self.assertEqual(kept, first_errors)
        self.assertEqual(sidecar_errors.read(), b"")

    def test_stops_the_copy_to_a_client_that_has_closed(self):
        self.client.close()
        # The output is longer than 1 read of the copy, so the copy has more
        # to read after the first write fails.
        sidecar_output = io.BytesIO(b"x" * sidecar_relay._COPY_BUFFER_SIZE * 2)
        sidecar_relay._copy_from_sidecar(sidecar_output, self.relay_side)
        self.assertLess(sidecar_output.tell(), len(sidecar_output.getvalue()))


class BuildSidecarOptionsTest(unittest.TestCase):
    def test_runs_in_the_network_of_the_box_without_privileges(self):
        options = sidecar_relay.build_sidecar_options(container_id="c0ffee")
        for option in (
            ["--network", "container:c0ffee"],
            ["--cap-drop", "ALL"],
            ["--security-opt", "no-new-privileges"],
            ["--read-only"],
            ["--user", "65534:65534"],
            ["--log-driver", "none"],
            ["--init"],
        ):
            with self.subTest(option=option):
                start = options.index(option[0])
                self.assertEqual(options[start : start + len(option)], option)


class BuildConnectCommandTest(unittest.TestCase):
    def test_connects_to_the_port_on_the_loopback_address_of_the_box(self):
        self.assertEqual(
            sidecar_relay.build_connect_command(port=20000), ["ncat", "127.0.0.1", "20000"]
        )


class SidecarRelayTest(unittest.TestCase):
    def setUp(self):
        self.warnings = []
        self.closes = 0
        self.port = free_port()

    def count_close(self):
        self.closes += 1

    def start_relay(self, sidecar_command):
        relay = sidecar_relay.SidecarRelay(
            port=self.port,
            sidecar_command=sidecar_command,
            name=_NAME,
            warn=self.warnings.append,
            on_closed=self.count_close,
        )
        self.addCleanup(relay.close)
        return relay

    def connect(self):
        return open_connection(self, self.port)

    def test_relays_a_connection_through_the_sidecar(self):
        # cat represents the sidecar, and the program in the box echoes the
        # request.
        relay = self.start_relay(["cat"])
        connection = self.connect()
        connection.sendall(b"GET /page?query=1 HTTP/1.1\r\n\r\n")
        connection.shutdown(socket.SHUT_WR)
        self.assertEqual(receive_all(connection), b"GET /page?query=1 HTTP/1.1\r\n\r\n")
        relay.close()
        self.assertEqual(self.warnings, [])

    def test_closes_the_connection_when_the_sidecar_ends(self):
        # The test does not end its side of the connection.
        relay = self.start_relay(["sh", "-c", "echo response"])
        connection = self.connect()
        self.assertEqual(receive_all(connection), b"response\n")
        relay.close()
        self.assertEqual(self.warnings, [])

    def test_calls_on_closed_once_when_the_close_ends(self):
        relay = self.start_relay(["cat"])
        self.assertFalse(relay.is_closing())
        relay.close()
        relay.close()
        self.assertTrue(relay.is_closing())
        self.assertEqual(self.closes, 1)

    def test_wait_until_closing_returns_when_a_close_starts(self):
        relay = self.start_relay(["cat"])
        self.assertFalse(relay.wait_until_closing(0.01))
        closer = threading.Timer(0.01, relay.close)
        closer.start()
        self.assertTrue(relay.wait_until_closing(WAIT_IN_SECONDS))
        closer.join()

    def test_closes_when_the_accept_fails(self):
        too_many_files = OSError(errno.EMFILE, "Too many open files")
        with mock.patch.object(socket.socket, "accept", side_effect=too_many_files):
            relay = self.start_relay(["cat"])
            self.assertTrue(relay.wait_until_closing(WAIT_IN_SECONDS))
            relay.close()
        self.assertEqual(self.closes, 1)
        self.assertEqual(self.warnings, [f"{_NAME} stopped: [Errno 24] Too many open files"])

    def test_close_ends_the_sidecars(self):
        relay = self.start_relay(["sh", "-c", "echo running; exec sleep 60"])
        connection = self.connect()
        self.assertEqual(connection.recv(RECEIVE_SIZE), b"running\n")
        relay.close()
        self.assertEqual(receive_all(connection), b"")
        self.assertEqual(self.warnings, [])

    def test_close_stops_waiting_for_a_sidecar_that_does_not_end(self):
        self.enterContext(mock.patch.object(sidecar_relay, "_CLOSE_WAIT_IN_SECONDS", 0.1))
        ended = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ended"
        # The sidecar ignores SIGTERM, and ends when the test creates the file.
        relay = self.start_relay(
            ["sh", "-c", f"trap '' TERM; echo running; until [ -e {ended} ]; do sleep 0.01; done"]
        )
        connection = self.connect()
        self.assertEqual(connection.recv(RECEIVE_SIZE), b"running\n")
        relay.close()
        # The sidecar still runs, so the connection has not ended.
        connection.setblocking(False)
        with self.assertRaises(BlockingIOError):
            connection.recv(RECEIVE_SIZE)
        connection.setblocking(True)
        ended.touch()
        self.assertEqual(receive_all(connection), b"")

    def test_a_later_close_waits_for_the_first_close(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        terminated = directory / "terminated"
        ended = directory / "ended"
        # The sidecar records SIGTERM instead of ending, and ends when the
        # test creates the file `ended`.
        relay = self.start_relay(
            [
                "sh",
                "-c",
                f"trap 'touch {terminated}' TERM; echo running;"
                f" until [ -e {ended} ]; do sleep 0.01; done",
            ]
        )
        close_ended = relay._close_ended
        original_wait = close_ended.wait
        later_close_waits = threading.Event()
        ends_seen_by_the_later_close = []

        def wait_for_the_end(timeout=None):
            later_close_waits.set()
            result = original_wait(timeout)
            ends_seen_by_the_later_close.append(close_ended.is_set())
            return result

        connection = self.connect()
        self.assertEqual(connection.recv(RECEIVE_SIZE), b"running\n")
        first_close = threading.Thread(target=relay.close)
        first_close.start()
        # The first close sends SIGTERM, and then waits for the connection.
        deadline = time.monotonic() + WAIT_IN_SECONDS
        while not terminated.exists():
            self.assertLess(time.monotonic(), deadline, "the sidecar received no SIGTERM")
            time.sleep(0.01)
        with mock.patch.object(close_ended, "wait", wait_for_the_end):
            later_close = threading.Thread(target=relay.close)
            later_close.start()
            self.assertTrue(later_close_waits.wait(WAIT_IN_SECONDS))
            # The first close has not ended, because the sidecar still runs.
            self.assertFalse(close_ended.is_set())
            ended.touch()
            later_close.join(WAIT_IN_SECONDS)
        self.assertFalse(later_close.is_alive())
        # The wait of the later close returned after the first close ended.
        self.assertEqual(ends_seen_by_the_later_close, [True])
        first_close.join(WAIT_IN_SECONDS)
        self.assertEqual(self.warnings, [])

    def test_closes_a_connection_that_arrives_during_the_close(self):
        accepted, client = socket.socketpair()
        self.addCleanup(client.close)
        released = threading.Event()

        def accept(listener):
            released.wait(WAIT_IN_SECONDS)
            return accepted, ("127.0.0.1", 0)

        with (
            mock.patch.object(socket.socket, "accept", accept),
            mock.patch.object(sidecar_relay.subprocess, "Popen") as popen,
        ):
            relay = self.start_relay(["cat"])
            relay.close()
            released.set()
            self.assertEqual(receive_all(client), b"")
        popen.assert_not_called()
        self.assertEqual(self.warnings, [])

    def test_starts_no_sidecar_after_the_close(self):
        relay = self.start_relay(["cat"])
        relay.close()
        accepted, client = socket.socketpair()
        self.addCleanup(client.close)
        with mock.patch.object(sidecar_relay.subprocess, "Popen") as popen:
            relay._forward_through_sidecar(accepted)
        popen.assert_not_called()
        self.assertEqual(receive_all(client), b"")

    def test_warns_with_the_errors_of_a_failed_sidecar(self):
        relay = self.start_relay(
            ["sh", "-c", f"echo 'Unable to find image' >&2; exit {_DOCKER_FAILED_STATUS}"]
        )
        connection = self.connect()
        self.assertEqual(receive_all(connection), b"")
        relay.close()
        self.assertEqual(
            self.warnings,
            [f"{_NAME} exited with status {_DOCKER_FAILED_STATUS}: Unable to find image"],
        )

    def test_warns_when_the_sidecar_cannot_start(self):
        self.start_relay(["/nonexistent/docker"])
        connection = self.connect()
        # The relay warns before it closes the connection.
        self.assertEqual(receive_all(connection), b"")
        self.assertEqual(len(self.warnings), 1)
        self.assertTrue(self.warnings[0].startswith(f"cannot start {_NAME}: "))

    def test_refuses_a_port_in_use_on_the_host(self):
        with (
            socket.create_server(("127.0.0.1", self.port)),
            self.assertRaises(OSError) as raised,
        ):
            self.start_relay(["cat"])
        self.assertEqual(raised.exception.errno, errno.EADDRINUSE)


if __name__ == "__main__":
    unittest.main()
