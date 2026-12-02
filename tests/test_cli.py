import contextlib
import fcntl
import http.server
import io
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import NamedTuple
from unittest import mock

from normalbox import browser, cli
from normalbox.compose import compose_file_path
from normalbox.config import Config, Feature
from normalbox.control import StatusReply
from normalbox.errors import CommandError
from normalbox.trust import Trust, WorkspaceGrant
from normalbox.workspace import Workspace


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _layer_build_command(command):
    layer = mock.MagicMock()
    layer.return_value.__enter__.return_value = command
    return layer


_TIMEOUT_IN_SEC = 5


def _status_message(state, **fields):
    """Returns the message of a status reply in `state`, with `fields` in place of the defaults."""
    return {
        "state": state,
        "port": 47100,
        "started_at": None,
        "chrome_running": False,
        "warnings": {"count": 0, "last": None},
        **fields,
    }


def _supervisor_class(events=None, *, stop_result=None):
    """Returns a mock of Supervisor whose stop runs the cleanup that _supervise gives it.

    The stop adds "stop" and then ("cleanup returns", <result>) to `events`.
    It returns `stop_result`, or the result of the cleanup when
    `stop_result` is None.
    """
    events = [] if events is None else events
    supervisor_class = mock.Mock()

    def stop(clean_up):
        events.append("stop")
        cleanup_result = clean_up()
        events.append(("cleanup returns", cleanup_result))
        return cleanup_result if stop_result is None else stop_result

    supervisor_class.return_value.stop.side_effect = stop
    return supervisor_class


def _fake_lock_attempts(results):
    """Returns a fake of _hold_lock that yields `results` in order, 1 for each attempt."""
    attempts = iter(results)

    @contextlib.contextmanager
    def hold_lock(ws):
        yield next(attempts)

    return hold_lock


def _response(status):
    response = mock.Mock()
    response.status = status
    return response


