import contextlib
import io
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

from normalbox import cli, lifecycle, read_version, workspace_lock
from normalbox.errors import CommandError
from normalbox.feature_record import feature_record_path, write_feature_record
from normalbox.forward import Forward, ForwardChange
from normalbox.supervisor_control import StatusReply
from normalbox.workspace import Workspace
from tests.app_fixtures import ENDPOINT, mock_app, registry_with_app
from tests.docker_client_fixtures import TEST_DOCKER_CLIENT
from tests.flavor_fixtures import make_flavor
from tests.grant_fixtures import make_grant
from tests.process_results import completed
from tests.trust_fixtures import BUILTIN_TRUST, make_trust
from tests.workspace_case import WorkspaceTestCase
from tests.yaml_fixtures import yaml_document

_TIMEOUT_IN_SEC = 5


def _status_message(state, **fields):
    return {
        "state": state,
        "app_name": "fake-app",
        "gateway_port": 47100,
        "started_at": None,
        "chrome_running": False,
        "warnings": {"count": 0, "last": None},
        "forwards": [],
        **fields,
    }


_OPEN_REPLY = {"warnings": {"count": 0, "last": None}}


def _fake_lock_attempts(results):
    attempts = iter(results)

    @contextlib.contextmanager
    def hold_lock(ws):
        yield next(attempts)

    return hold_lock


