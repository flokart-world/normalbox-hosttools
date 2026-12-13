import contextlib
import os
import select
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from normalbox.errors import CommandError
from normalbox.features.ssh import agent_filter
from normalbox.features.ssh.agent_filter import AgentFilter
from tests.connections import WAIT_IN_SECONDS, receive_all

_POLL_INTERVAL_IN_SECONDS = 0.01
_FAILURE = b"\x00\x00\x00\x01\x05"
_IDENTITIES_ANSWER = b"\x00\x00\x00\x05\x0c\x00\x00\x00\x00"


def _build_message(message_type, contents=b""):
    return (1 + len(contents)).to_bytes(4, "big") + bytes([message_type]) + contents


class _FakeAgent:
    """An agent that records what it receives, and answers each message with `reply`.

    With None as `reply`, it ends a connection at the first message. With
    `resets`, it ends a connection without reading the first message, so
    that the kernel reports a reset to the filter. With `reply_gate`, it
    waits for the event before each answer.
    """

    def __init__(self, *, test, path, reply=_IDENTITIES_ANSWER, resets=False, reply_gate=None):
        self.received = []
        self.connection_count = 0
        self.ended_connection_count = 0
        self._reply = reply
        self._resets = resets
        self._reply_gate = reply_gate
        self._listener = socket.socket(socket.AF_UNIX)
        test.addCleanup(self._listener.close)
        self._listener.bind(os.fspath(path))
        self._listener.listen()
        # The shutdown ends the accept of the thread, which the close alone
        # does not end.
        test.addCleanup(self._listener.shutdown, socket.SHUT_RDWR)
        threading.Thread(target=self._accept, daemon=True).start()

    def _answer(self, connection):
        if self._resets:
            # The message is in the socket when the connection closes.
            select.select([connection], [], [])
            return
        while data := connection.recv(65536):
            self.received.append(data)
            if self._reply is None:
                return
            if self._reply_gate is not None:
                self._reply_gate.wait(WAIT_IN_SECONDS)
            connection.sendall(self._reply)

    def _serve(self, connection):
        # The filter can end the connection before it reads the reply.
        with connection, contextlib.suppress(OSError):
            self._answer(connection)
        self.ended_connection_count += 1

    def _accept(self):
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            self.connection_count += 1
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()


class _PartsSocket:
    """A socket whose recv returns up to `part_size` bytes of `data`, and then the end."""

    def __init__(self, data, *, part_size=65536):
        self._data = data
        self._part_size = part_size
        self.requested_sizes = []

    def recv(self, size):
        self.requested_sizes.append(size)
        part = self._data[: min(size, self._part_size)]
        self._data = self._data[len(part) :]
        return part


class ReceiveMessageTest(unittest.TestCase):
    def test_returns_a_message_that_arrives_in_parts(self):
        message = _build_message(13, b"key and data")
        sock = _PartsSocket(message + _build_message(11), part_size=3)
        self.assertEqual(agent_filter._receive_message(sock), message)
        # Each read asks only for the rest of the length or of the message,
        # so it takes no byte of the next message.
        self.assertEqual(sock.requested_sizes, [4, 1, 13, 10, 7, 4, 1])
        self.assertEqual(agent_filter._receive_message(sock), _build_message(11))

    def test_returns_none_when_the_peer_ends_before_the_end_of_a_message(self):
        message = _build_message(13, b"key and data")
        for label, data in {
            "before a message": b"",
            "in the length": message[:2],
            "in the contents": message[:7],
        }.items():
            with self.subTest(label):
                self.assertIsNone(agent_filter._receive_message(_PartsSocket(data)))

    def test_rejects_a_message_without_a_type_and_a_message_longer_than_the_limit(self):
        with mock.patch.object(agent_filter, "_MAX_MESSAGE_LENGTH_IN_BYTES", 8):
            self.assertEqual(
                agent_filter._receive_message(_PartsSocket(_build_message(13, b"1234567"))),
                _build_message(13, b"1234567"),
            )
            for length in (0, 9):
                with (
                    self.subTest(length),
                    self.assertRaises(agent_filter._InvalidLengthError) as raised,
                ):
                    agent_filter._receive_message(_PartsSocket(length.to_bytes(4, "big")))
                self.assertEqual(raised.exception.length, length)