class _RunMocks(NamedTuple):
    responds: mock.Mock
    supervisor: mock.Mock
    launcher: mock.Mock
    run: mock.Mock


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "ws"
        (self.root / ".normalbox").mkdir(parents=True)
        (self.root / ".normalbox" / "config.yaml").write_text("")
        env = {
            "XDG_STATE_HOME": str(self.base / "state"),
            "XDG_RUNTIME_DIR": str(self.base / "run"),
        }
        self.enterContext(mock.patch.dict(os.environ, env))
        self.ws = Workspace(WorkspaceGrant(name="my-ws", path=self.root))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        # A run would change the handlers of this process.
        self.enterContext(mock.patch.object(cli.signal, "signal"))

    def hold_lock(self):
        self.ws.runtime_dir.mkdir(parents=True, exist_ok=True)
        lock_file = self.enterContext(open(self.ws.runtime_dir / "lock", "w"))
        # Another open file description is used in place of another process.
        fcntl.fcntl(lock_file, fcntl.F_OFD_SETLK, cli._pack_whole_file_lock(fcntl.F_WRLCK))

    def write_run_files(self):
        self.ws.issue_token()
        browser.launch_page_path(self.ws).write_text("page")
        compose_file_path(self.ws).write_text("{}")
        (self.ws.runtime_dir / ".context-old").mkdir()

    def make_trust_with_dind_socket(self):
        dind_dir = self.base / "dind" / "my-ws"
        dind_dir.mkdir(parents=True)
        server = self.enterContext(socket.socket(socket.AF_UNIX))
        server.bind(str(dind_dir / "docker.sock"))
        return Trust(dind_root=self.base / "dind")

    def test_stop_asks_the_supervisor_and_waits_for_the_lock(self):
        self.hold_lock()
        with (
            mock.patch.object(
                cli, "send_request", return_value={"all_steps_succeeded": True}
            ) as send,
            mock.patch.object(cli, "_wait_for_lock_release") as wait,
            mock.patch.object(cli, "_cleanup") as cleanup,
        ):
            self.assertEqual(cli._stop(self.ws, Trust()), 0)
        send.assert_called_once_with(self.ws, {"command": "stop"}, timeout_in_seconds=1200)
        wait.assert_called_once_with(self.ws)
        cleanup.assert_not_called()

    def test_stop_reports_a_supervisor_that_does_not_reply_in_time(self):
        self.hold_lock()
        timeout = cli.SupervisorTimeout("the supervisor of my-ws did not reply in time")
        with (
            mock.patch.object(cli, "send_request", side_effect=timeout),
            self.assertRaisesRegex(
                CommandError,
                "did not reply in time. The cleanup can still run. Run `normalbox status`",
            ),
        ):
            cli._stop(self.ws, Trust())

    def test_stop_reports_a_supervisor_that_stopped_with_problems(self):
        self.hold_lock()
        with (
            mock.patch.object(cli, "send_request", return_value={"all_steps_succeeded": False}),
            mock.patch.object(cli, "_wait_for_lock_release"),
            self.assertRaisesRegex(
                CommandError, "my-ws stopped with problems. See .*supervisor.log"
            ),
        ):
            cli._stop(self.ws, Trust())

    def test_stop_does_nothing_for_a_stopped_workspace(self):
        with (
            mock.patch("subprocess.run", return_value=_completed(stdout="\n")) as run,
            mock.patch.object(cli, "_cleanup") as cleanup,
        ):
            self.assertEqual(cli._stop(self.ws, Trust()), 0)
        self.assertEqual(run.call_args.args[0][4:], ["ps", "-a", "-q"])
        cleanup.assert_not_called()

    def assert_stop_cleans_up(self, *, containers):
        with (
            mock.patch("subprocess.run", return_value=_completed(stdout=containers)),
            mock.patch.object(cli, "_cleanup", return_value=True) as cleanup,
        ):
            self.assertEqual(cli._stop(self.ws, Trust()), 0)
        cleanup.assert_called_once_with(self.ws, Config(), Trust())

    def test_stop_cleans_up_the_containers_that_a_run_left(self):
        self.assert_stop_cleans_up(containers="box-id\n")

    def test_stop_cleans_up_the_token_that_a_run_left(self):
        self.ws.issue_token()
        self.assert_stop_cleans_up(containers="")

    def test_stop_cleans_up_without_dind_and_fails_when_the_config_is_invalid(self):
        (self.root / ".normalbox" / "config.yaml").write_text("unknown: 1\n")
        with (
            mock.patch.object(cli, "_find_leftover", return_value="a run left containers"),
            mock.patch.object(cli, "_cleanup", return_value=True) as cleanup,
        ):
            self.assertEqual(cli._stop(self.ws, Trust()), 1)
        cleanup.assert_called_once_with(self.ws, Config(), Trust())
        self.assertIn("Cleaning up without dind", self.stderr.getvalue())

    def test_wait_for_lock_release_fails_at_the_deadline(self):
        self.hold_lock()
        with (
            mock.patch.object(cli.time, "monotonic", side_effect=[0, 0, 31]),
            mock.patch.object(cli.time, "sleep"),
            self.assertRaisesRegex(CommandError, "the supervisor of my-ws did not exit in time"),
        ):
            cli._wait_for_lock_release(self.ws)

    def test_a_request_to_a_stopped_workspace_reports_that_it_does_not_run(self):
        with self.assertRaisesRegex(CommandError, "^my-ws is not running$"):
            cli._open(self.ws)

    def test_a_request_to_a_silent_supervisor_reports_it(self):
        self.hold_lock()
        with self.assertRaisesRegex(CommandError, "my-ws is starting or stopping, and its"):
            cli._open(self.ws)

    def test_status_of_a_supervisor_that_does_not_answer_yet_is_0(self):
        self.hold_lock()
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(cli._status(self.ws), 0)
        self.assertEqual(stdout.getvalue(), "my-ws: starting or stopping\n")

    def test_start_takes_the_lock_again_after_a_probe_held_it(self):
        with (
            mock.patch.object(cli, "_hold_lock", _fake_lock_attempts([False, True])),
            mock.patch.object(cli, "send_request", side_effect=cli.SupervisorUnreachable),
            mock.patch.object(cli, "_lock_is_free", return_value=True),
            mock.patch.object(cli, "start_daemon", return_value=None) as start_daemon,
        ):
            self.assertEqual(cli._start(self.ws, Trust(), rebuild=False), 0)
        start_daemon.assert_called_once()

    def test_stop_takes_the_lock_again_after_a_probe_held_it(self):
        with (
            mock.patch.object(cli, "_hold_lock", _fake_lock_attempts([False, True])),
            mock.patch.object(cli, "send_request", side_effect=cli.SupervisorUnreachable),
            mock.patch.object(cli, "_lock_is_free", return_value=True),
            mock.patch.object(cli, "_find_leftover", return_value=None),
        ):
            self.assertEqual(cli._stop(self.ws, Trust()), 0)
        self.assertIn("my-ws is not running", self.stdout.getvalue())

    def test_status_of_a_stopped_workspace_does_not_take_the_lock(self):
        stdout = io.StringIO()
        with (
            mock.patch.object(cli, "_hold_lock") as hold_lock,
            mock.patch.object(cli, "_find_leftover", return_value=None),
            redirect_stdout(stdout),
        ):
            self.assertEqual(cli._status(self.ws), 3)
        hold_lock.assert_not_called()
        self.assertEqual(stdout.getvalue(), "my-ws: stopped\n")

    def test_the_lock_check_does_not_take_the_lock(self):
        with cli._hold_lock(self.ws):
            with mock.patch.object(cli.fcntl, "fcntl", wraps=fcntl.fcntl) as fcntl_call:
                self.assertFalse(cli._lock_is_free(self.ws))
            self.assertEqual(
                [call.args[1] for call in fcntl_call.call_args_list], [fcntl.F_OFD_GETLK]
            )
        self.assertTrue(cli._lock_is_free(self.ws))

    def test_start_fails_when_the_lock_stays_taken(self):
        with (
            mock.patch.object(
                cli, "_hold_lock", side_effect=lambda ws: contextlib.nullcontext(False)
            ),
            mock.patch.object(cli, "send_request", side_effect=cli.SupervisorUnreachable),
            mock.patch.object(cli, "_lock_is_free", return_value=True),
            self.assertRaisesRegex(CommandError, "cannot take the lock of my-ws"),
        ):
            cli._start(self.ws, Trust(), rebuild=False)

    def test_open_asks_the_supervisor(self):
        reply = {"warnings": {"count": 0, "last": None}}
        with mock.patch.object(cli, "send_request", return_value=reply) as send:
            self.assertEqual(cli._open(self.ws), 0)
        send.assert_called_once_with(self.ws, {"command": "open"}, timeout_in_seconds=60)
        self.assertEqual(self.stderr.getvalue(), "")

    def test_open_tells_the_warnings_since_the_start(self):
        reply = {"warnings": {"count": 2, "last": "the link hook ended"}}
        with mock.patch.object(cli, "send_request", return_value=reply):
            self.assertEqual(cli._open(self.ws), 0)
        self.assertIn(
            "normalbox: the supervisor of my-ws has given warnings since the start. The count"
            " is 2, and the last one is 'the link hook ended'. See ",
            self.stderr.getvalue(),
        )
        self.assertIn("supervisor.log for each one.", self.stderr.getvalue())

    def test_start_tells_the_warnings_of_a_running_workspace(self):
        reply = _status_message("running", warnings={"count": 1, "last": "the relay failed"})
        with (
            mock.patch.object(
                cli, "_hold_lock", side_effect=lambda ws: contextlib.nullcontext(False)
            ),
            mock.patch.object(cli, "send_request", return_value=reply),
        ):
            self.assertEqual(cli._start(self.ws, Trust(), rebuild=False), 0)
        self.assertIn("my-ws is already running", self.stdout.getvalue())
        self.assertIn(
            "The count is 1, and the last one is 'the relay failed'", self.stderr.getvalue()
        )

    def test_open_reports_the_error_of_the_supervisor(self):
        with (
            mock.patch.object(cli, "send_request", return_value={"error": "my-ws is stopping"}),
            self.assertRaisesRegex(CommandError, "^my-ws is stopping$"),
        ):
            cli._open(self.ws)

    def test_status_of_a_running_workspace(self):
        self.hold_lock()
        reply = _status_message(
            "running",
            started_at="2026-12-01T00:00:00+00:00",
            chrome_running=True,
            warnings={"count": 2, "last": "the relay cannot start"},
        )
        stdout = io.StringIO()
        self.ws.issue_token()
        with (
            mock.patch.object(cli, "send_request", return_value=reply),
            mock.patch.object(cli, "_editor_responds", return_value=False) as responds,
            redirect_stdout(stdout),
        ):
            self.assertEqual(cli._status(self.ws), 0)
        responds.assert_called_once_with(47100, self.ws.token_path.read_text())
        self.assertEqual(
            stdout.getvalue().splitlines()[:5],
            [
                "my-ws: running",
                "  editor: 127.0.0.1:47100 (does not respond)",
                "  running since: 2026-12-01T00:00:00+00:00",
                "  Chrome: running",
                "  warnings: 2. The last one: the relay cannot start",
            ],
        )

    def test_status_checks_the_editor_only_while_running(self):
        self.ws.issue_token()
        cases = {
            "responds": ("running", True, "responds"),
            "starting": ("starting", True, "not checked"),
        }
        for label, (state, responds, shown) in cases.items():
            with (
                self.subTest(label),
                mock.patch.object(cli, "_editor_responds", return_value=responds),
            ):
                self.assertEqual(
                    cli._describe_editor(self.ws, StatusReply.from_message(_status_message(state))),
                    shown,
                )

    def test_status_reports_a_running_workspace_without_a_token(self):
        status = StatusReply.from_message(_status_message("running"))
        with mock.patch.object(cli, "_editor_responds") as responds:
            self.assertEqual(cli._describe_editor(self.ws, status), "no token")
        responds.assert_not_called()

    def test_status_of_a_stopped_workspace_is_3(self):
        cases = {
            "clean": (_completed(stdout="\n"), "my-ws: stopped\n"),
            "leftover": (
                _completed(stdout="box-id\n"),
                "my-ws: stopped, but a run left containers. Run `normalbox stop`. Close any"
                " window of the editor of my-ws that remains, because no link hook handles its"
                " links.\n",
            ),
            "Docker down": (
                _completed(returncode=1, stderr="daemon is down"),
                "my-ws: stopped, but the containers cannot be listed: ",
            ),
        }
        for label, (listing, output) in cases.items():
            stdout = io.StringIO()
            with (
                self.subTest(label),
                mock.patch("subprocess.run", return_value=listing),
                redirect_stdout(stdout),
            ):
                self.assertEqual(cli._status(self.ws), 3)
            self.assertTrue(stdout.getvalue().startswith(output), stdout.getvalue())

    def test_stop_cleans_up_the_files_when_docker_is_down(self):
        self.ws.issue_token()
        with mock.patch("subprocess.run", return_value=_completed(returncode=1, stderr="down")):
            self.assertEqual(cli._stop(self.ws, Trust()), 1)
        self.assertFalse(self.ws.token_path.exists())
        self.assertIn("but the containers cannot be listed", self.stdout.getvalue())
        self.assertIn("Close any window of the editor of my-ws", self.stderr.getvalue())

    def test_start_of_a_running_workspace_succeeds(self):
        self.hold_lock()
        with (
            mock.patch.object(
                cli,
                "send_request",
                return_value=_status_message("running"),
            ),
            mock.patch.object(cli, "start_daemon") as start_daemon,
        ):
            self.assertEqual(cli._start(self.ws, Trust(), rebuild=False), 0)
        start_daemon.assert_not_called()

    def test_start_of_a_stopping_workspace_fails(self):
        self.hold_lock()
        with (
            mock.patch.object(
                cli,
                "send_request",
                return_value=_status_message("stopping"),
            ),
            self.assertRaisesRegex(CommandError, "my-ws is stopping. Try again later."),
        ):
            cli._start(self.ws, Trust(), rebuild=False)

    def test_start_runs_the_supervisor_in_a_daemon(self):
        completion = mock.Mock()

        def start_daemon(serve, *, log_path, failure_status):
            self.assertEqual(log_path, cli._supervisor_log_path(self.ws))
            self.assertEqual(serve(completion), 0)
            return None

        with (
            mock.patch.object(cli, "start_daemon", side_effect=start_daemon),
            mock.patch.object(cli, "_supervise", return_value=0) as supervise,
        ):
            self.assertEqual(cli._start(self.ws, Trust(), rebuild=True), 0)
        self.assertEqual(supervise.call_args.kwargs["completion"], completion)
        spec = supervise.call_args.args[0]
        self.assertEqual((spec.ws, spec.rebuild), (self.ws, True))
        self.assertIn("my-ws is ready. Open a window", self.stdout.getvalue())

    def test_start_returns_the_status_of_a_failed_daemon(self):
        with mock.patch.object(cli, "start_daemon", return_value=130):
            self.assertEqual(cli._start(self.ws, Trust(), rebuild=False), 130)

    def test_the_supervisor_reports_a_failed_start_with_status_1(self):
        def start_daemon(serve, *, log_path, failure_status):
            return serve(mock.Mock())

        with (
            mock.patch.object(cli, "start_daemon", side_effect=start_daemon),
            mock.patch.object(cli, "_supervise", side_effect=CommandError("bad plan")),
        ):
            self.assertEqual(cli._start(self.ws, Trust(), rebuild=False), 1)
        self.assertIn("normalbox: bad plan", self.stderr.getvalue())

    def test_the_supervisor_keeps_the_lock_after_the_start_returns(self):
        released = self.base / "released"

        def supervise(spec, *, completion):
            completion.move_output_and_report_ready()
            deadline = time.monotonic() + _TIMEOUT_IN_SEC
            while not released.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            return 0

        # The fork is real, so that the child really shares the descriptor
        # of the lock.
        with mock.patch.object(cli, "_supervise", side_effect=supervise):
            self.assertEqual(cli._start(self.ws, Trust(), rebuild=False), 0)
        self.assertFalse(cli._lock_is_free(self.ws))
        released.write_text("")
        # The wait fails when the supervisor keeps the lock after its exit.
        cli._wait_for_lock_release(self.ws)

    def test_restart_stops_and_starts(self):
        events = []
        with (
            mock.patch.object(cli, "_stop", side_effect=lambda *args: events.append("stop") or 0),
            mock.patch.object(
                cli,
                "_start",
                side_effect=lambda *args, **kwargs: events.append(("start", kwargs)) or 0,
            ),
        ):
            self.assertEqual(cli._restart(self.ws, Trust(), rebuild=True), 0)
        self.assertEqual(events, ["stop", ("start", {"rebuild": True})])

    def test_restart_does_not_start_after_a_failed_stop(self):
        with (
            mock.patch.object(cli, "_stop", return_value=1),
            mock.patch.object(cli, "_start") as start,
        ):
            self.assertEqual(cli._restart(self.ws, Trust(), rebuild=False), 1)
        start.assert_not_called()

    def test_cleanup_removes_the_files_when_docker_fails(self):
        self.write_run_files()
        with mock.patch("subprocess.run", return_value=_completed(returncode=1)):
            cli._cleanup(self.ws, Config(), Trust())
        self.assertFalse(self.ws.token_path.exists())
        self.assertFalse(browser.launch_page_path(self.ws).exists())
        self.assertFalse(compose_file_path(self.ws).exists())
        self.assertFalse((self.ws.runtime_dir / ".context-old").exists())
        self.assertIn("cannot remove the containers", self.stderr.getvalue())

    def test_cleanup_continues_when_a_removal_fails(self):
        self.write_run_files()
        with (
            mock.patch.object(cli, "remove_plan_files", side_effect=PermissionError("denied")),
            mock.patch("subprocess.run", return_value=_completed()) as run,
        ):
            cli._cleanup(self.ws, Config(), Trust())
        self.assertFalse(self.ws.token_path.exists())
        self.assertIn("cannot remove the files of the run: denied", self.stderr.getvalue())
        self.assertEqual(run.call_args.args[0][-2:], ["down", "--remove-orphans"])

    def test_cleanup_continues_when_docker_cannot_start(self):
        self.write_run_files()
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("docker")):
            cli._cleanup(self.ws, Config(), Trust())
        self.assertFalse(self.ws.token_path.exists())
        self.assertIn("cannot run docker", self.stderr.getvalue())

    def ignored_signals(self):
        return {
            call.args[0]
            for call in cli.signal.signal.call_args_list
            if call.args[1] is cli.signal.SIG_IGN
        }

    def test_stop_ignores_the_stop_signals_during_the_cleanup(self):
        with mock.patch("subprocess.run", return_value=_completed(stdout="box-id\n")):
            self.assertEqual(cli._stop(self.ws, Trust()), 0)
        self.assertEqual(
            self.ignored_signals(), {cli.signal.SIGINT, cli.signal.SIGHUP, cli.signal.SIGTERM}
        )

    def test_the_stop_signals_raise_a_stop_request(self):
        cli._install_signal_handlers()
        handlers = {call.args[0]: call.args[1] for call in cli.signal.signal.call_args_list}
        self.assertEqual(set(handlers), {cli.signal.SIGHUP, cli.signal.SIGTERM})
        for signum, handler in handlers.items():
            cli.signal.signal.reset_mock()
            with self.subTest(signum.name), self.assertRaises(cli._StopRequested):
                handler(signum, None)
            self.assertEqual(
                self.ignored_signals(), {cli.signal.SIGINT, cli.signal.SIGHUP, cli.signal.SIGTERM}
            )

    def start_spec(self, *, port=47100):
        return cli._StartSpec(ws=self.ws, trust=Trust(), config=Config(), port=port, rebuild=False)

    def supervise(self):
        return cli._supervise(self.start_spec(), completion=mock.Mock())

    def test_a_stop_request_of_the_supervisor_signals_the_main_thread(self):
        supervisor_class = _supervisor_class()
        with (
            mock.patch.object(cli, "Supervisor", supervisor_class),
            mock.patch.object(cli, "build_plan_draft", side_effect=cli._StopRequested),
            mock.patch.object(cli, "_cleanup", return_value=True),
        ):
            self.supervise()
        request_stop = supervisor_class.call_args.kwargs["request_stop"]
        with mock.patch.object(cli.os, "kill") as kill:
            request_stop()
        kill.assert_called_once_with(os.getpid(), cli.signal.SIGTERM)

    def test_a_stop_request_during_the_start_cleans_up(self):
        with (
            mock.patch.object(cli, "Supervisor", _supervisor_class()),
            mock.patch.object(cli, "build_plan_draft", side_effect=cli._StopRequested),
            mock.patch.object(cli, "_cleanup", return_value=True) as cleanup,
        ):
            self.assertEqual(self.supervise(), 130)
        cleanup.assert_called_once()
        self.assertIn("normalbox: stopping", self.stderr.getvalue())
        self.assertEqual(
            self.ignored_signals(), {cli.signal.SIGINT, cli.signal.SIGHUP, cli.signal.SIGTERM}
        )

    def test_a_start_reports_a_stop_with_problems(self):
        with (
            mock.patch.object(cli, "Supervisor", _supervisor_class(stop_result=False)),
            mock.patch.object(cli, "build_plan_draft", side_effect=cli._StopRequested),
            mock.patch.object(cli, "_cleanup", return_value=True) as cleanup,
        ):
            self.assertEqual(self.supervise(), 1)
        cleanup.assert_called_once()

    def watch_box(self, check_results):
        """Runs _watch_box with `check_results` for the checks, and returns the warnings.

        A result that is an exception is raised. After the results, the
        watch ends as a stop request ends it.
        """
        warnings = []
        with (
            mock.patch.object(
                cli, "_box_running", side_effect=[*check_results, cli._StopRequested()]
            ),
            mock.patch.object(cli.time, "sleep"),
            self.assertRaises(cli._StopRequested),
        ):
            cli._watch_box(self.ws, warn=warnings.append)
        return warnings

    def test_watch_box_warns_1_time_when_the_box_stops(self):
        self.assertEqual(
            self.watch_box([True, False, False, True, False]), ["the box of my-ws has stopped"]
        )

    def test_watch_box_warns_1_time_for_each_kind_of_failed_check(self):
        failure = CommandError("daemon is down")
        self.assertEqual(
            self.watch_box([failure, failure, False]),
            ["cannot check the box of my-ws: daemon is down", "the box of my-ws has stopped"],
        )

    def test_status_reports_a_token_that_cannot_be_read(self):
        self.ws.token_path.mkdir(parents=True)
        status = StatusReply.from_message(_status_message("running"))
        self.assertRegex(cli._describe_editor(self.ws, status), "^cannot read the token: ")

    def test_a_start_reports_a_failed_cleanup(self):
        with (
            mock.patch.object(cli, "Supervisor", _supervisor_class()),
            mock.patch.object(cli, "build_plan_draft", side_effect=cli._StopRequested),
            mock.patch.object(cli, "_cleanup", return_value=False),
        ):
            self.assertEqual(self.supervise(), 1)

    def test_cleanup_reports_a_missing_dind_socket(self):
        (self.base / "dind" / "my-ws").mkdir(parents=True)
        config = Config(features=frozenset({Feature.DIND}))
        with mock.patch("subprocess.run", return_value=_completed()):
            self.assertFalse(cli._cleanup(self.ws, config, Trust(dind_root=self.base / "dind")))
        self.assertIn("cannot open", self.stderr.getvalue())
        self.assertIn("Check that dind@my-ws has stopped its containers", self.stderr.getvalue())

    def test_cleanup_refuses_a_linked_dind_socket(self):
        dind_dir = self.base / "dind" / "my-ws"
        dind_dir.mkdir(parents=True)
        other = self.base / "other.sock"
        server = self.enterContext(socket.socket(socket.AF_UNIX))
        server.bind(str(other))
        (dind_dir / "docker.sock").symlink_to(other)
        config = Config(features=frozenset({Feature.DIND}))
        with mock.patch("subprocess.run", return_value=_completed()) as run:
            self.assertFalse(cli._cleanup(self.ws, config, Trust(dind_root=self.base / "dind")))
        self.assertIn("docker.sock is not a socket", self.stderr.getvalue())
        self.assertFalse(any(call.args[0][1] == "-H" for call in run.call_args_list))

    def test_cleanup_reports_a_missing_dind_root(self):
        config = Config(features=frozenset({Feature.DIND}))
        with mock.patch("subprocess.run", return_value=_completed()):
            self.assertFalse(cli._cleanup(self.ws, config, Trust()))
        self.assertIn("trust.yaml has no dind_root", self.stderr.getvalue())

    def test_cleanup_continues_when_the_terminal_is_gone(self):
        self.write_run_files()
        broken = mock.Mock()
        broken.write.side_effect = OSError(5, "Input/output error")
        with (
            redirect_stdout(broken),
            redirect_stderr(broken),
            mock.patch("subprocess.run", return_value=_completed(returncode=1)) as run,
        ):
            self.assertFalse(cli._cleanup(self.ws, Config(), Trust()))
        self.assertFalse(self.ws.token_path.exists())
        self.assertEqual(run.call_args.args[0][-2:], ["down", "--remove-orphans"])

    def test_cleanup_ends_a_command_that_hangs(self):
        hung = subprocess.TimeoutExpired(cmd="docker", timeout=300)
        with mock.patch("subprocess.run", side_effect=hung) as run:
            self.assertFalse(cli._cleanup(self.ws, Config(), Trust()))
        self.assertEqual(run.call_args.kwargs["timeout"], 300)
        self.assertIn("did not finish in 300 seconds", self.stderr.getvalue())

    def test_cleanup_removes_a_copy_with_a_read_only_directory(self):
        copy_dir = self.ws.runtime_dir / ".context-old"
        (copy_dir / "sub").mkdir(parents=True)
        (copy_dir / "sub" / "file").write_text("x")
        os.chmod(copy_dir / "sub", 0o555)
        with mock.patch("subprocess.run", return_value=_completed()):
            self.assertTrue(cli._cleanup(self.ws, Config(), Trust()))
        self.assertFalse(copy_dir.exists())

    def test_stop_reports_a_failed_cleanup(self):
        with (
            mock.patch.object(cli, "_find_leftover", return_value="a run left containers"),
            mock.patch("subprocess.run", return_value=_completed(returncode=1)),
        ):
            self.assertEqual(cli._stop(self.ws, Trust()), 1)

    def run_with_plan(
        self, *, relay_image=None, registry_class=None, status=0, events=None
    ) -> _RunMocks:
        """Runs the supervisor with mocks in place of the commands, the plan and the browser.

        A stop request arrives when the workspace is ready. `registry_class`
        replaces CallbackRelayRegistry when it is given. `events` receives
        the steps of the supervisor in order. Asserts that the run returns
        `status`.
        """
        events = [] if events is None else events
        supervisor_class = _supervisor_class(events)
        supervisor = supervisor_class.return_value
        supervisor.set_up_profile_and_accept_windows.side_effect = lambda **kwargs: events.append(
            "running"
        )
        completion = mock.Mock()
        completion.move_output_and_report_ready.side_effect = lambda: events.append("ready")

        def watch_box_until_stop(ws, *, warn):
            self.assertEqual(warn, supervisor.warn)
            events.append("wait")
            raise cli._StopRequested()

        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        draft = mock.Mock()
        draft.finish.return_value.warnings = ()
        draft.finish.return_value.relay_image = relay_image
        layer = _layer_build_command(["docker", "build", "layer"])
        with (
            mock.patch.object(cli, "build_plan_draft", return_value=draft),
            mock.patch.object(cli, "EditorReleaseSource"),
            mock.patch.object(cli, "layer_build_command", layer),
            mock.patch.object(cli, "write_plan", return_value=Path("/run/compose.json")),
            mock.patch.object(cli, "_editor_responds", return_value=True) as responds,
            mock.patch.object(cli.browser, "prepare_launcher") as prepare_launcher,
            mock.patch.object(cli, "Supervisor", supervisor_class),
            mock.patch.object(cli, "_watch_box", side_effect=watch_box_until_stop),
            mock.patch.object(cli, "CallbackRelayRegistry", registry_class or mock.Mock()),
            mock.patch("subprocess.run", return_value=_completed()) as run,
        ):
            self.assertEqual(
                cli._supervise(self.start_spec(port=self.ws.reserve_port()), completion=completion),
                status,
            )
        return _RunMocks(
            responds=responds,
            supervisor=supervisor,
            launcher=prepare_launcher.return_value,
            run=run,
        )

    def test_a_start_serves_the_editor_and_cleans_up_after_a_stop_request(self):
        events = []
        mocks = self.run_with_plan(events=events)
        run = mocks.run
        # The cleanup removes the token file, so the token comes from the
        # check that the editor responds.
        token = mocks.responds.call_args.args[1]
        mocks.supervisor.set_up_profile_and_accept_windows.assert_called_once_with(
            launcher=mocks.launcher, token=token, before_open=cli._ignore_link
        )
        self.assertEqual(
            events,
            [
                "running",
                "ready",
                "wait",
                "stop",
                ("cleanup returns", True),
            ],
        )
        compose_calls = [call for call in run.call_args_list if call.args[0][1] == "compose"]
        self.assertEqual(
            [call.args[0][4:] for call in compose_calls],
            [
                ["-f", "/run/compose.json", "up", "-d", "--remove-orphans"],
                ["down", "--remove-orphans"],
            ],
        )
        for call in compose_calls:
            self.assertEqual(call.kwargs["cwd"], "/")
        self.assertFalse(self.ws.token_path.exists())
        self.assertNotIn("pull", [call.args[0][1] for call in run.call_args_list])

    def test_a_run_pulls_the_relay_image_before_the_box_starts(self):
        image = "nginx:alpine@sha256:" + "d" * 64
        commands = [
            call.args[0] for call in self.run_with_plan(relay_image=image).run.call_args_list
        ]
        pull_position = commands.index(["docker", "pull", "--quiet", image])
        up_position = commands.index(next(command for command in commands if "up" in command))
        self.assertLess(pull_position, up_position)

    def test_a_run_relays_the_callbacks_of_the_links(self):
        image = "nginx:alpine@sha256:" + "d" * 64
        origins = frozenset({"https://claude.ai"})
        self.ws = Workspace(WorkspaceGrant(name="my-ws", path=self.root, callback_origins=origins))
        registry_class = mock.Mock()
        mocks = self.run_with_plan(relay_image=image, registry_class=registry_class)
        registry = registry_class.return_value
        registry_class.assert_called_once_with(
            origins=origins, image=image, open_box=mock.ANY, warn=mocks.supervisor.warn
        )
        self.assertEqual(
            mocks.supervisor.set_up_profile_and_accept_windows.call_args.kwargs["before_open"],
            registry.start_relay_for,
        )
        registry.close.assert_called_once_with()

    def test_a_start_closes_the_relays_before_the_cleanup(self):
        events = []
        registry_class = mock.Mock()
        registry_class.return_value.close.side_effect = lambda: events.append("close relays")

        def cleanup(*args):
            events.append("cleanup")
            return True

        with mock.patch.object(cli, "_cleanup", side_effect=cleanup):
            self.run_with_plan(relay_image="nginx", registry_class=registry_class, events=events)
        self.assertEqual(
            events[-4:],
            ["stop", "close relays", "cleanup", ("cleanup returns", True)],
        )

    def test_a_run_reports_relays_that_cannot_close(self):
        registry_class = mock.Mock()
        registry_class.return_value.close.side_effect = OSError("a failed close")
        mocks = self.run_with_plan(relay_image="nginx", registry_class=registry_class, status=1)
        self.assertIn(
            "cannot close the relays of the callbacks: a failed close", self.stderr.getvalue()
        )
        self.assertIn(
            ["down", "--remove-orphans"], [call.args[0][4:] for call in mocks.run.call_args_list]
        )

    def test_the_relays_open_the_main_process_of_the_running_box(self):
        registry_class = mock.Mock()
        self.run_with_plan(relay_image="nginx", registry_class=registry_class)
        open_box = registry_class.call_args.kwargs["open_box"]
        with (
            mock.patch("subprocess.run", return_value=_completed(stdout="box-id\n")) as run,
            mock.patch.object(cli.BoxProcess, "open") as open_process,
        ):
            self.assertIs(open_box(), open_process.return_value)
        self.assertEqual(run.call_args.args[0][4:], ["ps", "-q", "--status", "running", "box"])
        open_process.assert_called_once_with("box-id", timeout_in_seconds=mock.ANY)

    def test_the_relays_do_not_open_a_box_that_does_not_run(self):
        with (
            mock.patch("subprocess.run", return_value=_completed(stdout="\n")),
            mock.patch.object(cli.BoxProcess, "open") as open_process,
            self.assertRaisesRegex(CommandError, "the box does not run"),
        ):
            cli._open_box_process(self.ws)
        open_process.assert_not_called()

    def test_cleanup_stops_the_services_on_dind(self):
        trust = self.make_trust_with_dind_socket()
        results = [
            _completed(stdout="box-id\n"),
            _completed(),
            _completed(stdout="a\nb\n"),
            _completed(),
            _completed(),
        ]
        config = Config(features=frozenset({Feature.DIND}))
        with mock.patch("subprocess.run", side_effect=results) as run:
            cli._cleanup(self.ws, config, trust)
        commands = [call.args[0] for call in run.call_args_list]
        compose_cwds = {
            call.kwargs.get("cwd") for call in run.call_args_list if call.args[0][1] == "compose"
        }
        self.assertEqual(compose_cwds, {"/"})
        self.assertEqual(commands[1][4:6], ["exec", "-T"])
        self.assertIn("/workspaces/my-ws/.normalbox/stop.sh", commands[1])
        self.assertEqual(commands[2][-2:], ["ps", "-q"])
        self.assertEqual(commands[2][2], commands[3][2])
        self.assertRegex(commands[3][2], r"^unix:///proc/self/fd/[0-9]+$")
        self.assertEqual(commands[3][-4:], ["stop", "--", "a", "b"])
        self.assertEqual(commands[4][-2:], ["down", "--remove-orphans"])
        self.assertEqual(self.stderr.getvalue(), "")

    def test_cleanup_skips_stop_script_when_the_box_is_not_running(self):
        trust = self.make_trust_with_dind_socket()
        results = [_completed(stdout=""), _completed(stdout=""), _completed()]
        config = Config(features=frozenset({Feature.DIND}))
        with mock.patch("subprocess.run", side_effect=results) as run:
            self.assertTrue(cli._cleanup(self.ws, config, trust))
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[1][-2:], ["ps", "-q"])
        self.assertEqual(commands[2][-2:], ["down", "--remove-orphans"])

    def test_cleanup_warns_when_stop_script_fails(self):
        trust = self.make_trust_with_dind_socket()
        results = [
            _completed(stdout="box-id\n"),
            _completed(returncode=3),
            _completed(),
            _completed(),
        ]
        config = Config(features=frozenset({Feature.DIND}))
        with mock.patch("subprocess.run", side_effect=results):
            cli._cleanup(self.ws, config, trust)
        self.assertRegex(
            self.stderr.getvalue(), r"cannot run stop\.sh: .*stop\.sh .* failed with status 3"
        )

    def test_cleanup_warns_when_stop_script_does_not_finish(self):
        trust = self.make_trust_with_dind_socket()
        results = [
            _completed(stdout="box-id\n"),
            subprocess.TimeoutExpired(cmd="docker", timeout=120),
            _completed(),
            _completed(),
        ]
        config = Config(features=frozenset({Feature.DIND}))
        with mock.patch("subprocess.run", side_effect=results):
            cli._cleanup(self.ws, config, trust)
        self.assertRegex(self.stderr.getvalue(), r"stop\.sh .* did not finish in 120 seconds")

    def test_cleanup_warns_when_dind_cannot_list_its_containers(self):
        trust = self.make_trust_with_dind_socket()
        results = [
            _completed(),
            _completed(returncode=1, stderr="cannot connect"),
            _completed(),
        ]
        config = Config(features=frozenset({Feature.DIND}))
        with mock.patch("subprocess.run", side_effect=results):
            cli._cleanup(self.ws, config, trust)
        self.assertIn("cannot stop the containers on dind: docker -H", self.stderr.getvalue())
        self.assertIn("cannot connect", self.stderr.getvalue())

    def test_a_failed_start_cleans_up_through_the_supervisor(self):
        events = []
        with (
            mock.patch.object(cli, "Supervisor", _supervisor_class(events)),
            mock.patch.object(cli, "build_plan_draft", side_effect=CommandError("bad plan")),
            mock.patch.object(cli, "_cleanup", return_value=True) as cleanup,
            self.assertRaisesRegex(CommandError, "bad plan"),
        ):
            self.supervise()
        cleanup.assert_called_once()
        self.assertEqual(events[-1], ("cleanup returns", True))

    def test_a_start_without_a_socket_cleans_up(self):
        with (
            mock.patch.object(cli, "Supervisor", side_effect=CommandError("cannot listen")),
            mock.patch.object(cli, "_cleanup", return_value=True) as cleanup,
            self.assertRaisesRegex(CommandError, "cannot listen"),
        ):
            self.supervise()
        cleanup.assert_called_once()

    def test_an_interrupted_start_cleans_up(self):
        with (
            mock.patch.object(cli, "Supervisor", _supervisor_class()),
            mock.patch.object(cli, "build_plan_draft", side_effect=KeyboardInterrupt),
            mock.patch.object(cli, "_cleanup", return_value=True) as cleanup,
        ):
            self.assertEqual(self.supervise(), 130)
        cleanup.assert_called_once()
        self.assertIn("normalbox: stopping", self.stderr.getvalue())

    def test_the_base_image_is_built_from_a_copy(self):
        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        builds = []

        def build(command, **kwargs):
            context_dir = Path(command[-1])
            dockerfile = Path(command[command.index("-f") + 1])
            builds.append((context_dir, dockerfile, dockerfile.read_text()))
            return _completed()

        layer = _layer_build_command(["docker", "build", "-f", "/dev/null", "/"])
        with (
            mock.patch("subprocess.run", side_effect=build),
            mock.patch.object(cli, "layer_build_command", layer),
        ):
            cli._build_images(self.ws, Config(), mock.Mock(), rebuild=False)
        context_dir, dockerfile, text = builds[0]
        self.assertEqual(context_dir.parent, self.ws.runtime_dir)
        self.assertEqual(dockerfile, context_dir / "Dockerfile")
        self.assertEqual(text, "FROM scratch\n")
        self.assertFalse(context_dir.exists())
        self.assertEqual(len(builds), 2)

    def test_build_requires_a_dockerfile(self):
        with (
            mock.patch("subprocess.run") as run,
            self.assertRaisesRegex(CommandError, r"\.normalbox/Dockerfile does not exist"),
        ):
            cli._build_images(self.ws, Config(), mock.Mock(), rebuild=False)
        run.assert_not_called()

    def test_build_refuses_a_linked_normalbox_dir(self):
        (self.root / ".normalbox" / "config.yaml").unlink()
        (self.root / ".normalbox").rmdir()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "Dockerfile").write_text("FROM scratch\n")
        (self.root / ".normalbox").symlink_to(outside)
        with (
            mock.patch("subprocess.run") as run,
            self.assertRaisesRegex(CommandError, "must be a directory and not a symbolic link"),
        ):
            cli._build_images(self.ws, Config(), mock.Mock(), rebuild=False)
        run.assert_not_called()

    def test_rebuild_builds_both_images_without_the_cache(self):
        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        layer = _layer_build_command(["docker", "build", "layer"])
        with (
            mock.patch("subprocess.run", return_value=_completed()) as run,
            mock.patch.object(cli, "layer_build_command", layer),
        ):
            cli._build_images(self.ws, Config(), mock.Mock(), rebuild=True)
        self.assertEqual(run.call_args_list[0].args[0][:3], ["docker", "build", "--no-cache"])
        self.assertTrue(layer.call_args.kwargs["no_cache"])

    def test_editor_responds_only_when_the_server_is_ready(self):
        cases = {
            "workbench": (_response(200), True),
            "redirect to the workbench": (urllib.error.HTTPError("", 302, "", {}, None), True),
            "server download": (_response(202), False),
            "wrong token": (urllib.error.HTTPError("", 403, "", {}, None), False),
            "no listener": (ConnectionRefusedError(), False),
        }
        for label, (result, expected) in cases.items():
            opener = mock.Mock()
            opener.open.side_effect = [result]
            with (
                self.subTest(label),
                mock.patch.object(cli.urllib.request, "build_opener", return_value=opener),
            ):
                self.assertEqual(cli._editor_responds(47100, "t"), expected)

    def test_editor_responds_to_a_redirect_without_following_it(self):
        requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/workbench")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.assertTrue(cli._editor_responds(server.server_address[1], "t"))
        self.assertEqual(requests, ["/?tkn=t"])

    def test_wait_ready_saves_the_log_of_a_stopped_box(self):
        results = [_completed(stdout=""), _completed(stdout="box failed\n")]
        log = self.ws.state_dir / "box.log"
        with (
            mock.patch.object(cli, "_editor_responds", return_value=False),
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaisesRegex(CommandError, f"the container stopped. See its log in {log}"),
        ):
            cli._wait_ready(self.ws, 47100, "t")
        self.assertEqual(run.call_args.args[0][4:], ["logs", "--no-color", "box"])
        self.assertEqual(run.call_args.kwargs["errors"], "replace")
        self.assertTrue(run.call_args.kwargs["start_new_session"])
        self.assertEqual(log.read_text(), "box failed\n")
        self.assertEqual(os.stat(log).st_mode & 0o777, 0o600)

    def test_wait_ready_reports_a_log_that_cannot_be_written(self):
        results = [_completed(stdout=""), _completed(stdout="box failed\n")]
        self.ws.state_dir.parent.mkdir(parents=True)
        self.ws.state_dir.write_text("not a directory")
        with (
            mock.patch.object(cli, "_editor_responds", return_value=False),
            mock.patch("subprocess.run", side_effect=results),
            self.assertRaisesRegex(CommandError, "Its log cannot be saved: cannot write"),
        ):
            cli._wait_ready(self.ws, 47100, "t")

    def test_wait_ready_reports_a_log_that_cannot_be_saved(self):
        results = [_completed(stdout=""), _completed(returncode=1, stderr="no such service")]
        with (
            mock.patch.object(cli, "_editor_responds", return_value=False),
            mock.patch("subprocess.run", side_effect=results),
            self.assertRaisesRegex(CommandError, "Its log cannot be saved: .*no such service"),
        ):
            cli._wait_ready(self.ws, 47100, "t")

    def test_wait_ready_reports_a_failure_of_compose(self):
        failed = _completed(returncode=1, stderr="daemon is down")
        with (
            mock.patch.object(cli, "_editor_responds", return_value=False),
            mock.patch("subprocess.run", return_value=failed),
            self.assertRaisesRegex(CommandError, "daemon is down"),
        ):
            cli._wait_ready(self.ws, 47100, "t")

    def test_wait_ready_gives_up_at_the_deadline(self):
        with (
            mock.patch.object(cli, "_editor_responds", return_value=False),
            mock.patch("subprocess.run", return_value=_completed(stdout="id\n")),
            mock.patch.object(cli.time, "monotonic", side_effect=[0, 0, 601]),
            mock.patch.object(cli.time, "sleep"),
            self.assertRaisesRegex(CommandError, "did not start in time"),
        ):
            cli._wait_ready(self.ws, 47100, "t")

    def test_main_reports_an_error(self):
        with mock.patch.object(cli, "load_trust", side_effect=CommandError("bad trust")):
            self.assertEqual(cli.main(["status", str(self.root)]), 1)
        self.assertIn("normalbox: bad trust", self.stderr.getvalue())

    def test_main_routes_the_subcommands(self):
        trust = Trust(workspaces={"my-ws": self.ws.grant})
        cases = {
            "start": (["start"], "_start", ((self.ws, trust), {"rebuild": False})),
            "start --rebuild": (
                ["start", "--rebuild"],
                "_start",
                ((self.ws, trust), {"rebuild": True}),
            ),
            "restart": (["restart"], "_restart", ((self.ws, trust), {"rebuild": False})),
            "stop": (["stop"], "_stop", ((self.ws, trust), {})),
            "status": (["status"], "_status", ((self.ws,), {})),
            "open": (["open"], "_open", ((self.ws,), {})),
        }
        for label, (arguments, target, (args, kwargs)) in cases.items():
            with (
                self.subTest(label),
                mock.patch.object(cli, "load_trust", return_value=trust),
                mock.patch.object(cli, target, return_value=3) as called,
            ):
                self.assertEqual(cli.main([*arguments, str(self.root)]), 3)
                called.assert_called_once_with(*args, **kwargs)

    def test_main_requires_a_subcommand(self):
        with self.assertRaises(SystemExit):
            cli.main([str(self.root)])

    def test_main_ends_an_early_interrupt_with_status_130(self):
        with mock.patch.object(cli, "load_trust", side_effect=KeyboardInterrupt):
            self.assertEqual(cli.main(["status", str(self.root)]), 130)


if __name__ == "__main__":
    unittest.main()
