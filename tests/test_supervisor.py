import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from normalbox import supervisor, supervisor_control
from normalbox.errors import CommandError
from normalbox.forward import Forward, ForwardChange, ForwardRegistry
from normalbox.workspace import Workspace
from tests.grant_fixtures import make_grant

PORT = 47100
_FORWARD = Forward(host_port=8080, box_port=3000)
_CHANGE = ForwardChange(forwards_to_create=(_FORWARD,))
_TIMEOUT_IN_SEC = 5


class _FakeChrome:
    """A ChromeWithLinkHook whose process runs until close is called."""

    def __init__(self, *, exits_on_close=True, exit_error=None, close_error=None):
        self.exited = threading.Event()
        self.exits_on_close = exits_on_close
        self.exit_error = exit_error
        self.close_error = close_error
        self.closes = []

    def wait(self):
        self.exited.wait(_TIMEOUT_IN_SEC)
        if self.exit_error:
            raise self.exit_error

    def close(self, *, timeout_in_seconds):
        self.closes.append(timeout_in_seconds)
        if self.close_error:
            raise self.close_error
        if self.exits_on_close:
            self.exited.set()
        return self.exits_on_close


class SupervisorContextTest(unittest.TestCase):
    def stop_once(self, *, all_steps_succeeded=True):
        if not self.stopped:
            self.stopped = True
            self.context.stop(lambda: all_steps_succeeded)

    def make_context(self):
        made = supervisor.SupervisorContext(
            ws=self.ws,
            port=PORT,
            request_stop=self.request_stop,
            print_warning=self.warnings.append,
        )
        self.addCleanup(self.stop_once)
        return made

    def new_chrome(self, *args, **kwargs):
        chrome = self.chromes.pop(0) if self.chromes else _FakeChrome()
        self.addCleanup(chrome.exited.set)
        return chrome

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.base / "run")}))
        self.ws = Workspace(make_grant(name="my-ws", path=self.base))
        self.stop_requested = threading.Event()
        self.request_stop = mock.Mock(side_effect=self.stop_requested.set)
        self.warnings = []
        # The stop waits for the server to check whether it must end.
        self.enterContext(mock.patch.object(supervisor, "_SHUTDOWN_POLL_INTERVAL_IN_SECONDS", 0.01))
        self.chromes = []
        self.start_window = self.enterContext(
            mock.patch.object(
                supervisor.browser, "start_chrome_with_link_hook", side_effect=self.new_chrome
            )
        )
        self.launcher = mock.Mock()
        self.app = mock.Mock()
        self.before_open = mock.Mock()
        self.forward_registry = mock.Mock(spec=ForwardRegistry)
        self.forward_registry.snapshot.return_value = ()
        self.stopped = False
        self.context = self.make_context()

    def request(self, command):
        return supervisor_control.send_request_to_supervisor(
            {"command": command}, ws=self.ws, timeout_in_seconds=_TIMEOUT_IN_SEC
        )

    def request_forward(self, change=_CHANGE):
        return supervisor_control.send_request_to_supervisor(
            supervisor_control.build_forward_request(change),
            ws=self.ws,
            timeout_in_seconds=_TIMEOUT_IN_SEC,
        )

    def send_raw_request(self, command):
        """Sends a request on a socket of the test, and returns the socket for the reply."""
        client = self.enterContext(socket.socket(socket.AF_UNIX))
        client.settimeout(_TIMEOUT_IN_SEC)
        client.connect(str(supervisor_control.control_socket_path(self.ws)))
        client.sendall(json.dumps({"command": command}).encode() + b"\n")
        return client

    def wait_until_no_chrome_runs(self):
        """Waits until the registry has removed each Chrome, and fails at the deadline."""
        deadline = threading.Event()
        timer = threading.Timer(_TIMEOUT_IN_SEC, deadline.set)
        timer.start()
        self.addCleanup(timer.cancel)
        while self.request("status")["chrome_running"]:
            self.assertFalse(deadline.wait(0.01), "the context kept the Chrome")

    def enter_running(self):
        self.context.enter_running(
            launcher=self.launcher,
            app=self.app,
            before_open=self.before_open,
            forward_registry=self.forward_registry,
        )

    def answers_during_the_cleanup(self):
        """Stops the context, and returns the answers to 3 requests in its cleanup.

        The requests are an open, a forward and a status, in this order.
        """
        answers = []

        def clean_up():
            answers.append(supervisor_control.find_error(self.request("open")))
            answers.append(supervisor_control.find_error(self.request_forward()))
            answers.append(self.request("status")["state"])
            return True

        self.stopped = True
        self.assertTrue(self.context.stop(clean_up))
        return answers

    def test_reports_the_state_and_the_port(self):
        self.assertEqual(
            self.request("status"),
            {
                "state": "starting",
                "app_name": "vscode",
                "port": PORT,
                "started_at": None,
                "chrome_running": False,
                "warnings": {"count": 0, "last": None},
                "forwards": [],
            },
        )
        self.enter_running()
        self.forward_registry.snapshot.return_value = (_FORWARD,)
        status = supervisor_control.StatusReply.from_message(self.request("status"))
        self.assertEqual(status.state, supervisor_control.WorkspaceState.RUNNING)
        self.assertIsNotNone(status.started_at)
        self.assertEqual(status.forwards, (_FORWARD,))

    def test_opens_a_window_only_while_running(self):
        self.assertEqual(self.request("open"), {"error": "my-ws is starting. Try again later."})
        self.enter_running()
        self.assertEqual(self.request("open"), {"warnings": {"count": 0, "last": None}})
        self.start_window.assert_called_once_with(
            launcher=self.launcher,
            app=self.app,
            port=PORT,
            before_open=self.before_open,
            warn=self.context.warn,
        )
        self.assertTrue(self.request("status")["chrome_running"])

    def test_refuses_a_window_and_a_forward_during_a_stop_before_the_start_ends(self):
        self.assertEqual(
            self.answers_during_the_cleanup(),
            ["my-ws is stopping", "my-ws is stopping", "stopping"],
        )
        self.start_window.assert_not_called()

    def test_changes_the_forwards_only_while_running(self):
        self.assertEqual(self.request_forward(), {"error": "my-ws is starting. Try again later."})
        self.enter_running()
        self.forward_registry.apply.return_value = (_FORWARD,)
        self.assertEqual(
            supervisor_control.ForwardReply.from_message(self.request_forward()),
            supervisor_control.ForwardReply(forwards=(_FORWARD,)),
        )
        self.forward_registry.apply.assert_called_once_with(_CHANGE)

    def test_refuses_a_change_of_the_forwards_during_a_stop(self):
        self.enter_running()
        self.assertEqual(
            self.answers_during_the_cleanup(),
            ["my-ws is stopping", "my-ws is stopping", "stopping"],
        )
        self.forward_registry.apply.assert_not_called()

    def test_reports_a_change_of_the_forwards_that_fails(self):
        self.enter_running()
        self.forward_registry.apply.side_effect = CommandError(
            "no forward uses port 8080 on the host"
        )
        self.assertEqual(self.request_forward(), {"error": "no forward uses port 8080 on the host"})

    def test_reports_a_window_that_cannot_start(self):
        self.enter_running()
        self.start_window.side_effect = CommandError("cannot start chrome")
        self.assertEqual(self.request("open"), {"error": "cannot start chrome"})
        self.assertFalse(self.request("status")["chrome_running"])

    def test_removes_a_chrome_that_exits_and_warns_about_a_failure(self):
        self.enter_running()
        chrome = _FakeChrome(exit_error=CommandError("chrome exited with status 21"))
        self.chromes.append(chrome)
        self.request("open")
        chrome.exited.set()
        self.wait_until_no_chrome_runs()
        self.assertEqual(self.warnings, ["chrome exited with status 21"])

    def test_stop_closes_each_chrome_and_reports_a_failure(self):
        self.enter_running()
        chromes = [
            _FakeChrome(close_error=ValueError("closed pipe")),
            _FakeChrome(exits_on_close=False),
            _FakeChrome(),
        ]
        self.chromes.extend(chromes)
        for _ in chromes:
            self.request("open")
        self.stopped = True
        self.assertFalse(self.context.stop(lambda: True))
        self.assertEqual(sorted(len(chrome.closes) for chrome in chromes), [1, 1, 1])
        self.assertEqual(len(self.warnings), 2)
        self.assertIn(
            "cannot close Chrome of my-ws: ValueError('closed pipe'). "
            + supervisor.browser.build_orphan_window_warning("my-ws"),
            self.warnings,
        )
        self.assertIn(
            "Chrome of my-ws did not exit in 10 seconds, so normalbox ended its process. "
            + supervisor.browser.build_orphan_window_warning("my-ws"),
            self.warnings,
        )

    def test_a_stop_request_gets_its_reply_when_the_cleanup_raises(self):
        client = self.send_raw_request("stop")
        self.assertTrue(self.stop_requested.wait(_TIMEOUT_IN_SEC))
        self.stopped = True
        with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
            self.context.stop(mock.Mock(side_effect=RuntimeError("cleanup failed")))
        self.assertEqual(client.makefile("rb").readline(), b'{"all_steps_succeeded": false}\n')

    def test_stop_returns_the_result_of_the_cleanup(self):
        self.stopped = True
        self.assertFalse(self.context.stop(lambda: False))

    def test_stop_closes_the_chromes_before_the_cleanup(self):
        self.enter_running()
        chrome = _FakeChrome()
        self.chromes.append(chrome)
        self.request("open")
        closed_at_cleanup = []
        self.stopped = True
        self.context.stop(lambda: closed_at_cleanup.append(chrome.closes == [10]) or True)
        self.assertEqual(closed_at_cleanup, [True])

    def test_stop_requests_get_their_reply_after_the_stop(self):
        # Each request has a thread of its own, so the test counts the stop
        # requests that have arrived.
        arrivals = self.enterContext(
            mock.patch.object(
                self.context, "_request_stop_once", wraps=self.context._request_stop_once
            )
        )
        first = self.send_raw_request("stop")
        second = self.send_raw_request("stop")
        deadline = time.monotonic() + _TIMEOUT_IN_SEC
        while arrivals.call_count < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(arrivals.call_count, 2)
        self.stop_once(all_steps_succeeded=False)
        for client in (first, second):
            self.assertEqual(client.makefile("rb").readline(), b'{"all_steps_succeeded": false}\n')
        self.request_stop.assert_called_once_with()

    def test_the_stop_waits_for_the_reply_to_each_stop_request(self):
        # server_close waits for the thread of each request while
        # block_on_close is true and daemon_threads is false (socketserver).
        # The thread of a stop request replies after _stopped is set.
        server = self.context._server
        self.assertTrue(server.block_on_close)
        self.assertFalse(server.daemon_threads)
        stopped_at_close = []
        close = server.server_close

        def record_and_close():
            stopped_at_close.append(self.context._stopped.is_set())
            close()

        self.enterContext(mock.patch.object(server, "server_close", record_and_close))
        self.stop_once()
        self.assertEqual(stopped_at_close, [True])

    def test_counts_the_warnings_for_the_status_and_the_open(self):
        self.enter_running()
        self.context.warn("the relay cannot start")
        self.context.warn("the link hook ended")
        for command in ("status", "open"):
            with self.subTest(command):
                reply = self.request(command)
                self.assertEqual(reply["warnings"], {"count": 2, "last": "the link hook ended"})
        self.assertEqual(self.warnings, ["the relay cannot start", "the link hook ended"])

    def test_answers_each_command_other_than_stop(self):
        self.enter_running()
        self.forward_registry.apply.return_value = ()
        requests = {
            supervisor_control.ControlCommand.STATUS: supervisor_control.build_request(
                supervisor_control.ControlCommand.STATUS
            ),
            supervisor_control.ControlCommand.OPEN: supervisor_control.build_request(
                supervisor_control.ControlCommand.OPEN
            ),
            supervisor_control.ControlCommand.FORWARD: supervisor_control.build_forward_request(
                ForwardChange()
            ),
        }
        self.assertEqual(
            set(requests),
            set(supervisor_control.ControlCommand) - {supervisor_control.ControlCommand.STOP},
        )
        for command, request in requests.items():
            with self.subTest(command):
                reply = supervisor_control.send_request_to_supervisor(
                    request, ws=self.ws, timeout_in_seconds=_TIMEOUT_IN_SEC
                )
                self.assertIsNone(supervisor_control.find_error(reply))

    def test_warns_about_a_stop_request_that_cannot_get_its_reply(self):
        client = self.send_raw_request("stop")
        self.assertTrue(self.stop_requested.wait(_TIMEOUT_IN_SEC))
        with mock.patch.object(
            supervisor_control.ControlConnection, "reply", side_effect=BrokenPipeError("gone")
        ):
            self.stop_once()
        self.assertEqual(self.warnings, ["cannot answer a request: BrokenPipeError('gone')"])
        self.assertEqual(client.recv(1), b"")

    def test_answers_an_unknown_command_with_an_error(self):
        self.assertEqual(self.request("reboot"), {"error": "unknown command 'reboot'"})

    def test_keeps_answering_after_a_request_that_is_not_valid(self):
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(supervisor_control.control_socket_path(self.ws)))
            client.sendall(b"[]\n")
            client.settimeout(_TIMEOUT_IN_SEC)
            self.assertEqual(client.recv(1), b"")
        self.assertEqual(self.request("status")["state"], "starting")
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("not a JSON object", self.warnings[0])

    def test_stop_removes_the_socket(self):
        self.stop_once()
        self.assertFalse(supervisor_control.control_socket_path(self.ws).exists())
        with self.assertRaises(supervisor_control.SupervisorUnreachable):
            self.request("status")

    def test_warns_about_an_error_of_an_accept(self):
        with mock.patch.object(
            supervisor_control.socket.socket, "accept", side_effect=OSError("too many open files")
        ):
            # The connection makes the server try an accept.
            self.send_raw_request("status")
            deadline = time.monotonic() + _TIMEOUT_IN_SEC
            while not self.warnings and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(self.warnings, ["cannot accept a request: too many open files"])

    def test_stops_the_workspace_when_its_server_ends(self):
        # serve_forever calls service_actions in its loop, so the error ends
        # the real loop.
        self.enterContext(
            mock.patch.object(
                supervisor_control.ControlServer,
                "service_actions",
                side_effect=ValueError("a bad hook"),
            )
        )
        self.assertTrue(self.stop_requested.wait(_TIMEOUT_IN_SEC))
        self.assertEqual(
            self.warnings, ["stopping my-ws, because its server ended: ValueError('a bad hook')"]
        )

    def test_reports_a_socket_that_cannot_be_created(self):
        other = Workspace(make_grant(name="other", path=self.base))
        supervisor_control.control_socket_path(other).mkdir(parents=True)
        (supervisor_control.control_socket_path(other) / "entry").write_text("")
        with self.assertRaisesRegex(CommandError, "cannot listen on .*control.sock"):
            supervisor.SupervisorContext(
                ws=other, port=PORT, request_stop=mock.Mock(), print_warning=mock.Mock()
            )