class ReporterTest(unittest.TestCase):
    def test_suppress_stops_the_warnings_of_1_kind_only(self):
        warnings = []
        reporter = agent_filter._Reporter(warnings.append)
        reporter.suppress(agent_filter._ProblemKind.FAILURE_OF_AGENT)
        reporter.warn_once("lost the agent", kind=agent_filter._ProblemKind.FAILURE_OF_AGENT)
        reporter.warn_once("failed", kind=agent_filter._ProblemKind.UNEXPECTED_ERROR)
        self.assertEqual(warnings, ["the filter of the ssh-agent failed"])


class ConnectionRegistryTest(unittest.TestCase):
    def make_socket_pair(self):
        pair = socket.socketpair()
        for sock in pair:
            self.addCleanup(sock.close)
            sock.settimeout(WAIT_IN_SECONDS)
        return pair

    def test_end_all_ends_the_held_connections_and_each_later_one(self):
        registry = agent_filter._ConnectionRegistry()
        client_connection, client_peer = self.make_socket_pair()
        agent_connection, agent_peer = self.make_socket_pair()
        late_client_connection, late_client_peer = self.make_socket_pair()
        late_agent_connection, late_agent_peer = self.make_socket_pair()
        with registry.hold(client_connection=client_connection, agent_connection=agent_connection):
            registry.end_all()
            self.assertEqual(client_peer.recv(1), b"")
            self.assertEqual(agent_peer.recv(1), b"")
        with registry.hold(
            client_connection=late_client_connection, agent_connection=late_agent_connection
        ):
            self.assertEqual(late_client_peer.recv(1), b"")
            self.assertEqual(late_agent_peer.recv(1), b"")

    def test_does_not_end_a_connection_that_is_no_longer_held(self):
        registry = agent_filter._ConnectionRegistry()
        client_connection, client_peer = self.make_socket_pair()
        agent_connection, _ = self.make_socket_pair()
        with registry.hold(client_connection=client_connection, agent_connection=agent_connection):
            pass
        registry.end_all()
        client_connection.sendall(b"x")
        self.assertEqual(client_peer.recv(1), b"x")


class _FilterTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.agent_socket = self.base / "agent.sock"
        self.filter_socket = self.base / "filter.sock"
        self.warnings = []
        self.print_traceback = self.enterContext(
            mock.patch.object(agent_filter.traceback, "print_exception")
        )

    def make_filter(self):
        return AgentFilter(
            exposed=self.filter_socket,
            original=self.agent_socket,
            warn=self.warnings.append,
        )

    def start_filter(self):
        self.enterContext(self.make_filter())

    def connect(self):
        connection = socket.socket(socket.AF_UNIX)
        self.addCleanup(connection.close)
        connection.settimeout(WAIT_IN_SECONDS)
        connection.connect(os.fspath(self.filter_socket))
        return connection

    def receive(self, connection, size):
        received = b""
        while len(received) < size:
            data = connection.recv(size - len(received))
            self.assertTrue(data, "the filter ended the connection")
            received += data
        return received

    def assert_ended(self, connection):
        # The kernel reports a reset when the filter closes a connection that
        # holds data that the filter did not read.
        with contextlib.suppress(ConnectionResetError):
            self.assertEqual(receive_all(connection), b"")

    def wait_until(self, condition):
        deadline = time.monotonic() + WAIT_IN_SECONDS
        while not condition():
            self.assertLess(time.monotonic(), deadline, "the condition did not become true")
            time.sleep(_POLL_INTERVAL_IN_SECONDS)


