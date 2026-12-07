import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from normalbox import supervisor_control
from normalbox.errors import CommandError
from normalbox.forward import Forward, ForwardChange
from normalbox.workspace import Workspace
from tests.grant_fixtures import make_grant

_TIMEOUT_IN_SEC = 5


class ControlTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.base / "run")}))
        self.ws = Workspace(make_grant(name="my-ws", path=self.base))
        self.path = supervisor_control.control_socket_path(self.ws)
        self.accept_errors = []

    def start_server(self, handle):
        """Starts a server that answers each connection with `handle`."""
        server = supervisor_control.ControlServer(
            ws=self.ws, handle=handle, report_accept_error=self.accept_errors.append
        )
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    @staticmethod
    def reply_empty(connection):
        # The reply waits for the request, because a server that closes the
        # connection first can make the send of the request fail.
        connection.read_request()
        connection.reply({})

    def test_carries_a_request_and_its_reply(self):
        requests = []

        def answer(connection):
            requests.append(connection.read_request())
            connection.reply({"state": "running"})

        self.start_server(answer)
        reply = supervisor_control.send_request_to_supervisor(
            {"command": "status"}, ws=self.ws, timeout_in_seconds=_TIMEOUT_IN_SEC
        )
        self.assertEqual(reply, {"state": "running"})
        self.assertEqual(requests, [{"command": "status"}])

    def test_the_socket_is_in_the_private_runtime_directory(self):
        self.start_server(mock.Mock())
        self.assertTrue(self.path.is_socket())
        self.assertEqual(os.stat(self.path.parent).st_mode & 0o777, 0o700)

    def test_reports_a_missing_supervisor(self):
        with self.assertRaises(supervisor_control.SupervisorUnreachable):
            supervisor_control.send_request_to_supervisor(
                {"command": "status"}, ws=self.ws, timeout_in_seconds=_TIMEOUT_IN_SEC
            )

    def test_reports_the_socket_of_a_killed_supervisor(self):
        self.path.parent.mkdir(parents=True)
        with socket.socket(socket.AF_UNIX) as left:
            left.bind(str(self.path))
        with self.assertRaises(supervisor_control.SupervisorUnreachable):
            supervisor_control.send_request_to_supervisor(
                {"command": "status"}, ws=self.ws, timeout_in_seconds=_TIMEOUT_IN_SEC
            )

    def test_a_server_replaces_the_socket_of_a_killed_supervisor(self):
        self.path.parent.mkdir(parents=True)
        with socket.socket(socket.AF_UNIX) as left:
            left.bind(str(self.path))
        self.start_server(self.reply_empty)
        self.assertEqual(
            supervisor_control.send_request_to_supervisor(
                {}, ws=self.ws, timeout_in_seconds=_TIMEOUT_IN_SEC
            ),
            {},
        )

    def test_reports_a_socket_that_cannot_be_reached(self):
        with (
            mock.patch.object(
                supervisor_control.socket.socket, "connect", side_effect=PermissionError("denied")
            ),
            self.assertRaisesRegex(CommandError, "cannot connect to .*control.sock: denied"),
        ):
            supervisor_control.send_request_to_supervisor(
                {}, ws=self.ws, timeout_in_seconds=_TIMEOUT_IN_SEC
            )

    def test_a_server_that_cannot_bind_closes_its_socket(self):
        sockets = []
        real_socket = supervisor_control.socket.socket

        def recording_socket(*args, **kwargs):
            sockets.append(real_socket(*args, **kwargs))
            return sockets[-1]

        with (
            mock.patch.object(supervisor_control.socket, "socket", side_effect=recording_socket),
            mock.patch.object(real_socket, "bind", side_effect=OSError("in use")),
            self.assertRaisesRegex(OSError, "in use"),
        ):
            supervisor_control.ControlServer(
                ws=self.ws, handle=mock.Mock(), report_accept_error=mock.Mock()
            )
        self.assertEqual(sockets[-1].fileno(), -1)
        # The failed server has released its lock.
        supervisor_control.ControlServer(
            ws=self.ws, handle=mock.Mock(), report_accept_error=mock.Mock()
        ).server_close()

    def test_reports_the_first_error_of_each_series_of_failed_accepts(self):
        server = supervisor_control.ControlServer(
            ws=self.ws, handle=mock.Mock(), report_accept_error=self.accept_errors.append
        )
        self.addCleanup(server.server_close)
        first = OSError("too many open files")
        second = OSError("too many open files again")
        third = OSError("too many open files after a success")
        accepted = (mock.Mock(), "")
        with (
            mock.patch.object(
                supervisor_control.socket.socket,
                "accept",
                side_effect=[first, second, accepted, third],
            ),
            mock.patch.object(supervisor_control.time, "sleep") as sleep,
        ):
            with self.assertRaises(OSError):
                server.get_request()
            with self.assertRaises(OSError):
                server.get_request()
            self.assertEqual(server.get_request(), accepted)
            with self.assertRaises(OSError):
                server.get_request()
        self.assertEqual(self.accept_errors, [first, third])
        self.assertEqual(sleep.call_args_list, [mock.call(1)] * 3)

    def test_close_removes_the_socket(self):
        server = supervisor_control.ControlServer(
            ws=self.ws, handle=mock.Mock(), report_accept_error=mock.Mock()
        )
        self.assertTrue(self.path.is_socket())
        server.server_close()
        self.assertFalse(self.path.exists())

    def test_reports_a_lock_that_cannot_be_taken(self):
        self.path.parent.mkdir(parents=True)
        with (
            mock.patch.object(
                supervisor_control.fcntl, "flock", side_effect=PermissionError("denied")
            ),
            mock.patch.object(supervisor_control.os, "close", wraps=os.close) as close,
            self.assertRaisesRegex(PermissionError, "denied"),
        ):
            supervisor_control.ControlServer(
                ws=self.ws, handle=mock.Mock(), report_accept_error=mock.Mock()
            )
        close.assert_called_once()
        self.assertFalse(self.path.exists())

    def test_refuses_to_take_the_socket_of_a_running_server(self):
        self.start_server(self.reply_empty)
        with self.assertRaisesRegex(
            supervisor_control.ControlServerExists, "another server holds .*control.lock"
        ):
            supervisor_control.ControlServer(
                ws=self.ws, handle=mock.Mock(), report_accept_error=mock.Mock()
            )
        self.assertEqual(
            supervisor_control.send_request_to_supervisor(
                {}, ws=self.ws, timeout_in_seconds=_TIMEOUT_IN_SEC
            ),
            {},
        )

    def test_reports_a_reply_that_is_truncated_or_not_valid(self):
        cases = {
            "not an object": (b"[1]\n", ValueError, "not a JSON object"),
            # The json module writes the message of this error.
            "not JSON": (b"x\n", json.JSONDecodeError, ""),
            "no end": (b"{}", CommandError, "no reply from the supervisor of my-ws"),
        }
        self.path.parent.mkdir(parents=True)
        # A plain socket is used in place of the supervisor, so that it can send any bytes.
        server = self.enterContext(socket.socket(socket.AF_UNIX))
        server.bind(str(self.path))
        server.listen()

        def answer(reply_bytes):
            connection, _ = server.accept()
            with connection:
                connection.recv(4096)
                connection.sendall(reply_bytes)

        for label, (case_bytes, error_class, message) in cases.items():
            thread = threading.Thread(target=answer, args=(case_bytes,))
            thread.start()
            with self.subTest(label), self.assertRaisesRegex(error_class, message):
                supervisor_control.send_request_to_supervisor(
                    {}, ws=self.ws, timeout_in_seconds=_TIMEOUT_IN_SEC
                )
            thread.join(_TIMEOUT_IN_SEC)

    def test_reports_a_supervisor_that_does_not_reply_in_time(self):
        replied = threading.Event()
        self.start_server(lambda connection: replied.wait(_TIMEOUT_IN_SEC))
        # The cleanups run in reverse order, so the server ends its wait
        # before server_close waits for its thread.
        self.addCleanup(replied.set)
        with self.assertRaisesRegex(supervisor_control.SupervisorTimeout, "did not reply in time"):
            supervisor_control.send_request_to_supervisor({}, ws=self.ws, timeout_in_seconds=0.1)

    def test_refuses_a_message_that_is_too_long(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        right.sendall(b"x" * 70000)
        with self.assertRaisesRegex(ValueError, "longer than 65536 bytes"):
            supervisor_control._receive_message(left)

    def test_a_status_reply_has_a_fixed_form(self):
        message = {
            "state": "running",
            "app_name": "vscode",
            "port": 47100,
            "started_at": None,
            "chrome_running": True,
            "warnings": {"count": 1, "last": "the relay cannot start"},
            "forwards": [{"host_port": 8080, "box_port": 3000}],
        }
        reply = supervisor_control.StatusReply(
            state=supervisor_control.WorkspaceState.RUNNING,
            app_name="vscode",
            port=47100,
            started_at=None,
            chrome_running=True,
            warnings=supervisor_control.WarningSummary(count=1, last="the relay cannot start"),
            forwards=(Forward(host_port=8080, box_port=3000),),
        )
        self.assertEqual(json.loads(json.dumps(reply.to_message())), message)
        self.assertEqual(supervisor_control.StatusReply.from_message(message), reply)

    def test_an_open_reply_has_a_fixed_form(self):
        reply = supervisor_control.OpenReply(
            warnings=supervisor_control.WarningSummary(count=1, last="the link hook ended")
        )
        message = {"warnings": {"count": 1, "last": "the link hook ended"}}
        self.assertEqual(reply.to_message(), message)
        self.assertEqual(supervisor_control.OpenReply.from_message(message), reply)

    def test_a_stop_reply_has_a_fixed_form(self):
        reply = supervisor_control.StopReply(all_steps_succeeded=False)
        self.assertEqual(reply.to_message(), {"all_steps_succeeded": False})
        self.assertEqual(
            supervisor_control.StopReply.from_message({"all_steps_succeeded": False}), reply
        )

    def test_a_forward_reply_has_a_fixed_form(self):
        message = {
            "forwards": [
                {"host_port": 8080, "box_port": 3000},
                {"host_port": 9000, "box_port": 9000},
            ]
        }
        reply = supervisor_control.ForwardReply(
            forwards=(
                Forward(host_port=8080, box_port=3000),
                Forward(host_port=9000, box_port=9000),
            )
        )
        self.assertEqual(json.loads(json.dumps(reply.to_message())), message)
        self.assertEqual(supervisor_control.ForwardReply.from_message(message), reply)

    def test_a_forward_request_carries_its_change(self):
        change = ForwardChange(
            delete_all=True,
            host_ports_to_delete=(8080, 9000),
            forwards_to_create=(Forward(host_port=8080, box_port=3000),),
        )
        request = json.loads(json.dumps(supervisor_control.build_forward_request(change)))
        self.assertEqual(
            request,
            {
                "command": "forward",
                "change": {
                    "delete_all": True,
                    "host_ports_to_delete": [8080, 9000],
                    "forwards_to_create": [{"host_port": 8080, "box_port": 3000}],
                },
            },
        )
        self.assertEqual(
            supervisor_control.parse_command(request), supervisor_control.ControlCommand.FORWARD
        )
        self.assertEqual(supervisor_control.parse_forward_change(request), change)

    def test_a_request_carries_its_command(self):
        request = supervisor_control.build_request(supervisor_control.ControlCommand.STOP)
        self.assertEqual(json.loads(json.dumps(request)), {"command": "stop"})
        self.assertEqual(
            supervisor_control.parse_command(request), supervisor_control.ControlCommand.STOP
        )

    def test_refuses_a_request_without_a_known_command(self):
        cases = {
            "unknown": ({"command": "reboot"}, "unknown command 'reboot'"),
            "missing": ({}, "unknown command None"),
        }
        for label, (request, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(ValueError, f"^{message}$"):
                supervisor_control.parse_command(request)

    def test_an_error_reply_has_a_fixed_form(self):
        self.assertEqual(supervisor_control.build_error_reply("bad"), {"error": "bad"})

    def test_finds_the_error_of_a_reply(self):
        self.assertEqual(
            supervisor_control.find_error(supervisor_control.build_error_reply("bad")), "bad"
        )
        self.assertIsNone(supervisor_control.find_error({}))


if __name__ == "__main__":
    unittest.main()