class CliTest(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        # The real function asks Docker for the daemon of the current context.
        for module in (cli, lifecycle):
            self.enterContext(
                mock.patch.object(module, "prepare_docker_client", return_value=TEST_DOCKER_CLIENT)
            )

    def test_stop_asks_the_supervisor_and_waits_for_the_lock_and_the_scope(self):
        self.hold_lock()
        events = []
        self.wait_until_scope_is_gone.side_effect = lambda name, **kwargs: events.append(name)
        with (
            mock.patch.object(
                cli, "send_request_to_supervisor", return_value={"all_steps_succeeded": True}
            ) as send,
            mock.patch.object(
                cli, "_wait_for_lock_release", side_effect=lambda ws: events.append("lock")
            ),
            mock.patch.object(lifecycle, "_cleanup") as cleanup,
        ):
            self.assertEqual(cli._stop(self.ws, trust=BUILTIN_TRUST), 0)
        send.assert_called_once_with({"command": "stop"}, ws=self.ws, timeout_in_seconds=1200)
        self.assertEqual(events, ["lock", "normalbox-my-ws.scope"])
        cleanup.assert_not_called()

    def test_stop_reports_a_supervisor_that_does_not_reply_in_time(self):
        self.hold_lock()
        timeout = cli.SupervisorTimeout("the supervisor of my-ws did not reply in time")
        with (
            mock.patch.object(cli, "send_request_to_supervisor", side_effect=timeout),
            self.assertRaisesRegex(
                CommandError,
                "did not reply in time. The cleanup can still run. Run `normalbox status`",
            ),
        ):
            cli._stop(self.ws, trust=BUILTIN_TRUST)

    def test_stop_reports_a_supervisor_that_stopped_with_problems(self):
        self.hold_lock()
        with (
            mock.patch.object(
                cli, "send_request_to_supervisor", return_value={"all_steps_succeeded": False}
            ),
            mock.patch.object(cli, "_wait_for_lock_release"),
            self.assertRaisesRegex(
                CommandError, "my-ws stopped with problems. See .*supervisor.log"
            ),
        ):
            cli._stop(self.ws, trust=BUILTIN_TRUST)
        self.wait_until_scope_is_gone.assert_not_called()

    def test_stop_does_nothing_for_a_stopped_workspace(self):
        with (
            mock.patch("subprocess.run", return_value=completed(stdout="\n")) as run,
            mock.patch.object(lifecycle, "_cleanup") as cleanup,
        ):
            self.assertEqual(cli._stop(self.ws, trust=BUILTIN_TRUST), 0)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0][4:], ["ps", "-a", "-q"])
        self.assertEqual(commands[1][:4], ["docker", "ps", "-a", "-q"])
        cleanup.assert_not_called()

    def assert_stop_cleans_up(self, *, containers):
        with (
            mock.patch("subprocess.run", return_value=completed(stdout=containers)),
            mock.patch.object(lifecycle, "_cleanup", return_value=True) as cleanup,
        ):
            self.assertEqual(cli._stop(self.ws, trust=BUILTIN_TRUST), 0)
        cleanup.assert_called_once_with(self.ws, docker_client=TEST_DOCKER_CLIENT)

    def test_stop_cleans_up_the_containers_that_a_run_left(self):
        self.assert_stop_cleans_up(containers="box-id\n")

    def test_stop_cleans_up_the_token_that_a_run_left(self):
        self.ws.issue_token()
        self.assert_stop_cleans_up(containers="")

    def stop_with_leftover(self):
        """Stops the workspace, and returns the status and the mock that ran the cleanup parts."""
        with (
            mock.patch.object(lifecycle, "find_leftover", return_value="a run left containers"),
            mock.patch.object(lifecycle, "_cleanup", return_value=True),
            mock.patch.object(
                lifecycle, "_run_cleanup_parts", return_value=True
            ) as run_cleanup_parts,
        ):
            status = cli._stop(self.ws, trust=BUILTIN_TRUST)
        return status, run_cleanup_parts

    def test_stop_cleans_up_the_recorded_features_and_not_those_of_the_guest_config(self):
        (self.root / ".normalbox" / "config.yaml").write_bytes(
            yaml_document({"features": ["claude"]})
        )
        write_feature_record(ws=self.ws, names=["vscode", "dind"])
        status, run_cleanup_parts = self.stop_with_leftover()
        self.assertEqual(status, 0)
        run_cleanup_parts.assert_called_once_with(
            self.ws,
            features=(
                BUILTIN_TRUST.global_scoped_feature_registry["dind"],
                BUILTIN_TRUST.global_scoped_feature_registry["vscode"],
            ),
            docker_client=TEST_DOCKER_CLIENT,
        )

    def test_stop_with_an_invalid_record_skips_the_features_keeps_the_record_and_fails(self):
        write_feature_record(ws=self.ws, names=[])
        feature_record_path(self.ws).write_text("{")
        with (
            mock.patch.object(lifecycle, "find_leftover", return_value="a run left containers"),
            mock.patch("subprocess.run", return_value=completed()) as run,
        ):
            self.assertEqual(cli._stop(self.ws, trust=BUILTIN_TRUST), 1)
        self.assertNotIn("exec", [arg for call in run.call_args_list for arg in call.args[0]])
        self.assertEqual(feature_record_path(self.ws).read_text(), "{")
        self.assertRegex(
            self.stderr.getvalue(),
            r"features\.json' is not valid JSON.*Cleaning up without the parts of the features",
        )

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
            self.assertEqual(
                cli._status(
                    ws=self.ws,
                    global_scoped_feature_registry=BUILTIN_TRUST.global_scoped_feature_registry,
                ),
                0,
            )
        self.assertEqual(stdout.getvalue(), "my-ws: starting or stopping\n")

    def test_start_takes_the_lock_again_after_a_probe_held_it(self):
        with (
            mock.patch.object(workspace_lock, "hold_lock", _fake_lock_attempts([False, True])),
            mock.patch.object(
                cli, "send_request_to_supervisor", side_effect=cli.SupervisorUnreachable
            ),
            mock.patch.object(workspace_lock, "lock_is_free", return_value=True),
            mock.patch.object(lifecycle, "find_leftover", return_value=None),
            mock.patch.object(lifecycle, "start_daemon", return_value=None) as start_daemon,
        ):
            self.assertEqual(
                cli._start(
                    self.ws,
                    trust=BUILTIN_TRUST,
                    rebuild=False,
                    open_window=False,
                ),
                0,
            )
        start_daemon.assert_called_once()

    def test_stop_takes_the_lock_again_after_a_probe_held_it(self):
        with (
            mock.patch.object(workspace_lock, "hold_lock", _fake_lock_attempts([False, True])),
            mock.patch.object(
                cli, "send_request_to_supervisor", side_effect=cli.SupervisorUnreachable
            ),
            mock.patch.object(workspace_lock, "lock_is_free", return_value=True),
            mock.patch.object(lifecycle, "find_leftover", return_value=None),
        ):
            self.assertEqual(cli._stop(self.ws, trust=BUILTIN_TRUST), 0)
        self.assertIn("my-ws is not running", self.stdout.getvalue())

    def test_status_of_a_stopped_workspace_does_not_take_the_lock(self):
        stdout = io.StringIO()
        with (
            mock.patch.object(workspace_lock, "hold_lock") as hold_lock,
            mock.patch.object(lifecycle, "find_leftover", return_value=None),
            redirect_stdout(stdout),
        ):
            self.assertEqual(
                cli._status(
                    ws=self.ws,
                    global_scoped_feature_registry=BUILTIN_TRUST.global_scoped_feature_registry,
                ),
                3,
            )
        hold_lock.assert_not_called()
        self.assertEqual(stdout.getvalue(), "my-ws: stopped\n")

    def test_start_fails_when_the_lock_stays_taken(self):
        with (
            mock.patch.object(
                workspace_lock, "hold_lock", side_effect=lambda ws: contextlib.nullcontext(False)
            ),
            mock.patch.object(
                cli, "send_request_to_supervisor", side_effect=cli.SupervisorUnreachable
            ),
            mock.patch.object(workspace_lock, "lock_is_free", return_value=True),
            self.assertRaisesRegex(CommandError, "cannot take the lock of my-ws"),
        ):
            cli._start(
                self.ws,
                trust=BUILTIN_TRUST,
                rebuild=False,
                open_window=False,
            )

    def test_open_asks_the_supervisor(self):
        with mock.patch.object(cli, "send_request_to_supervisor", return_value=_OPEN_REPLY) as send:
            self.assertEqual(cli._open(self.ws), 0)
        send.assert_called_once_with({"command": "open"}, ws=self.ws, timeout_in_seconds=60)
        self.assertEqual(self.stderr.getvalue(), "")

    def test_open_tells_the_warnings_since_the_start(self):
        reply = {"warnings": {"count": 2, "last": "the link hook died"}}
        with mock.patch.object(cli, "send_request_to_supervisor", return_value=reply):
            self.assertEqual(cli._open(self.ws), 0)
        self.assertIn(
            "normalbox: the supervisor of my-ws has given warnings since the start. The count"
            " is 2. See ",
            self.stderr.getvalue(),
        )
        self.assertIn(
            "supervisor.log' for each one. The last one: the link hook died\n",
            self.stderr.getvalue(),
        )

    def test_start_tells_the_warnings_of_a_running_workspace(self):
        reply = _status_message("running", warnings={"count": 1, "last": "the relay failed"})
        with (
            mock.patch.object(
                workspace_lock, "hold_lock", side_effect=lambda ws: contextlib.nullcontext(False)
            ),
            mock.patch.object(cli, "send_request_to_supervisor", return_value=reply),
        ):
            self.assertEqual(
                cli._start(
                    self.ws,
                    trust=BUILTIN_TRUST,
                    rebuild=False,
                    open_window=False,
                ),
                0,
            )
        self.assertIn("my-ws is already running", self.stdout.getvalue())
        self.assertIn("The count is 1. See ", self.stderr.getvalue())
        self.assertIn("The last one: the relay failed\n", self.stderr.getvalue())

    def start_with_open(self, *, start_status=0, open_reply=_OPEN_REPLY):
        with (
            mock.patch.object(lifecycle, "start", return_value=start_status),
            mock.patch.object(cli, "send_request_to_supervisor", return_value=open_reply) as send,
        ):
            return cli._start(
                self.ws,
                trust=BUILTIN_TRUST,
                rebuild=False,
                open_window=True,
            ), send

    def test_start_with_open_opens_a_window_after_the_start(self):
        status, send = self.start_with_open()
        self.assertEqual(status, 0)
        send.assert_called_once_with({"command": "open"}, ws=self.ws, timeout_in_seconds=60)

    def test_start_with_open_opens_a_window_of_a_running_workspace(self):
        replies = [_status_message("running"), _OPEN_REPLY]
        with (
            mock.patch.object(
                workspace_lock, "hold_lock", side_effect=lambda ws: contextlib.nullcontext(False)
            ),
            mock.patch.object(cli, "send_request_to_supervisor", side_effect=replies) as send,
        ):
            self.assertEqual(
                cli._start(
                    self.ws,
                    trust=BUILTIN_TRUST,
                    rebuild=False,
                    open_window=True,
                ),
                0,
            )
        self.assertEqual(
            [call.args[0] for call in send.call_args_list],
            [{"command": "status"}, {"command": "open"}],
        )
        self.assertIn("my-ws is already running", self.stdout.getvalue())

    def test_start_with_open_opens_no_window_after_a_failed_start(self):
        status, send = self.start_with_open(start_status=1)
        self.assertEqual(status, 1)
        send.assert_not_called()

    def test_start_with_open_reports_a_window_that_does_not_open(self):
        with self.assertRaisesRegex(
            CommandError,
            "^my-ws is running, but no window of its app opened: Chrome failed$",
        ):
            self.start_with_open(open_reply={"error": "Chrome failed"})

    def test_open_reports_the_error_of_the_supervisor(self):
        with (
            mock.patch.object(
                cli, "send_request_to_supervisor", return_value={"error": "my-ws is stopping"}
            ),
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
            forwards=[{"host_port": 5432, "box_port": 5432}, {"host_port": 8080, "box_port": 3000}],
        )
        stdout = io.StringIO()
        self.ws.issue_token()
        app = mock_app(response_failure="the status is 202")
        with (
            mock.patch.object(cli, "send_request_to_supervisor", return_value=reply),
            redirect_stdout(stdout),
        ):
            self.assertEqual(
                cli._status(ws=self.ws, global_scoped_feature_registry=registry_with_app(app)), 0
            )
        app.find_response_failure.assert_called_once_with(
            endpoint=ENDPOINT, token=self.ws.token_path.read_text()
        )
        self.assertEqual(
            stdout.getvalue().splitlines()[:8],
            [
                "my-ws: running",
                "  app: cannot show the window, because the status is 202",
                "  app gateway: http://127.0.0.1:47100",
                "  running since: 2026-12-01T00:00:00+00:00",
                "  Chrome: running",
                "  forward: 127.0.0.1:5432 -> 5432",
                "  forward: 127.0.0.1:8080 -> 3000",
                "  warnings: 2. The last one: the relay cannot start",
            ],
        )

    def test_status_shows_no_forward_line_without_forwards(self):
        self.hold_lock()
        stdout = io.StringIO()
        with (
            mock.patch.object(
                cli, "send_request_to_supervisor", return_value=_status_message("starting")
            ),
            redirect_stdout(stdout),
        ):
            self.assertEqual(
                cli._status(
                    ws=self.ws,
                    global_scoped_feature_registry=BUILTIN_TRUST.global_scoped_feature_registry,
                ),
                0,
            )
        self.assertNotIn("forward", stdout.getvalue())

    def run_forward(self, *arguments, reply=None):
        trust = make_trust(workspaces={"my-ws": self.ws.grant})
        with (
            mock.patch.object(cli, "load_trust", return_value=trust),
            mock.patch.object(
                cli, "send_request_to_supervisor", return_value=reply or {"forwards": []}
            ) as send,
        ):
            status = cli.main(["forward", str(self.root), *arguments])
        return status, send

    def test_forward_collects_the_options_of_each_kind_in_any_order(self):
        status, send = self.run_forward("-c", "8080:3000", "-d", "9000", "-D", "-c", "5432")
        self.assertEqual(status, 0)
        send.assert_called_once_with(
            cli.build_forward_request(
                ForwardChange(
                    delete_all=True,
                    host_ports_to_delete=(9000,),
                    forwards_to_create=(
                        Forward(host_port=8080, box_port=3000),
                        Forward(host_port=5432, box_port=5432),
                    ),
                )
            ),
            ws=self.ws,
            timeout_in_seconds=1200,
        )
        self.assertEqual(self.stdout.getvalue(), "")

    def test_forward_without_options_sends_an_empty_change(self):
        status, send = self.run_forward()
        self.assertEqual(status, 0)
        send.assert_called_once_with(
            cli.build_forward_request(ForwardChange()), ws=self.ws, timeout_in_seconds=1200
        )

    def test_forward_lists_the_forwards_after_the_change(self):
        reply = {
            "forwards": [
                {"host_port": 5432, "box_port": 5432},
                {"host_port": 8080, "box_port": 3000},
            ]
        }
        status, _ = self.run_forward("--delete", "9000", "--list", reply=reply)
        self.assertEqual(status, 0)
        self.assertEqual(self.stdout.getvalue(), "127.0.0.1:5432 -> 5432\n127.0.0.1:8080 -> 3000\n")

    def test_forward_lists_nothing_without_forwards(self):
        status, _ = self.run_forward("-D", "-l")
        self.assertEqual(status, 0)
        self.assertEqual(self.stdout.getvalue(), "")

    def test_forward_reports_the_error_of_the_supervisor_with_status_1(self):
        status, _ = self.run_forward("-d", "9000", reply={"error": "no forward uses port 9000"})
        self.assertEqual(status, 1)
        self.assertIn("normalbox: no forward uses port 9000", self.stderr.getvalue())

    def test_forward_to_a_stopped_workspace_fails_with_status_1(self):
        trust = make_trust(workspaces={"my-ws": self.ws.grant})
        with mock.patch.object(cli, "load_trust", return_value=trust):
            self.assertEqual(cli.main(["forward", str(self.root), "-c", "3000"]), 1)
        self.assertIn("normalbox: my-ws is not running", self.stderr.getvalue())

    def test_forward_reports_a_supervisor_that_does_not_reply_in_time(self):
        timeout = cli.SupervisorTimeout("the supervisor of my-ws did not reply in time")
        with (
            mock.patch.object(cli, "send_request_to_supervisor", side_effect=timeout),
            self.assertRaisesRegex(
                CommandError,
                "did not reply in time. The change can still be applied. Run `normalbox status`",
            ),
        ):
            cli._forward(ws=self.ws, change=ForwardChange(), list_forwards=False)

    def test_forward_refuses_an_argument_that_is_not_a_port(self):
        create_error = "argument -c/--create: {!r} does not have the form HOST_PORT[:BOX_PORT]"
        delete_error = "argument -d/--delete: {!r} is not a port number"
        cases = {
            **{
                f"-c={text}": create_error.format(text)
                for text in [
                    "",
                    "3000:",
                    ":3000",
                    "1:2:3",
                    "+3000",
                    "3_000",
                    " 3000",
                    "\uff13\uff10\uff10\uff10",
                ]
            },
            **{f"-d={text}": delete_error.format(text) for text in ["x", "-1", "1:2"]},
        }
        for argument, error in cases.items():
            stderr = io.StringIO()
            with (
                self.subTest(argument),
                mock.patch.object(cli, "send_request_to_supervisor") as send,
                contextlib.redirect_stderr(stderr),
                self.assertRaises(SystemExit) as raised,
            ):
                cli.main(["forward", str(self.root), argument])
            self.assertEqual(raised.exception.code, 2)
            self.assertEqual(
                stderr.getvalue().splitlines()[-1], f"normalbox forward: error: {error}"
            )
            send.assert_not_called()

    def test_status_checks_the_app_only_while_running(self):
        self.ws.issue_token()
        cases = {
            "responds": ("running", "responds"),
            "starting": ("starting", "not checked"),
        }
        for label, (state, shown) in cases.items():
            with self.subTest(label):
                self.assertEqual(
                    cli._describe_app(
                        ws=self.ws,
                        status=StatusReply.from_message(_status_message(state)),
                        global_scoped_feature_registry=registry_with_app(
                            mock_app(response_failure=None)
                        ),
                    ),
                    shown,
                )

    def test_status_checks_the_app_of_the_run(self):
        # The flavor of the grant has the app vscode, which the run did not
        # start.
        self.ws.issue_token()
        app = mock_app(response_failure=None)
        status = StatusReply.from_message(_status_message("running"))
        self.assertEqual(
            cli._describe_app(
                ws=self.ws,
                status=status,
                global_scoped_feature_registry=registry_with_app(app),
            ),
            "responds",
        )
        app.find_response_failure.assert_called_once()

    def test_status_does_not_check_an_app_that_the_host_tools_do_not_have(self):
        # A supervisor of another version of the host tools can report it.
        self.ws.issue_token()
        status = StatusReply.from_message(_status_message("running", app_name="absent"))
        self.assertEqual(
            cli._describe_app(
                ws=self.ws,
                status=status,
                global_scoped_feature_registry=registry_with_app(mock_app(response_failure=None)),
            ),
            "not checked, because the host tools have no app of feature absent",
        )

    def test_status_reports_a_running_workspace_without_a_token(self):
        status = StatusReply.from_message(_status_message("running"))
        app = mock_app(response_failure=None)
        self.assertEqual(
            cli._describe_app(
                ws=self.ws,
                status=status,
                global_scoped_feature_registry=registry_with_app(app),
            ),
            "no token",
        )
        app.find_response_failure.assert_not_called()

    def test_status_of_a_stopped_workspace_is_3(self):
        cases = {
            "clean": (completed(stdout="\n"), "my-ws: stopped\n"),
            "leftover": (
                completed(stdout="box-id\n"),
                "my-ws: stopped, but a run left containers. Run `normalbox stop`. Close any"
                " window of the app of my-ws that remains, because no link hook handles its"
                " links.\n",
            ),
            "Docker down": (
                completed(returncode=1, stderr="daemon is down"),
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
                self.assertEqual(
                    cli._status(
                        ws=self.ws,
                        global_scoped_feature_registry=BUILTIN_TRUST.global_scoped_feature_registry,
                    ),
                    3,
                )
            self.assertTrue(stdout.getvalue().startswith(output), stdout.getvalue())

    def test_status_of_a_stopped_workspace_reports_a_docker_client_that_cannot_be_prepared(self):
        stdout = io.StringIO()
        with (
            mock.patch.object(
                cli, "prepare_docker_client", side_effect=CommandError("cannot run 'docker'")
            ),
            redirect_stdout(stdout),
        ):
            self.assertEqual(
                cli._status(
                    ws=self.ws,
                    global_scoped_feature_registry=BUILTIN_TRUST.global_scoped_feature_registry,
                ),
                3,
            )
        self.assertEqual(
            stdout.getvalue(), "my-ws: stopped, but Docker cannot be used: cannot run 'docker'\n"
        )

    def test_stop_removes_the_files_and_fails_when_the_docker_client_cannot_be_prepared(self):
        self.ws.issue_token()
        with (
            mock.patch.object(
                lifecycle, "prepare_docker_client", side_effect=CommandError("cannot run 'docker'")
            ),
            self.assertRaisesRegex(CommandError, "^cannot run 'docker'$"),
        ):
            cli._stop(self.ws, trust=BUILTIN_TRUST)
        self.assertFalse(self.ws.token_path.exists())

    def test_stop_cleans_up_the_files_when_docker_is_down(self):
        self.ws.issue_token()
        with mock.patch("subprocess.run", return_value=completed(returncode=1, stderr="down")):
            self.assertEqual(cli._stop(self.ws, trust=BUILTIN_TRUST), 1)
        self.assertFalse(self.ws.token_path.exists())
        self.assertIn("but the containers cannot be listed", self.stdout.getvalue())
        self.assertIn("Close any window of the app of my-ws", self.stderr.getvalue())

    def test_start_of_a_running_workspace_succeeds(self):
        self.hold_lock()
        with (
            mock.patch.object(
                cli,
                "send_request_to_supervisor",
                return_value=_status_message("running"),
            ),
            mock.patch.object(lifecycle, "start_daemon") as start_daemon,
        ):
            self.assertEqual(
                cli._start(
                    self.ws,
                    trust=BUILTIN_TRUST,
                    rebuild=False,
                    open_window=False,
                ),
                0,
            )
        start_daemon.assert_not_called()

    def test_start_of_a_stopping_workspace_fails(self):
        self.hold_lock()
        with (
            mock.patch.object(
                cli,
                "send_request_to_supervisor",
                return_value=_status_message("stopping"),
            ),
            self.assertRaisesRegex(CommandError, "my-ws is stopping. Try again later."),
        ):
            cli._start(
                self.ws,
                trust=BUILTIN_TRUST,
                rebuild=False,
                open_window=False,
            )

    def test_start_runs_the_supervisor_in_a_daemon(self):
        completion = mock.Mock()

        def start_daemon(*, serve, log_path, failure_status):
            self.assertEqual(log_path, lifecycle.supervisor_log_path(self.ws))
            self.assertEqual(serve(completion), 0)
            return None

        with (
            mock.patch.object(lifecycle, "find_leftover", return_value=None),
            mock.patch.object(lifecycle, "start_daemon", side_effect=start_daemon),
            mock.patch.object(lifecycle, "_run_supervisor", return_value=0) as run_supervisor,
        ):
            self.assertEqual(
                cli._start(
                    self.ws,
                    trust=BUILTIN_TRUST,
                    rebuild=True,
                    open_window=False,
                ),
                0,
            )
        self.assertEqual(run_supervisor.call_args.kwargs["completion"], completion)
        spec = run_supervisor.call_args.kwargs["spec"]
        self.assertEqual((spec.ws, spec.rebuild), (self.ws, True))
        self.assertIn("my-ws is ready. Open a window", self.stdout.getvalue())

    def start_with_mocked_lifecycle(self, ws):
        with mock.patch.object(lifecycle, "start", return_value=0) as start:
            cli._start(
                ws,
                trust=BUILTIN_TRUST,
                rebuild=False,
                open_window=False,
            )
        return start

    def test_start_runs_with_the_features_of_the_flavor_and_of_the_guest_config(self):
        (self.root / ".normalbox" / "config.yaml").write_bytes(
            yaml_document({"features": ["claude"]})
        )
        flavor = make_flavor(app_name="vscode", features=frozenset({"dind"}))
        ws = Workspace(make_grant(name="my-ws", path=self.root, flavor=flavor))
        spec = self.start_with_mocked_lifecycle(ws).call_args.kwargs["spec"]
        self.assertEqual(
            spec.workspace_dependency_set.feature_names, frozenset({"vscode", "claude", "dind"})
        )
        self.assertEqual(spec.workspace_dependency_set.integrations, ())
        self.assertIs(spec.trust, BUILTIN_TRUST)

    def test_start_rejects_a_guest_config_with_an_unknown_feature(self):
        (self.root / ".normalbox" / "config.yaml").write_bytes(
            yaml_document({"features": ["unknown"]})
        )
        with self.assertRaisesRegex(CommandError, "feature 'unknown' in features of config.yaml"):
            self.start_with_mocked_lifecycle(self.ws)

    def test_the_supervisor_keeps_the_lock_after_the_start_returns(self):
        end_request_path = self.base / "end-request"

        def run_supervisor(*, spec, docker_client, completion):
            completion.move_output_and_report_ready()
            deadline = time.monotonic() + _TIMEOUT_IN_SEC
            while not end_request_path.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            return 0

        # The fork is real, so that the child really shares the descriptor
        # of the lock.
        with (
            mock.patch.object(lifecycle, "find_leftover", return_value=None),
            mock.patch.object(lifecycle, "_run_supervisor", side_effect=run_supervisor),
        ):
            self.assertEqual(
                cli._start(
                    self.ws,
                    trust=BUILTIN_TRUST,
                    rebuild=False,
                    open_window=False,
                ),
                0,
            )
        self.assertFalse(workspace_lock.lock_is_free(self.ws))
        end_request_path.write_text("")
        # The wait fails when the supervisor keeps the lock after its exit.
        cli._wait_for_lock_release(self.ws)

    def test_restart_stops_and_starts(self):
        events = []
        with (
            mock.patch.object(
                cli, "_stop", side_effect=lambda *args, **kwargs: events.append("stop") or 0
            ),
            mock.patch.object(
                cli,
                "_start",
                side_effect=lambda *args, **kwargs: events.append(("start", kwargs)) or 0,
            ),
        ):
            self.assertEqual(
                cli._restart(
                    self.ws,
                    trust=BUILTIN_TRUST,
                    rebuild=True,
                    open_window=True,
                ),
                0,
            )
        self.assertEqual(
            events,
            [
                "stop",
                (
                    "start",
                    {
                        "trust": BUILTIN_TRUST,
                        "rebuild": True,
                        "open_window": True,
                    },
                ),
            ],
        )

    def test_restart_does_not_start_after_a_failed_stop(self):
        with (
            mock.patch.object(cli, "_stop", return_value=1),
            mock.patch.object(cli, "_start") as start,
        ):
            self.assertEqual(
                cli._restart(
                    self.ws,
                    trust=BUILTIN_TRUST,
                    rebuild=False,
                    open_window=False,
                ),
                1,
            )
        start.assert_not_called()

    def test_stop_ignores_the_stop_signals_during_the_cleanup(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="box-id\n")):
            self.assertEqual(cli._stop(self.ws, trust=BUILTIN_TRUST), 0)
        self.assertEqual(
            self.ignored_signals(),
            {lifecycle.signal.SIGINT, lifecycle.signal.SIGHUP, lifecycle.signal.SIGTERM},
        )

    def test_status_reports_a_token_that_cannot_be_read(self):
        self.ws.token_path.mkdir(parents=True)
        status = StatusReply.from_message(_status_message("running"))
        self.assertRegex(
            cli._describe_app(
                ws=self.ws,
                status=status,
                global_scoped_feature_registry=registry_with_app(mock_app(response_failure=None)),
            ),
            "^cannot read the token: ",
        )

    def test_stop_reports_a_failed_cleanup(self):
        with (
            mock.patch.object(lifecycle, "find_leftover", return_value="a run left containers"),
            mock.patch("subprocess.run", return_value=completed(returncode=1)),
        ):
            self.assertEqual(cli._stop(self.ws, trust=BUILTIN_TRUST), 1)

    def test_main_reports_an_error(self):
        with mock.patch.object(cli, "load_trust", side_effect=CommandError("bad trust")):
            self.assertEqual(cli.main(["status", str(self.root)]), 1)
        self.assertIn("normalbox: bad trust", self.stderr.getvalue())

    def test_main_routes_the_subcommands(self):
        trust = make_trust(workspaces={"my-ws": self.ws.grant})
        cases = {
            "start": (
                ["start"],
                "_start",
                (
                    (self.ws,),
                    {
                        "trust": trust,
                        "rebuild": False,
                        "open_window": False,
                    },
                ),
            ),
            "start --rebuild": (
                ["start", "--rebuild"],
                "_start",
                (
                    (self.ws,),
                    {
                        "trust": trust,
                        "rebuild": True,
                        "open_window": False,
                    },
                ),
            ),
            "start --open": (
                ["start", "--open"],
                "_start",
                (
                    (self.ws,),
                    {
                        "trust": trust,
                        "rebuild": False,
                        "open_window": True,
                    },
                ),
            ),
            "restart": (
                ["restart"],
                "_restart",
                (
                    (self.ws,),
                    {
                        "trust": trust,
                        "rebuild": False,
                        "open_window": False,
                    },
                ),
            ),
            "restart --rebuild --open": (
                ["restart", "--rebuild", "--open"],
                "_restart",
                (
                    (self.ws,),
                    {
                        "trust": trust,
                        "rebuild": True,
                        "open_window": True,
                    },
                ),
            ),
            "stop": (
                ["stop"],
                "_stop",
                ((self.ws,), {"trust": trust}),
            ),
            "status": (
                ["status"],
                "_status",
                (
                    (),
                    {
                        "ws": self.ws,
                        "global_scoped_feature_registry": trust.global_scoped_feature_registry,
                    },
                ),
            ),
            "open": (["open"], "_open", ((self.ws,), {})),
            "forward": (
                ["forward"],
                "_forward",
                ((), {"ws": self.ws, "change": ForwardChange(), "list_forwards": False}),
            ),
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

    def test_main_shows_the_version(self):
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            cli.main(["--version"])
        self.assertEqual(raised.exception.code, 0)
        self.assertEqual(output.getvalue(), f"normalbox {read_version()}\n")

    def test_main_ends_an_early_interrupt_with_status_130(self):
        with mock.patch.object(cli, "load_trust", side_effect=KeyboardInterrupt):
            self.assertEqual(cli.main(["status", str(self.root)]), 130)


if __name__ == "__main__":
    unittest.main()