class AgentFilterTest(_FilterTestCase):
    def test_passes_the_requests_that_list_the_keys_and_that_sign(self):
        agent = _FakeAgent(test=self, path=self.agent_socket)
        self.start_filter()
        connection = self.connect()
        requests = [_build_message(11), _build_message(13, b"key and data")]
        for request in requests:
            connection.sendall(request)
            self.assertEqual(self.receive(connection, len(_IDENTITIES_ANSWER)), _IDENTITIES_ANSWER)
        self.assertEqual(agent.received, requests)
        self.assertEqual(self.warnings, [])

    def test_answers_a_request_of_another_type_with_a_failure_and_the_agent_does_not_get_it(self):
        agent = _FakeAgent(test=self, path=self.agent_socket)
        self.start_filter()
        connection = self.connect()
        # The first 10 types are the requests of RFC 9987 that add a key,
        # remove a key, lock the agent and name an extension. The last 3
        # types are no request of the RFC. The RFC reserves 1, defines 12 as
        # an answer of the agent, and does not assign 255.
        for message_type in (17, 18, 19, 20, 21, 22, 23, 25, 26, 27, 1, 12, 255):
            with self.subTest(message_type):
                connection.sendall(_build_message(message_type, b"contents"))
                self.assertEqual(self.receive(connection, len(_FAILURE)), _FAILURE)
        self.assertEqual(agent.received, [])

    def test_passes_a_request_after_a_refused_request_of_the_same_connection(self):
        agent = _FakeAgent(test=self, path=self.agent_socket)
        self.start_filter()
        connection = self.connect()
        connection.sendall(_build_message(17, b"a key") + _build_message(11))
        self.assertEqual(
            self.receive(connection, len(_FAILURE) + len(_IDENTITIES_ANSWER)),
            _FAILURE + _IDENTITIES_ANSWER,
        )
        self.assertEqual(agent.received, [_build_message(11)])

    def test_ends_a_connection_that_sends_a_message_without_a_type(self):
        agent = _FakeAgent(test=self, path=self.agent_socket)
        self.start_filter()
        connection = self.connect()
        connection.sendall(b"\x00\x00\x00\x00" + _build_message(11))
        self.assert_ended(connection)
        self.assertEqual(agent.received, [])
        self.assertEqual(
            self.warnings,
            [
                "the filter of the ssh-agent ended a connection from a client, because a message"
                " had the length 0"
            ],
        )

    def test_ends_a_connection_that_sends_a_message_longer_than_the_limit(self):
        agent = _FakeAgent(test=self, path=self.agent_socket)
        self.start_filter()
        with mock.patch.object(agent_filter, "_MAX_MESSAGE_LENGTH_IN_BYTES", 8):
            accepted = self.connect()
            accepted.sendall(_build_message(13, b"1234567"))
            self.assertEqual(self.receive(accepted, len(_IDENTITIES_ANSWER)), _IDENTITIES_ANSWER)
            for _ in range(2):
                refused = self.connect()
                refused.sendall(_build_message(13, b"12345678"))
                self.assert_ended(refused)
        self.assertEqual(agent.received, [_build_message(13, b"1234567")])
        self.assertEqual(
            self.warnings,
            [
                "the filter of the ssh-agent ended a connection from a client, because a message"
                " had the length 9"
            ],
        )

    def test_ends_a_connection_and_warns_once_when_the_reply_of_the_agent_is_longer_than_the_limit(
        self,
    ):
        _FakeAgent(test=self, path=self.agent_socket, reply=_build_message(12, b"123456789"))
        self.start_filter()
        with mock.patch.object(agent_filter, "_MAX_MESSAGE_LENGTH_IN_BYTES", 8):
            for _ in range(2):
                connection = self.connect()
                connection.sendall(_build_message(11))
                self.assert_ended(connection)
        self.assertEqual(
            self.warnings,
            [
                "the filter of the ssh-agent ended a connection from a client, because the agent"
                f" {str(self.agent_socket)!r} sent a message of the length 10"
            ],
        )

    def test_ends_a_connection_and_warns_when_the_agent_ends_before_its_answer(self):
        _FakeAgent(test=self, path=self.agent_socket, reply=None)
        self.start_filter()
        connection = self.connect()
        connection.sendall(_build_message(11))
        self.assert_ended(connection)
        self.assertEqual(
            self.warnings,
            [
                "the filter of the ssh-agent ended a connection from a client, because the agent"
                f" {str(self.agent_socket)!r} ended the connection before its answer"
            ],
        )

    def test_ends_a_connection_and_warns_when_the_agent_resets_its_connection(self):
        _FakeAgent(test=self, path=self.agent_socket, resets=True)
        self.start_filter()
        connection = self.connect()
        connection.sendall(_build_message(11))
        self.assert_ended(connection)
        self.assertEqual(len(self.warnings), 1)
        self.assertRegex(
            self.warnings[0],
            "^the filter of the ssh-agent ended a connection from a client, because the agent"
            f" {str(self.agent_socket)!r} failed: ",
        )

    def test_does_not_warn_when_the_box_ends_a_connection_before_the_answer(self):
        reply_gate = threading.Event()
        agent = _FakeAgent(test=self, path=self.agent_socket, reply_gate=reply_gate)
        self.start_filter()
        connection = self.connect()
        connection.sendall(_build_message(11))
        self.wait_until(lambda: agent.received == [_build_message(11)])
        connection.close()
        reply_gate.set()
        self.wait_until(lambda: agent.ended_connection_count == 1)
        self.assertEqual(self.warnings, [])

    def test_does_not_warn_when_the_box_ends_a_connection(self):
        agent = _FakeAgent(test=self, path=self.agent_socket)
        self.start_filter()
        for request in (b"", _build_message(11)[:3], _build_message(13, b"key and data")[:9]):
            with self.subTest(request):
                connection = self.connect()
                connection.sendall(request)
                connection.close()
        whole = self.connect()
        whole.sendall(_build_message(11))
        self.assertEqual(self.receive(whole, len(_IDENTITIES_ANSWER)), _IDENTITIES_ANSWER)
        self.assertEqual(agent.received, [_build_message(11)])
        self.assertEqual(self.warnings, [])

    def test_warns_once_of_each_refused_type_and_not_of_an_extension(self):
        _FakeAgent(test=self, path=self.agent_socket)
        self.start_filter()
        connection = self.connect()
        for message_type in (27, 17, 17, 22, 17, 22):
            connection.sendall(_build_message(message_type))
            self.assertEqual(self.receive(connection, len(_FAILURE)), _FAILURE)
        self.assertEqual(
            self.warnings,
            [
                "the filter of the ssh-agent refused a request of the type 17 from a client",
                "the filter of the ssh-agent refused a request of the type 22 from a client",
            ],
        )

    def test_a_connection_whose_thread_cannot_start_does_not_take_a_place_of_the_limit(self):
        _FakeAgent(test=self, path=self.agent_socket)
        self.enterContext(mock.patch.object(agent_filter, "_MAX_CONNECTIONS", 1))
        self.start_filter()
        with mock.patch.object(
            agent_filter.threading.Thread, "start", side_effect=RuntimeError("no thread")
        ):
            self.assert_ended(self.connect())
        self.wait_until(lambda: len(self.warnings) == 1)
        self.assertEqual(
            self.warnings,
            ["the filter of the ssh-agent failed on a connection: RuntimeError('no thread')"],
        )
        connection = self.connect()
        connection.sendall(_build_message(11))
        self.assertEqual(self.receive(connection, len(_IDENTITIES_ANSWER)), _IDENTITIES_ANSWER)

    def test_the_exit_succeeds_after_a_connection_whose_thread_could_not_start(self):
        _FakeAgent(test=self, path=self.agent_socket)
        with self.make_filter():
            with mock.patch.object(
                agent_filter.threading.Thread, "start", side_effect=RuntimeError("no thread")
            ):
                self.assert_ended(self.connect())
            self.wait_until(lambda: len(self.warnings) == 1)

    def test_warns_of_an_unexpected_error_of_the_accept_thread_and_accepts_the_next_connection(
        self,
    ):
        _FakeAgent(test=self, path=self.agent_socket)
        self.start_filter()
        with mock.patch.object(
            agent_filter._Listener, "_start_connection", side_effect=ValueError("a defect")
        ):
            self.assert_ended(self.connect())
            self.wait_until(lambda: len(self.warnings) == 1)
        self.assertEqual(
            self.warnings,
            ["the filter of the ssh-agent failed on a connection: ValueError('a defect')"],
        )
        connection = self.connect()
        connection.sendall(_build_message(11))
        self.assertEqual(self.receive(connection, len(_IDENTITIES_ANSWER)), _IDENTITIES_ANSWER)

    def test_refuses_a_connection_over_the_limit_and_warns_once(self):
        agent = _FakeAgent(test=self, path=self.agent_socket)
        self.enterContext(mock.patch.object(agent_filter, "_MAX_CONNECTIONS", 1))
        self.start_filter()
        first = self.connect()
        self.wait_until(lambda: agent.connection_count == 1)
        for _ in range(2):
            self.assert_ended(self.connect())
        self.assertEqual(
            self.warnings,
            [
                "the filter of the ssh-agent refused a connection from a client, because the limit"
                " of its connections is 1"
            ],
        )
        first.close()

        def accepts_a_connection():
            connection = self.connect()
            # The filter resets a connection that it refuses with unread data.
            with contextlib.suppress(ConnectionError):
                connection.sendall(_build_message(11))
                return connection.recv(len(_IDENTITIES_ANSWER)) == _IDENTITIES_ANSWER
            return False

        self.wait_until(accepts_a_connection)

    def test_ends_a_connection_and_warns_once_when_it_cannot_connect_to_the_agent(self):
        self.start_filter()
        for _ in range(2):
            self.assert_ended(self.connect())
        self.assertEqual(len(self.warnings), 1)
        self.assertRegex(
            self.warnings[0],
            f"^the filter of the ssh-agent cannot connect to {str(self.agent_socket)!r}: ",
        )

    def fail_on_a_connection(self, defect):
        expected_count = self.print_traceback.call_count + 1
        with mock.patch.object(agent_filter, "_receive_message", side_effect=defect):
            self.assert_ended(self.connect())
            self.wait_until(lambda: self.print_traceback.call_count == expected_count)

    def test_warns_once_of_the_unexpected_errors_and_serves_the_next_connection(self):
        _FakeAgent(test=self, path=self.agent_socket)
        self.start_filter()
        defects = [ValueError("a defect"), KeyError("another defect")]
        for defect in defects:
            self.fail_on_a_connection(defect)
        self.assertEqual(
            self.warnings,
            ["the filter of the ssh-agent failed on a connection: ValueError('a defect')"],
        )
        self.assertEqual(self.print_traceback.mock_calls, [mock.call(defect) for defect in defects])
        connection = self.connect()
        connection.sendall(_build_message(11))
        self.assertEqual(self.receive(connection, len(_IDENTITIES_ANSWER)), _IDENTITIES_ANSWER)

    def test_connects_to_an_agent_that_started_after_the_filter(self):
        self.start_filter()
        _FakeAgent(test=self, path=self.agent_socket)
        connection = self.connect()
        connection.sendall(_build_message(11))
        self.assertEqual(self.receive(connection, len(_IDENTITIES_ANSWER)), _IDENTITIES_ANSWER)

    def test_only_the_owner_can_connect_to_the_socket(self):
        self.start_filter()
        self.assertEqual(stat.S_IMODE(self.filter_socket.stat().st_mode), 0o600)

    def test_reports_a_start_that_fails_after_the_bind_and_listens_no_longer(self):
        cases = {
            "mode": mock.patch.object(
                agent_filter.os, "chmod", side_effect=PermissionError("denied")
            ),
            "thread": mock.patch.object(
                agent_filter.threading.Thread, "start", side_effect=RuntimeError("denied")
            ),
        }
        for label, failure in cases.items():
            with self.subTest(label):
                self.filter_socket.unlink(missing_ok=True)
                with (
                    failure,
                    self.assertRaisesRegex(
                        CommandError,
                        f"^cannot start the filter on {str(self.filter_socket)!r}: denied$",
                    ),
                ):
                    self.start_filter()
                with self.assertRaises(ConnectionRefusedError):
                    self.connect()

    def test_warns_once_when_it_cannot_accept_and_accepts_the_next_connection(self):
        _FakeAgent(test=self, path=self.agent_socket)
        self.enterContext(
            mock.patch.object(
                agent_filter, "_ACCEPT_RETRY_INTERVAL_IN_SECONDS", _POLL_INTERVAL_IN_SECONDS
            )
        )
        real_accept = socket.socket.accept
        failures = [OSError("no descriptor"), OSError("no descriptor")]

        def accept(listener):
            if failures:
                raise failures.pop()
            return real_accept(listener)

        with mock.patch.object(agent_filter.socket.socket, "accept", accept):
            self.start_filter()
            connection = self.connect()
            connection.sendall(_build_message(11))
            self.assertEqual(self.receive(connection, len(_IDENTITIES_ANSWER)), _IDENTITIES_ANSWER)
        self.assertEqual(
            self.warnings,
            ["the filter of the ssh-agent cannot accept a connection from a client: no descriptor"],
        )

    def test_reports_a_path_on_which_it_cannot_listen(self):
        self.filter_socket.write_text("")
        with self.assertRaisesRegex(
            CommandError, f"^cannot start the filter on {str(self.filter_socket)!r}: "
        ):
            self.start_filter()

    def test_the_exit_ends_the_connections_without_a_warning(self):
        agent = _FakeAgent(test=self, path=self.agent_socket)
        with self.make_filter():
            idle = self.connect()
            self.wait_until(lambda: agent.connection_count == 1)
        self.assert_ended(idle)
        self.wait_until(lambda: agent.ended_connection_count == 1)
        self.assertEqual(self.warnings, [])

    def test_the_exit_ends_a_request_that_waits_for_the_agent_without_a_warning(self):
        reply_gate = threading.Event()
        self.addCleanup(reply_gate.set)
        agent = _FakeAgent(test=self, path=self.agent_socket, reply_gate=reply_gate)
        with self.make_filter():
            waiting = self.connect()
            waiting.sendall(_build_message(13))
            self.wait_until(lambda: agent.received == [_build_message(13)])
        self.assert_ended(waiting)
        self.assertEqual(self.warnings, [])


