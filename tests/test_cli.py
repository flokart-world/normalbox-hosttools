import fcntl
import http.server
import io
import os
import socket
import subprocess
import tempfile
import threading
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import NamedTuple
from unittest import mock

from normalbox import browser, cli
from normalbox.compose import compose_file_path
from normalbox.config import Config, Feature
from normalbox.errors import CommandError
from normalbox.trust import Trust, WorkspaceGrant
from normalbox.workspace import Workspace


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _layer_build_command(command):
    layer = mock.MagicMock()
    layer.return_value.__enter__.return_value = command
    return layer


def _response(status):
    response = mock.Mock()
    response.status = status
    return response


class _RunMocks(NamedTuple):
    responds: mock.Mock
    run_window: mock.Mock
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
        self.enterContext(redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        # A run would change the handlers of this process.
        self.enterContext(mock.patch.object(cli.signal, "signal"))

    def hold_lock(self):
        self.ws.runtime_dir.mkdir(parents=True, exist_ok=True)
        lock_file = self.enterContext(open(self.ws.runtime_dir / "lock", "w"))
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def write_run_files(self):
        self.ws.issue_token()
        browser.launch_page_path(self.ws).write_text("page")
        browser.profile_setup_marker_path(self.ws).write_text("")
        compose_file_path(self.ws).write_text("{}")
        (self.ws.runtime_dir / ".context-old").mkdir()

    def make_trust_with_dind_socket(self):
        dind_dir = self.base / "dind" / "my-ws"
        dind_dir.mkdir(parents=True)
        server = self.enterContext(socket.socket(socket.AF_UNIX))
        server.bind(str(dind_dir / "docker.sock"))
        return Trust(dind_root=self.base / "dind")

    def test_a_second_run_opens_a_window_and_does_not_clean_up(self):
        self.hold_lock()
        self.ws.issue_token()
        with (
            mock.patch.object(cli, "_editor_responds", return_value=True),
            mock.patch.object(cli.browser, "open_another_window") as open_window,
            mock.patch.object(cli, "_cleanup") as cleanup,
            mock.patch("subprocess.run") as run,
        ):
            self.assertEqual(cli._run(self.ws, Trust(), rebuild=False), 0)
        port = self.ws.reserve_port()
        open_window.assert_called_once_with(self.ws, port=port)
        cleanup.assert_not_called()
        run.assert_not_called()
        self.assertTrue(self.ws.token_path.exists())

    def test_a_second_run_refuses_a_workspace_without_a_token(self):
        self.hold_lock()
        with (
            mock.patch.object(cli, "_editor_responds") as responds,
            mock.patch.object(cli.browser, "open_another_window") as open_window,
            self.assertRaisesRegex(CommandError, "my-ws is starting or stopping"),
        ):
            cli._run(self.ws, Trust(), rebuild=False)
        responds.assert_not_called()
        open_window.assert_not_called()

    def test_a_second_run_refuses_an_editor_that_does_not_respond(self):
        self.hold_lock()
        self.ws.issue_token()
        with (
            mock.patch.object(cli, "_editor_responds", return_value=False),
            mock.patch.object(cli.browser, "open_another_window") as open_window,
            self.assertRaisesRegex(CommandError, "my-ws is starting or stopping"),
        ):
            cli._run(self.ws, Trust(), rebuild=False)
        open_window.assert_not_called()

    def test_down_refuses_a_running_workspace(self):
        self.hold_lock()
        with self.assertRaisesRegex(CommandError, "my-ws is running"):
            cli._down(self.ws, Trust())

    def test_down_cleans_up_without_dind_and_fails_when_the_config_is_invalid(self):
        (self.root / ".normalbox" / "config.yaml").write_text("unknown: 1\n")
        with mock.patch.object(cli, "_cleanup", return_value=True) as cleanup:
            self.assertEqual(cli._down(self.ws, Trust()), 1)
        cleanup.assert_called_once_with(self.ws, Config(), Trust())
        self.assertIn("Cleaning up without dind", self.stderr.getvalue())

    def test_cleanup_removes_the_files_when_docker_fails(self):
        self.write_run_files()
        with mock.patch("subprocess.run", return_value=_completed(returncode=1)):
            cli._cleanup(self.ws, Config(), Trust())
        self.assertFalse(self.ws.token_path.exists())
        self.assertFalse(browser.launch_page_path(self.ws).exists())
        self.assertFalse(browser.headless_chrome_exited_normally(self.ws))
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

    def test_down_ignores_the_stop_signals(self):
        with mock.patch("subprocess.run", return_value=_completed()):
            self.assertEqual(cli._down(self.ws, Trust()), 0)
        self.assertEqual(
            self.ignored_signals(), {cli.signal.SIGINT, cli.signal.SIGHUP, cli.signal.SIGTERM}
        )

    def test_the_stop_signals_raise_a_stop_request(self):
        cli._install_signal_handlers()
        handlers = {call.args[0]: call.args[1] for call in cli.signal.signal.call_args_list}
        self.assertEqual(set(handlers), {cli.signal.SIGHUP, cli.signal.SIGTERM})
        for signum, handler in handlers.items():
            with self.subTest(signum.name), self.assertRaises(cli._StopRequested):
                handler(signum, None)

    def test_a_stop_request_cleans_up(self):
        with (
            mock.patch.object(cli, "build_plan_draft", side_effect=cli._StopRequested),
            mock.patch.object(cli, "_cleanup", return_value=True) as cleanup,
        ):
            self.assertEqual(cli._run(self.ws, Trust(), rebuild=False), 0)
        cleanup.assert_called_once()
        self.assertIn("normalbox: stopping", self.stderr.getvalue())
        self.assertEqual(
            self.ignored_signals(), {cli.signal.SIGINT, cli.signal.SIGHUP, cli.signal.SIGTERM}
        )

    def test_a_run_reports_a_failed_cleanup(self):
        with (
            mock.patch.object(cli, "build_plan_draft", side_effect=cli._StopRequested),
            mock.patch.object(cli, "_cleanup", return_value=False),
        ):
            self.assertEqual(cli._run(self.ws, Trust(), rebuild=False), 1)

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

    def test_down_reports_a_failed_cleanup(self):
        with mock.patch("subprocess.run", return_value=_completed(returncode=1)):
            self.assertEqual(cli._down(self.ws, Trust()), 1)

    def run_with_plan(self, *, relay_image=None, registry_class=None, status=0) -> _RunMocks:
        """Runs the workspace with mocks in place of the commands, the plan and the browser.

        `registry_class` replaces CallbackRelayRegistry when it is given.
        Asserts that the run returns `status`.
        """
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
            mock.patch.object(cli.browser, "run_editor_window") as run_window,
            mock.patch.object(cli, "CallbackRelayRegistry", registry_class or mock.Mock()),
            mock.patch("subprocess.run", return_value=_completed()) as run,
        ):
            self.assertEqual(cli._run(self.ws, Trust(), rebuild=False), status)
        return _RunMocks(responds=responds, run_window=run_window, run=run)

    def test_a_run_starts_the_editor_and_cleans_up_when_the_window_closes(self):
        mocks = self.run_with_plan()
        run = mocks.run
        port = self.ws.reserve_port()
        # The cleanup removes the token file, so the token comes from the
        # check that the editor responds.
        token = mocks.responds.call_args.args[1]
        mocks.run_window.assert_called_once_with(
            self.ws, port=port, token=token, before_open=cli._ignore_link, warn=cli._warn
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
            origins=origins, image=image, open_box=mock.ANY, warn=cli._warn
        )
        self.assertEqual(mocks.run_window.call_args.kwargs["before_open"], registry.start_relay_for)
        registry.close.assert_called_once_with()

    def test_a_run_closes_the_relays_before_the_cleanup(self):
        events = []
        registry_class = mock.Mock()
        registry_class.return_value.close.side_effect = lambda: events.append("close")

        def cleanup(*args):
            events.append("cleanup")
            return True

        with mock.patch.object(cli, "_cleanup", side_effect=cleanup):
            self.run_with_plan(relay_image="nginx", registry_class=registry_class)
        self.assertEqual(events, ["close", "cleanup"])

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

    def test_a_failed_run_cleans_up(self):
        with (
            mock.patch.object(cli, "build_plan_draft", side_effect=CommandError("bad plan")),
            mock.patch.object(cli, "_cleanup") as cleanup,
            self.assertRaisesRegex(CommandError, "bad plan"),
        ):
            cli._run(self.ws, Trust(), rebuild=False)
        cleanup.assert_called_once()

    def test_an_interrupted_run_cleans_up(self):
        with (
            mock.patch.object(cli, "build_plan_draft", side_effect=KeyboardInterrupt),
            mock.patch.object(cli, "_cleanup") as cleanup,
        ):
            self.assertEqual(cli._run(self.ws, Trust(), rebuild=False), 0)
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
            self.assertEqual(cli.main([str(self.root)]), 1)
        self.assertIn("normalbox: bad trust", self.stderr.getvalue())

    def test_main_routes_the_options(self):
        trust = Trust(workspaces={"my-ws": self.ws.grant})
        cases = {
            "--down": (["--down"], "_down", ((self.ws, trust), {})),
            "--rebuild": (["--rebuild"], "_run", ((self.ws, trust), {"rebuild": True})),
            "no option": ([], "_run", ((self.ws, trust), {"rebuild": False})),
        }
        for label, (options, target, (args, kwargs)) in cases.items():
            with (
                self.subTest(label),
                mock.patch.object(cli, "load_trust", return_value=trust),
                mock.patch.object(cli, target, return_value=0) as called,
            ):
                self.assertEqual(cli.main([*options, str(self.root)]), 0)
                called.assert_called_once_with(*args, **kwargs)

    def test_main_ends_an_early_interrupt_with_status_130(self):
        with mock.patch.object(cli, "load_trust", side_effect=KeyboardInterrupt):
            self.assertEqual(cli.main([str(self.root)]), 130)


if __name__ == "__main__":
    unittest.main()