class ChromeRegistryTest(unittest.TestCase):
    def test_refuses_to_open_after_close_all(self):
        ws = Workspace(make_grant(name="my-ws", path=Path(tempfile.gettempdir()).resolve()))
        registry = supervisor._ChromeRegistry(ws=ws, warn=mock.Mock())
        registry.accept_windows(
            launcher=mock.Mock(), app=mock.Mock(), port=PORT, before_open=mock.Mock()
        )
        self.assertTrue(registry.close_all())
        with (
            mock.patch.object(supervisor.browser, "start_chrome_with_link_hook") as start_window,
            self.assertRaisesRegex(CommandError, "my-ws is stopping"),
        ):
            registry.open()
        start_window.assert_not_called()

    def test_closes_a_chrome_that_started_during_close_all(self):
        ws = Workspace(make_grant(name="my-ws", path=Path(tempfile.gettempdir()).resolve()))
        warnings = []
        registry = supervisor._ChromeRegistry(ws=ws, warn=warnings.append)
        registry.accept_windows(
            launcher=mock.Mock(), app=mock.Mock(), port=PORT, before_open=mock.Mock()
        )
        chrome = _FakeChrome()

        def start_window(*args, **kwargs):
            # A stop arrives while Chrome starts.
            self.assertTrue(registry.close_all())
            return chrome

        with (
            mock.patch.object(
                supervisor.browser, "start_chrome_with_link_hook", side_effect=start_window
            ),
            self.assertRaisesRegex(CommandError, "my-ws is stopping"),
        ):
            registry.open()
        self.assertEqual(chrome.closes, [10])
        self.assertFalse(registry.any_running())
        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()