class AgentFilterWithOpenSshTest(_FilterTestCase):
    def setUp(self):
        super().setUp()
        agent = subprocess.Popen(
            ["ssh-agent", "-D", "-a", os.fspath(self.agent_socket)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(agent.wait)
        self.addCleanup(agent.terminate)
        # ssh-add exits with 2 when it cannot connect to the agent
        # (ssh-add(1)), and the socket exists before the agent listens.
        self.wait_until(
            lambda: self.run_tool(["ssh-add", "-l"], auth_sock=self.agent_socket).returncode != 2
        )
        self.key = self.make_key("key")
        adding = self.run_tool(["ssh-add", "-q", os.fspath(self.key)], auth_sock=self.agent_socket)
        self.assertEqual(adding.returncode, 0, adding.stderr)
        self.start_filter()

    def make_key(self, name):
        key = self.base / name
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", os.fspath(key)], check=True
        )
        return key

    def run_tool(self, command, *, auth_sock):
        return subprocess.run(
            command,
            env={**os.environ, "SSH_AUTH_SOCK": os.fspath(auth_sock)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=WAIT_IN_SECONDS,
        )

    def list_keys(self, *, auth_sock):
        return self.run_tool(["ssh-add", "-L"], auth_sock=auth_sock).stdout

    def test_a_client_lists_the_keys_and_signs_through_the_filter(self):
        public_key = self.key.with_suffix(".pub").read_text()
        self.assertEqual(self.list_keys(auth_sock=self.filter_socket), public_key)
        data = self.base / "data"
        data.write_text("data")
        signing = self.run_tool(
            [
                "ssh-keygen",
                "-Y",
                "sign",
                "-f",
                os.fspath(self.key.with_suffix(".pub")),
                "-n",
                "test",
                os.fspath(data),
            ],
            auth_sock=self.filter_socket,
        )
        self.assertEqual(signing.returncode, 0, signing.stderr)
        self.assertTrue((self.base / "data.sig").exists())

    def test_a_client_cannot_change_the_agent_through_the_filter(self):
        other_key = self.make_key("other")
        keys_before = self.list_keys(auth_sock=self.agent_socket)
        # Each command fails also when the agent refuses its request, so the
        # warning shows that the filter refused the request.
        commands = {
            "add a key": (17, ["ssh-add", os.fspath(other_key)]),
            "remove a key": (18, ["ssh-add", "-d", os.fspath(self.key.with_suffix(".pub"))]),
            "remove all keys": (19, ["ssh-add", "-D"]),
            "load a provider": (20, ["ssh-add", "-s", "/usr/lib/provider.so"]),
        }
        for label, (message_type, command) in commands.items():
            with self.subTest(label):
                result = self.run_tool(command, auth_sock=self.filter_socket)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    f"the filter of the ssh-agent refused a request of the type {message_type}"
                    " from a client",
                    self.warnings,
                )
                self.assertEqual(self.list_keys(auth_sock=self.agent_socket), keys_before)
