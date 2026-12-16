import io
import ipaddress
import json
import os
import re
import stat
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple
from unittest import mock

from normalbox import browser, lifecycle, nginx_release, user_scopes, workspace_lock
from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.compose import compose_file_path
from normalbox.errors import CommandError
from normalbox.event_conjunction import EventConjunction
from normalbox.feature_record import (
    feature_record_path,
    read_feature_record,
    write_feature_record,
)
from normalbox.features.base import Cleanup, NameEffect, Worker
from normalbox.features.claude import ClaudeImageLayer
from normalbox.features.dind import DindGlobalConfiguration
from normalbox.features.vscode.feature import VscodeApp, VscodeImageLayer
from normalbox.guest_config import GuestConfig
from normalbox.realm import Realm
from normalbox.trust import parse_trust
from normalbox.workspace import Workspace
from tests.app_fixtures import ENDPOINT, GATEWAY_PORT, mock_app
from tests.feature_fixtures import BareGlobalScopedFeature, BareUnscopedFeature, create_feature
from tests.grant_fixtures import make_grant
from tests.process_results import completed
from tests.trust_fixtures import BUILTIN_TRUST, make_trust
from tests.workspace_case import WorkspaceTestCase
from tests.workspace_dependency_set_fixtures import (
    CLAUDE_DEPENDENCY_SET,
    DIND_COMMAND,
    VSCODE_ONLY_DEPENDENCY_SET,
    dind_config,
)
from tests.yaml_fixtures import yaml_document

_CALLBACK_ORIGINS = frozenset({"https://claude.ai"})
_SIDECAR_IMAGE_ID = "sha256:" + "d" * 64
_EGRESS_IMAGE_ID = "sha256:" + "e" * 64
_BUILDER_APPARMOR_PROFILE_NAME = "profile-of-the-builder"
_BUILD_ENVIRONMENT = {"DOCKER_CONFIG": "/config-of-the-builds"}
_HOLDER_IP_ADDRESS = ipaddress.ip_address("172.18.0.2")


def _context_class(*, events=None, stop_result=None):
    events = [] if events is None else events
    context_class = mock.Mock()

    def stop(clean_up):
        events.append("stop")
        cleanup_result = clean_up()
        events.append(("cleanup returns", cleanup_result))
        return cleanup_result if stop_result is None else stop_result

    context_class.return_value.stop.side_effect = stop
    return context_class


class _RecordingCleanup(Cleanup):
    def __init__(self, *, name, calls, error=None):
        self._name = name
        self._calls = calls
        self._error = error

    def run(self, spec):
        self._calls.append((self._name, spec))
        if self._error is not None:
            raise self._error


def _feature_with_cleanup(*, feature_name, calls, error=None):

    class _Feature(BareUnscopedFeature):
        name = feature_name
        name_effects_by_realm = MappingProxyType(dict.fromkeys(Realm, NameEffect.ENABLES))

    class _GlobalScopedFeature(BareGlobalScopedFeature):
        def cleanup(self):
            return _RecordingCleanup(name=feature_name, calls=calls, error=error)

    return _GlobalScopedFeature(unscoped_feature=create_feature(_Feature))


class _RunMocks(NamedTuple):
    app: mock.Mock
    responds: mock.Mock
    context_class: mock.Mock
    context: mock.Mock
    launcher: mock.Mock
    set_up_profile: mock.Mock
    run: mock.Mock
    start_interop_keeper: mock.Mock
    browser_steps: mock.Mock
    build_plan_draft: mock.Mock
    gateway_class: mock.Mock
    start_containers: mock.Mock
    start_url_opener: mock.Mock
    app_chrome_owner_class: mock.Mock


class LifecycleTest(WorkspaceTestCase):
    def prepare_build_environment(self, *, config_dir):
        self.build_config_dirs.append(config_dir)
        return _BUILD_ENVIRONMENT

    def setUp(self):
        super().setUp()
        # Most tests clean up a project that has containers.
        self.project_has_containers_or_networks = self.enterContext(
            mock.patch.object(
                lifecycle, "compose_project_has_containers_or_networks", return_value=True
            )
        )
        # The real function asks Docker for the endpoint of the daemon.
        self.build_config_dirs = []
        self.enterContext(
            mock.patch.object(
                lifecycle, "prepare_build_environment", side_effect=self.prepare_build_environment
            )
        )

        # The real functions run Docker Buildx.
        self.builder = self.enterContext(mock.patch.object(lifecycle, "builder"))
        # The real function asks Docker for the labels of the built image.
        self.image_labels = self.enterContext(mock.patch.object(lifecycle, "image_labels"))

    def write_run_files(self):
        self.ws.issue_token()
        browser.launch_page_path(self.ws).write_text("page")
        compose_file_path(self.ws).write_text("{}")
        (self.ws.runtime_dir / ".context-old").mkdir()
        (self.ws.runtime_dir / ".docker-config-old" / "buildx").mkdir(parents=True)
        (self.ws.runtime_dir / "features").mkdir()
        (self.ws.runtime_dir / "features" / "old.sock").write_text("")

    def start_spec(
        self,
        *,
        rebuild=False,
        workspace_dependency_set=VSCODE_ONLY_DEPENDENCY_SET,
        app=None,
        trust=None,
    ):
        self.enterContext(
            mock.patch.object(
                lifecycle.StartSpec,
                "app",
                new_callable=mock.PropertyMock,
                return_value=app or mock_app(responds=True),
            )
        )
        return lifecycle.StartSpec(
            ws=self.ws,
            trust=trust or BUILTIN_TRUST,
            config=GuestConfig(),
            workspace_dependency_set=workspace_dependency_set,
            gateway_port=GATEWAY_PORT,
            rebuild=rebuild,
        )

    def test_the_spec_gives_the_app_of_the_flavor_of_the_workspace(self):
        spec = lifecycle.StartSpec(
            ws=self.ws,
            trust=BUILTIN_TRUST,
            config=GuestConfig(),
            workspace_dependency_set=VSCODE_ONLY_DEPENDENCY_SET,
            gateway_port=GATEWAY_PORT,
            rebuild=False,
        )
        self.assertIsInstance(spec.app, VscodeApp)

    def build_images(self, *, rebuild):
        lifecycle._build_images(
            ws=self.ws,
            config=GuestConfig(),
            image_layers=(),
            rebuild=rebuild,
            egress_image_id=_EGRESS_IMAGE_ID,
            builder_apparmor_profile_name=None,
        )

    def start(self, *, if_lock_taken_by_other=None, leftover=None):
        with mock.patch.object(lifecycle, "find_leftover", return_value=leftover):
            return lifecycle.start(
                spec=self.start_spec(), if_lock_taken_by_other=if_lock_taken_by_other or mock.Mock()
            )

    def test_start_cleans_up_a_leftover_before_it_enters_the_scope(self):
        events = []
        self.enter_scope.side_effect = lambda name: events.append("enter")

        def down(ws, *, trust):
            self.assertFalse(workspace_lock.lock_is_free(self.ws))
            events.append("cleanup")
            return lifecycle.exit_statuses.SUCCESS

        with (
            mock.patch.object(lifecycle, "_down_locked", side_effect=down),
            mock.patch.object(
                lifecycle, "start_daemon", side_effect=lambda *args, **kwargs: events.append("fork")
            ),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            self.start(leftover="a run left containers")
        self.assertEqual(events, ["cleanup", "enter", "fork"])
        self.assertIn("my-ws is not running, but a run left containers", output.getvalue())
        self.assertIn("Close any window of the app of my-ws", errors.getvalue())

    def test_start_does_not_start_after_a_failed_cleanup_of_a_leftover(self):
        with (
            mock.patch.object(
                lifecycle, "_down_locked", return_value=lifecycle.exit_statuses.FAILURE
            ),
            mock.patch.object(lifecycle, "start_daemon") as start_daemon,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(
                self.start(leftover="a run left containers"), lifecycle.exit_statuses.FAILURE
            )
        start_daemon.assert_not_called()
        self.enter_scope.assert_not_called()

    def test_start_without_a_leftover_cleans_up_nothing(self):
        with (
            mock.patch.object(lifecycle, "_down_locked") as down,
            mock.patch.object(lifecycle, "start_daemon", return_value=None),
        ):
            self.start()
        down.assert_not_called()

    def test_start_does_not_start_while_another_process_holds_the_lock(self):
        self.hold_lock()
        with mock.patch.object(lifecycle, "start_daemon") as start_daemon:
            self.assertEqual(self.start(if_lock_taken_by_other=lambda: 7), 7)
        start_daemon.assert_not_called()
        self.wait_until_scope_is_gone.assert_not_called()
        self.enter_scope.assert_not_called()

    def test_start_holds_the_lock_while_it_starts_the_daemon(self):
        def start_daemon(*, serve, log_path, failure_status):
            self.assertFalse(workspace_lock.lock_is_free(self.ws))
            return 0

        with mock.patch.object(lifecycle, "start_daemon", side_effect=start_daemon):
            self.assertEqual(self.start(), 0)

    def test_start_enters_the_scope_of_the_run_before_it_starts_the_daemon(self):
        events = []

        def wait_until_scope_is_gone(*, name, timeout_in_seconds):
            self.assertFalse(workspace_lock.lock_is_free(self.ws))
            events.append(("wait", name))

        self.wait_until_scope_is_gone.side_effect = wait_until_scope_is_gone
        self.enter_scope.side_effect = lambda name: events.append(("enter", name))
        with mock.patch.object(
            lifecycle, "start_daemon", side_effect=lambda *args, **kwargs: events.append("fork")
        ):
            self.assertEqual(self.start(), 0)
        self.assertEqual(
            events,
            [("wait", "normalbox-my-ws.scope"), ("enter", "normalbox-my-ws.scope"), "fork"],
        )

    def test_start_does_not_start_the_daemon_without_the_scope(self):
        for name, failing_mock in [
            ("the old scope remains", self.wait_until_scope_is_gone),
            ("the scope cannot be entered", self.enter_scope),
        ]:
            failing_mock.side_effect = CommandError("no scope")
            with (
                self.subTest(name),
                mock.patch.object(lifecycle, "start_daemon") as start_daemon,
                self.assertRaisesRegex(CommandError, "^no scope$"),
            ):
                self.start()
            start_daemon.assert_not_called()
            failing_mock.side_effect = None

    def make_scope_remain_once(self, events):
        results = iter([user_scopes.ScopeRemainsError("the scope remains")])

        def wait_until_scope_is_gone(*, name, timeout_in_seconds):
            events.append(("wait", name))
            error = next(results, None)
            if error is not None:
                raise error

        def stop_scope(name):
            self.assertFalse(workspace_lock.lock_is_free(self.ws))
            events.append(("stop", name))

        self.wait_until_scope_is_gone.side_effect = wait_until_scope_is_gone
        self.stop_scope.side_effect = stop_scope

    def test_start_stops_the_scope_of_an_earlier_run_that_remains(self):
        events = []
        self.make_scope_remain_once(events)
        self.enter_scope.side_effect = lambda name: events.append(("enter", name))
        with mock.patch.object(
            lifecycle, "start_daemon", side_effect=lambda *args, **kwargs: events.append("fork")
        ):
            self.assertEqual(self.start(), 0)
        scope = "normalbox-my-ws.scope"
        self.assertEqual(
            events,
            [("wait", scope), ("stop", scope), ("wait", scope), ("enter", scope), "fork"],
        )
        self.assertIn(
            f"A process of an earlier run of my-ws remains in {scope}. Stopping the scope.",
            self.stdout.getvalue(),
        )

    def test_start_does_not_start_when_the_scope_of_an_earlier_run_cannot_be_stopped(self):
        self.make_scope_remain_once([])
        self.stop_scope.side_effect = CommandError("cannot stop")
        with (
            mock.patch.object(lifecycle, "start_daemon") as start_daemon,
            self.assertRaisesRegex(CommandError, "^cannot stop$"),
        ):
            self.start()
        start_daemon.assert_not_called()
        self.enter_scope.assert_not_called()

    def test_cleanup_of_a_leftover_stops_the_scope_of_an_earlier_run_that_remains(self):
        events = []
        self.make_scope_remain_once(events)
        with mock.patch.object(lifecycle, "find_leftover", return_value=None):
            self.assertEqual(
                lifecycle.clean_up_leftover(
                    ws=self.ws,
                    trust=BUILTIN_TRUST,
                    if_lock_taken_by_other=mock.Mock(),
                ),
                lifecycle.exit_statuses.SUCCESS,
            )
        scope = "normalbox-my-ws.scope"
        self.assertEqual(events, [("wait", scope), ("stop", scope), ("wait", scope)])
        self.assertIn("my-ws is not running", self.stdout.getvalue())

    def test_cleanup_of_a_leftover_does_not_run_while_another_process_holds_the_lock(self):
        self.hold_lock()
        with mock.patch.object(lifecycle, "find_leftover") as find_leftover:
            self.assertEqual(
                lifecycle.clean_up_leftover(
                    ws=self.ws,
                    trust=BUILTIN_TRUST,
                    if_lock_taken_by_other=lambda: 7,
                ),
                7,
            )
        find_leftover.assert_not_called()

    def run_supervisor(self):
        return lifecycle._run_supervisor(spec=self.start_spec(), completion=mock.Mock())

    def test_start_returns_the_status_of_a_failed_daemon(self):
        with mock.patch.object(lifecycle, "start_daemon", return_value=130):
            self.assertEqual(self.start(), 130)

    def test_the_supervisor_reports_a_failed_start_with_status_1(self):
        def start_daemon(*, serve, log_path, failure_status):
            return serve(mock.Mock())

        with (
            mock.patch.object(lifecycle, "start_daemon", side_effect=start_daemon),
            mock.patch.object(lifecycle, "_run_supervisor", side_effect=CommandError("bad plan")),
        ):
            self.assertEqual(self.start(), 1)
        self.assertIn("normalbox: bad plan", self.stderr.getvalue())

    def test_cleanup_removes_the_files_when_docker_fails(self):
        self.write_run_files()
        with mock.patch("subprocess.run", return_value=completed(returncode=1)):
            lifecycle._cleanup(self.ws)
        self.assertFalse(self.ws.token_path.exists())
        self.assertFalse(browser.launch_page_path(self.ws).exists())
        self.assertFalse(compose_file_path(self.ws).exists())
        self.assertFalse((self.ws.runtime_dir / ".context-old").exists())
        self.assertFalse((self.ws.runtime_dir / ".docker-config-old").exists())
        self.assertFalse((self.ws.runtime_dir / "features").exists())
        self.assertIn("cannot remove the containers", self.stderr.getvalue())

    def test_cleanup_continues_when_a_removal_fails(self):
        self.write_run_files()
        with (
            mock.patch.object(
                lifecycle, "remove_plan_files", side_effect=PermissionError("denied")
            ),
            mock.patch("subprocess.run", return_value=completed()) as run,
        ):
            lifecycle._cleanup(self.ws)
        self.assertFalse(self.ws.token_path.exists())
        self.assertIn("cannot remove the files of the run: denied", self.stderr.getvalue())
        self.assertEqual(run.call_args.args[0][-2:], ["down", "--remove-orphans"])

    def test_cleanup_does_not_run_down_for_a_project_without_containers_or_networks(self):
        self.project_has_containers_or_networks.return_value = False
        with mock.patch("subprocess.run", return_value=completed()) as run:
            self.assertTrue(lifecycle._cleanup(self.ws))
        self.assertNotIn("down", [arg for call in run.call_args_list for arg in call.args[0]])
        self.project_has_containers_or_networks.assert_called_once_with(
            project="normalbox-my-ws",
            timeout_in_seconds=lifecycle._SHORT_COMMAND_TIMEOUT_IN_SECONDS,
        )

    def test_cleanup_runs_down_when_the_containers_and_networks_cannot_be_listed(self):
        self.project_has_containers_or_networks.side_effect = CommandError("cannot connect")
        with mock.patch("subprocess.run", return_value=completed()) as run:
            self.assertTrue(lifecycle._cleanup(self.ws))
        self.assertEqual(run.call_args.args[0][-2:], ["down", "--remove-orphans"])
        self.assertEqual(self.stderr.getvalue(), "")

    def test_cleanup_continues_when_docker_cannot_start(self):
        self.write_run_files()
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("docker")):
            lifecycle._cleanup(self.ws)
        self.assertFalse(self.ws.token_path.exists())
        self.assertIn("cannot run 'docker'", self.stderr.getvalue())

    def test_the_stop_signals_raise_a_stop_request(self):
        lifecycle._install_signal_handlers()
        handlers = {call.args[0]: call.args[1] for call in lifecycle.signal.signal.call_args_list}
        self.assertEqual(set(handlers), {lifecycle.signal.SIGHUP, lifecycle.signal.SIGTERM})
        for signum, handler in handlers.items():
            lifecycle.signal.signal.reset_mock()
            with self.subTest(signum.name), self.assertRaises(lifecycle._StopRequested):
                handler(signum, None)
            self.assertEqual(
                self.ignored_signals(),
                {lifecycle.signal.SIGINT, lifecycle.signal.SIGHUP, lifecycle.signal.SIGTERM},
            )

    def test_a_stop_request_of_the_supervisor_signals_the_main_thread(self):
        context_class = _context_class()
        with (
            mock.patch.object(lifecycle, "SupervisorContext", context_class),
            mock.patch.object(lifecycle, "build_plan_draft", side_effect=lifecycle._StopRequested),
            mock.patch.object(lifecycle, "_cleanup", return_value=True),
        ):
            self.run_supervisor()
        request_stop = context_class.call_args.kwargs["request_stop"]
        with mock.patch.object(lifecycle.os, "kill") as kill:
            request_stop()
        kill.assert_called_once_with(os.getpid(), lifecycle.signal.SIGTERM)

    def test_a_stop_request_during_the_start_cleans_up(self):
        with (
            mock.patch.object(lifecycle, "SupervisorContext", _context_class()),
            mock.patch.object(lifecycle, "build_plan_draft", side_effect=lifecycle._StopRequested),
            mock.patch.object(lifecycle, "_cleanup", return_value=True) as cleanup,
        ):
            self.assertEqual(self.run_supervisor(), 130)
        cleanup.assert_called_once()
        self.assertIn("normalbox: stopping", self.stderr.getvalue())
        self.assertEqual(
            self.ignored_signals(),
            {lifecycle.signal.SIGINT, lifecycle.signal.SIGHUP, lifecycle.signal.SIGTERM},
        )

    def test_a_start_reports_a_stop_with_problems(self):
        with (
            mock.patch.object(lifecycle, "SupervisorContext", _context_class(stop_result=False)),
            mock.patch.object(lifecycle, "build_plan_draft", side_effect=lifecycle._StopRequested),
            mock.patch.object(lifecycle, "_cleanup", return_value=True) as cleanup,
        ):
            self.assertEqual(self.run_supervisor(), 1)
        cleanup.assert_called_once()

    def watch_box(self, check_results):
        warnings = []
        with (
            mock.patch.object(
                lifecycle, "_box_running", side_effect=[*check_results, lifecycle._StopRequested()]
            ),
            mock.patch.object(lifecycle.time, "sleep"),
            self.assertRaises(lifecycle._StopRequested),
        ):
            lifecycle._watch_box(ws=self.ws, report_warning=warnings.append)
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

    def test_a_start_reports_a_failed_cleanup(self):
        with (
            mock.patch.object(lifecycle, "SupervisorContext", _context_class()),
            mock.patch.object(lifecycle, "build_plan_draft", side_effect=lifecycle._StopRequested),
            mock.patch.object(lifecycle, "_cleanup", return_value=False),
        ):
            self.assertEqual(self.run_supervisor(), 1)

    def test_the_cleanup_parts_run_in_order(self):
        calls = []
        features = (
            _feature_with_cleanup(feature_name="a", calls=calls),
            _feature_with_cleanup(feature_name="b", calls=calls),
        )
        self.assertTrue(lifecycle._run_cleanup_parts(self.ws, features=features))
        self.assertEqual([name for name, _ in calls], ["a", "b"])
        for _, spec in calls:
            self.assertEqual(spec.workspace_name, "my-ws")
            self.assertEqual(spec.timeout_in_seconds, 300)

    def test_a_failed_cleanup_part_warns_and_the_later_parts_run(self):
        calls = []
        features = (
            _feature_with_cleanup(
                feature_name="a", calls=calls, error=CommandError("the container remains")
            ),
            _feature_with_cleanup(feature_name="b", calls=calls),
        )
        self.assertFalse(lifecycle._run_cleanup_parts(self.ws, features=features))
        self.assertEqual([name for name, _ in calls], ["a", "b"])
        self.assertIn("cannot clean up feature a: the container remains", self.stderr.getvalue())

    def test_cleanup_runs_no_cleanup_part(self):
        with (
            mock.patch("subprocess.run", return_value=completed()),
            mock.patch.object(lifecycle, "_run_cleanup_parts") as run_cleanup_parts,
        ):
            lifecycle._cleanup(self.ws)
        run_cleanup_parts.assert_not_called()

    def test_cleanup_continues_when_the_terminal_is_gone(self):
        self.write_run_files()
        broken_terminal = mock.Mock()
        broken_terminal.write.side_effect = OSError(5, "Input/output error")
        with (
            redirect_stdout(broken_terminal),
            redirect_stderr(broken_terminal),
            mock.patch("subprocess.run", return_value=completed(returncode=1)) as run,
        ):
            self.assertFalse(lifecycle._cleanup(self.ws))
        self.assertFalse(self.ws.token_path.exists())
        self.assertEqual(run.call_args.args[0][-2:], ["down", "--remove-orphans"])

    def test_cleanup_ends_a_command_that_hangs(self):
        hung_command_error = subprocess.TimeoutExpired(cmd="docker", timeout=300)
        with mock.patch("subprocess.run", side_effect=hung_command_error) as run:
            self.assertFalse(lifecycle._cleanup(self.ws))
        self.assertEqual(run.call_args.kwargs["timeout"], 300)
        self.assertIn("did not finish in 300 seconds", self.stderr.getvalue())

    def test_cleanup_removes_a_copy_with_a_read_only_directory(self):
        copy_dir = self.ws.runtime_dir / ".context-old"
        (copy_dir / "sub").mkdir(parents=True)
        (copy_dir / "sub" / "file").write_text("x")
        os.chmod(copy_dir / "sub", 0o555)
        with mock.patch("subprocess.run", return_value=completed()):
            self.assertTrue(lifecycle._cleanup(self.ws))
        self.assertFalse(copy_dir.exists())

    def run_with_plan(
        self,
        *,
        relays_callbacks=False,
        rebuild=False,
        workspace_dependency_set=VSCODE_ONLY_DEPENDENCY_SET,
        callback_registry_class=None,
        forward_registry_class=None,
        gateway_class=None,
        app=None,
        status=0,
        events=None,
        profile_error=None,
        wsl=False,
        trust=None,
        workers=(),
    ) -> _RunMocks:
        events = [] if events is None else events
        gateway_class = gateway_class or mock.Mock()
        gateway_class.return_value.endpoint = ENDPOINT
        context_class = _context_class(events=events)
        context = context_class.return_value
        context.enter_running.side_effect = lambda **kwargs: events.append("running")
        completion = mock.Mock()
        completion.move_output_and_report_ready.side_effect = lambda: events.append("ready")

        def set_up_profile(*, launcher, app, token):
            events.append("profile")
            if profile_error is not None:
                raise profile_error

        def watch_box_until_stop(*, ws, report_warning):
            self.assertEqual(report_warning, context.warn)
            events.append("wait")
            raise lifecycle._StopRequested()

        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        draft = mock.Mock()
        draft.finish.return_value.warnings = ()
        draft.finish.return_value.feature_runtime_dirs = (
            self.ws.runtime_dir / "features" / "fake",
        )
        draft.finish.return_value.workers = workers
        if relays_callbacks:
            self.ws = Workspace(
                make_grant(name="my-ws", path=self.root, callback_origins=_CALLBACK_ORIGINS)
            )

        def run_command(command, **kwargs):
            if "normalbox-sidecar" in command:
                events.append("sidecar image")
                Path(command[command.index("--iidfile") + 1]).write_text(_SIDECAR_IMAGE_ID)
            if "normalbox-egress" in command:
                Path(command[command.index("--iidfile") + 1]).write_text(_EGRESS_IMAGE_ID)
            if command[4:] == ["ps", "-q", "--status", "running", "reserved_network-holder"]:
                return completed(stdout="holder-id\n")
            return completed()

        def start_containers(**kwargs):
            self.record_at_container_start = read_feature_record(self.ws)
            self.launcher_prepared_at_container_start = prepare_launcher.called
            events.append("containers")

        browser_steps = mock.Mock()
        launcher_function_name = "prepare_wsl_launcher" if wsl else "prepare_native_launcher"
        app = app or mock_app(responds=True)
        with (
            mock.patch.object(
                lifecycle, "build_plan_draft", return_value=draft
            ) as build_plan_draft,
            mock.patch.object(
                lifecycle, "_start_containers", side_effect=start_containers
            ) as start_containers_mock,
            mock.patch.object(lifecycle.browser, "is_wsl", return_value=wsl),
            mock.patch.object(lifecycle.browser, launcher_function_name) as prepare_launcher,
            mock.patch.object(
                lifecycle.wsl_interop, "start_interop_keeper"
            ) as start_interop_keeper,
            mock.patch.object(
                lifecycle.browser, "set_up_profile", side_effect=set_up_profile
            ) as set_up_profile_mock,
            mock.patch.object(lifecycle, "SupervisorContext", context_class),
            mock.patch.object(lifecycle, "_watch_box", side_effect=watch_box_until_stop),
            mock.patch.object(
                lifecycle, "CallbackRelayRegistry", callback_registry_class or mock.Mock()
            ),
            mock.patch.object(lifecycle, "ForwardRegistry", forward_registry_class or mock.Mock()),
            # The real function starts a thread that never ends.
            mock.patch.object(lifecycle, "start_url_opener") as start_url_opener,
            mock.patch.object(lifecycle, "AppChromeOwner") as app_chrome_owner_class,
            # The real gateway listens on a port of the host, and the real
            # function asks Docker for the address.
            mock.patch.object(lifecycle, "AppGateway", gateway_class) as gateway,
            mock.patch.object(lifecycle, "_inspect_ip_address", return_value=_HOLDER_IP_ADDRESS),
            mock.patch("subprocess.run", side_effect=run_command) as run,
        ):
            browser_steps.attach_mock(prepare_launcher, launcher_function_name)
            browser_steps.attach_mock(start_interop_keeper, "start_interop_keeper")
            self.assertEqual(
                lifecycle._run_supervisor(
                    spec=self.start_spec(
                        rebuild=rebuild,
                        workspace_dependency_set=workspace_dependency_set,
                        app=app,
                        trust=trust,
                    ),
                    completion=completion,
                ),
                status,
            )
        return _RunMocks(
            app=app,
            responds=app.responds,
            context_class=context_class,
            context=context,
            launcher=prepare_launcher.return_value,
            set_up_profile=set_up_profile_mock,
            run=run,
            start_interop_keeper=start_interop_keeper,
            browser_steps=browser_steps,
            build_plan_draft=build_plan_draft,
            gateway_class=gateway,
            start_containers=start_containers_mock,
            start_url_opener=start_url_opener,
            app_chrome_owner_class=app_chrome_owner_class,
        )

    def chrome_starter_of_the_run(self, mocks):
        (starter,) = mocks.app_chrome_owner_class.call_args.args
        return starter

    def test_the_supervisor_on_wsl_starts_the_keeper_of_the_interop_server_before_the_launcher(
        self,
    ):
        mocks = self.run_with_plan(wsl=True)
        self.assertEqual(
            mocks.browser_steps.mock_calls,
            [
                mock.call.start_interop_keeper(),
                mock.call.prepare_wsl_launcher(
                    self.ws,
                    endpoint=ENDPOINT,
                    check_profile_root=BUILTIN_TRUST.check_that_each_workspace_is_apart_from,
                ),
            ],
        )

    def test_the_supervisor_prepares_the_launcher_before_the_containers_start(self):
        self.run_with_plan(wsl=True)
        self.assertTrue(self.launcher_prepared_at_container_start)

    def test_the_plan_of_the_container_has_the_features_of_the_run(self):
        mocks = self.run_with_plan(workspace_dependency_set=CLAUDE_DEPENDENCY_SET)
        arguments = mocks.build_plan_draft.call_args.kwargs
        self.assertIs(arguments["workspace_dependency_set"], CLAUDE_DEPENDENCY_SET)
        self.assertIs(arguments["app"], mocks.app)
        self.assertEqual(arguments["warn"], mocks.context.warn)

    def test_the_image_of_the_container_has_the_layers_of_the_features_of_the_run(self):
        with mock.patch.object(lifecycle, "write_bake_file") as write_bake_file:
            self.run_with_plan(workspace_dependency_set=CLAUDE_DEPENDENCY_SET)
        layers = write_bake_file.call_args.kwargs["image_layers"]
        self.assertEqual([type(layer) for layer in layers], [ClaudeImageLayer, VscodeImageLayer])

    def test_the_plan_of_the_container_selects_the_current_image_of_nginx(self):
        mocks = self.run_with_plan()
        draft = mocks.build_plan_draft.return_value
        self.assertIs(
            draft.finish.call_args.kwargs["select_nginx_image"], nginx_release.select_nginx_image
        )

    def test_the_supervisor_on_linux_starts_no_keeper_of_the_interop_server(self):
        mocks = self.run_with_plan(wsl=False)
        mocks.start_interop_keeper.assert_not_called()

    def test_a_start_serves_the_app_and_cleans_up_after_a_stop_request(self):
        events = []
        forward_registry_class = mock.Mock()
        mocks = self.run_with_plan(events=events, forward_registry_class=forward_registry_class)
        run = mocks.run
        # The cleanup removes the token file, so the token comes from the
        # check that the app responds.
        token = mocks.responds.call_args.kwargs["token"]
        mocks.responds.assert_called_once_with(endpoint=ENDPOINT, token=token)
        mocks.set_up_profile.assert_called_once_with(
            launcher=mocks.launcher, app=mocks.app, token=token
        )
        self.assertEqual(mocks.context_class.call_args.kwargs["gateway_port"], GATEWAY_PORT)
        mocks.app_chrome_owner_class.assert_called_once_with(
            lifecycle.browser.ChromeWithLinkHookStarter(
                launcher=mocks.launcher,
                app=mocks.app,
                all_hooks_work=mock.ANY,
                open_url_in_default_browser=mocks.start_url_opener.return_value,
                warn=mocks.context.warn,
            )
        )
        mocks.context.enter_running.assert_called_once_with(
            app_chrome_owner=mocks.app_chrome_owner_class.return_value,
            forward_registry=forward_registry_class.return_value,
        )
        mocks.start_url_opener.assert_called_once_with(
            before_open=lifecycle._ignore_link, warn=mocks.context.warn
        )
        self.assertEqual(
            events,
            [
                "containers",
                "profile",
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
                ["ps", "-q", "--status", "running", "reserved_network-holder"],
                ["ps", "-q", "--status", "running", "reserved_box"],
                ["down", "--remove-orphans"],
            ],
        )
        for call in compose_calls:
            self.assertEqual(call.kwargs["cwd"], "/")
        self.assertFalse(self.ws.token_path.exists())
        self.assertNotIn("pull", [call.args[0][1] for call in run.call_args_list])
        self.assertEqual(self.record_at_container_start, VSCODE_ONLY_DEPENDENCY_SET.feature_names)
        self.assertFalse(feature_record_path(self.ws).exists())

    def test_a_start_does_not_enter_running_when_the_profile_cannot_get_the_token(self):
        events = []
        with self.assertRaisesRegex(CommandError, "headless chrome failed"):
            self.run_with_plan(events=events, profile_error=CommandError("headless chrome failed"))
        self.assertEqual(events, ["containers", "profile", "stop", ("cleanup returns", True)])

    def run_commands(self, **kwargs):
        return [call.args[0] for call in self.run_with_plan(**kwargs).run.call_args_list]

    def find_build(self, commands, *, tag):
        return next(
            position
            for position, command in enumerate(commands)
            if command[:2] == ["docker", "build"] and tag in command
        )

    def test_the_plan_and_the_start_of_the_containers_get_the_egress_image_of_the_run(self):
        mocks = self.run_with_plan()
        commands = [call.args[0] for call in mocks.run.call_args_list]
        self.assertNotIn("--no-cache", commands[self.find_build(commands, tag="normalbox-egress")])
        draft = mocks.build_plan_draft.return_value
        self.assertEqual(draft.finish.call_args.kwargs["network_holder_image_id"], _EGRESS_IMAGE_ID)
        mocks.start_containers.assert_called_once_with(
            ws=self.ws, plan=draft.finish.return_value, egress_image_id=_EGRESS_IMAGE_ID
        )

    def test_rebuild_builds_the_egress_image_without_the_cache(self):
        commands = self.run_commands(rebuild=True)
        self.assertIn("--no-cache", commands[self.find_build(commands, tag="normalbox-egress")])

    def test_the_builder_gets_the_apparmor_profile_of_the_trust(self):
        self.run_with_plan(
            trust=make_trust(builder_apparmor_profile_name=_BUILDER_APPARMOR_PROFILE_NAME)
        )
        self.assertEqual(
            self.builder.build_image.call_args.kwargs["apparmor_profile_name"],
            _BUILDER_APPARMOR_PROFILE_NAME,
        )

    def test_the_containers_start_after_the_build_of_the_images_of_the_workspace(self):
        events = []
        self.builder.build_image.side_effect = lambda ws, **kwargs: events.append("images")
        self.run_with_plan(events=events)
        self.assertEqual(events[:2], ["images", "containers"])

    def test_a_run_builds_the_sidecar_image_before_the_containers_start(self):
        events = []
        mocks = self.run_with_plan(relays_callbacks=True, events=events)
        self.assertEqual(events[:2], ["sidecar image", "containers"])
        commands = [call.args[0] for call in mocks.run.call_args_list]
        self.assertNotIn("--no-cache", commands[self.find_build(commands, tag="normalbox-sidecar")])

    def test_rebuild_builds_the_sidecar_image_without_the_cache(self):
        commands = self.run_commands(relays_callbacks=True, rebuild=True)
        self.assertIn("--no-cache", commands[self.find_build(commands, tag="normalbox-sidecar")])

    def test_a_run_without_callback_sites_builds_no_sidecar_image(self):
        commands = self.run_commands()
        self.assertFalse(any("normalbox-sidecar" in command for command in commands))

    def test_a_run_relays_the_callbacks_of_the_links(self):
        callback_registry_class = mock.Mock()
        mocks = self.run_with_plan(
            relays_callbacks=True, callback_registry_class=callback_registry_class
        )
        registry = callback_registry_class.return_value
        callback_registry_class.assert_called_once_with(
            origins=_CALLBACK_ORIGINS,
            image=_SIDECAR_IMAGE_ID,
            project="normalbox-my-ws",
            open_box=mock.ANY,
            warn=mocks.context.warn,
        )
        mocks.start_url_opener.assert_called_once_with(
            before_open=registry.start_relay_for, warn=mocks.context.warn
        )
        registry.close.assert_called_once_with()

    def test_a_start_closes_the_forwards_the_relays_and_the_gateway_before_the_cleanup(self):
        events = []
        gateway_class = mock.Mock()
        gateway_class.return_value.close.side_effect = lambda: events.append("close gateway")
        callback_registry_class = mock.Mock()
        callback_registry_class.return_value.close.side_effect = lambda: events.append(
            "close relays"
        )
        forward_registry_class = mock.Mock()
        forward_registry_class.return_value.close.side_effect = lambda: events.append(
            "close forwards"
        )

        def cleanup(*args, **kwargs):
            events.append("cleanup")
            return True

        with mock.patch.object(lifecycle, "_cleanup", side_effect=cleanup):
            self.run_with_plan(
                relays_callbacks=True,
                callback_registry_class=callback_registry_class,
                forward_registry_class=forward_registry_class,
                gateway_class=gateway_class,
                events=events,
            )
        self.assertEqual(
            events[-6:],
            [
                "stop",
                "close forwards",
                "close relays",
                "close gateway",
                "cleanup",
                ("cleanup returns", True),
            ],
        )

    def test_the_gateway_connects_the_app_to_the_box_before_the_wait_for_the_app(self):
        events = []
        gateway_class = mock.Mock()
        gateway_class.side_effect = lambda **kwargs: (
            events.append("gateway") or gateway_class.return_value
        )
        app = mock_app(responds=True)
        app.responds.side_effect = lambda **kwargs: events.append("responds") or True
        self.run_with_plan(gateway_class=gateway_class, events=events, app=app)
        self.assertEqual(events[:3], ["containers", "gateway", "responds"])
        arguments = gateway_class.call_args.kwargs
        self.assertEqual(
            (arguments["endpoint"], arguments["box_app_socket_address"]),
            (ENDPOINT, (str(_HOLDER_IP_ADDRESS), 8000)),
        )

    def test_the_gateway_waits_for_the_hooks_of_the_windows_of_the_run(self):
        gateway_class = mock.Mock()
        mocks = self.run_with_plan(gateway_class=gateway_class)
        self.assertIs(
            gateway_class.call_args.kwargs["relay_condition"],
            self.chrome_starter_of_the_run(mocks).all_hooks_work,
        )

    def test_a_run_reports_a_gateway_that_cannot_listen(self):
        gateway_class = mock.Mock(
            side_effect=CommandError("cannot listen on http://127.0.0.1:47100")
        )
        with self.assertRaisesRegex(CommandError, "cannot listen on http://127.0.0.1:47100"):
            self.run_with_plan(gateway_class=gateway_class)

    def test_a_run_reports_a_gateway_that_cannot_close(self):
        gateway_class = mock.Mock()
        gateway_class.return_value.close.side_effect = OSError("close failed")
        self.run_with_plan(gateway_class=gateway_class, status=1)
        self.assertIn("cannot close the app gateway: close failed", self.stderr.getvalue())
        self.assertTrue(feature_record_path(self.ws).exists())

    def make_worker(self, *, name, events, start_error=None, stop_error=None):
        test = self

        class _RecordingWorker(Worker):
            def __enter__(self):
                root = test.ws.runtime_dir / "features"
                for directory in (root, root / "fake"):
                    test.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
                events.append(f"start {name}")
                if start_error is not None:
                    raise start_error

            def __exit__(self, *exception_details):
                events.append(f"stop {name}")
                if stop_error is not None:
                    raise stop_error

        return _RecordingWorker()

    def test_the_workers_run_from_before_the_containers_until_after_the_cleanup(self):
        events = []
        workers = (
            self.make_worker(name="a", events=events),
            self.make_worker(name="b", events=events),
        )

        def cleanup(*args, **kwargs):
            events.append("cleanup")
            return True

        with mock.patch.object(lifecycle, "_cleanup", side_effect=cleanup):
            self.run_with_plan(workers=workers, events=events)
        self.assertEqual(events[:3], ["start a", "start b", "containers"])
        self.assertEqual(events[-4:], ["cleanup", "stop b", "stop a", ("cleanup returns", True)])

    def run_with_recorded_cleanup_parts(self, *, events, parts_succeed=True, **kwargs):
        def cleanup(ws):
            events.append("cleanup")
            return True

        def run_cleanup_parts(ws, *, features):
            self.assertEqual(features, VSCODE_ONLY_DEPENDENCY_SET.global_scoped_features)
            events.append("cleanup parts")
            return parts_succeed

        with (
            mock.patch.object(lifecycle, "_cleanup", side_effect=cleanup),
            mock.patch.object(lifecycle, "_run_cleanup_parts", side_effect=run_cleanup_parts),
        ):
            self.run_with_plan(events=events, **kwargs)

    def test_the_cleanup_parts_run_after_the_workers_stop(self):
        events = []
        workers = (self.make_worker(name="a", events=events),)
        self.run_with_recorded_cleanup_parts(events=events, workers=workers)
        self.assertEqual(
            events[-4:], ["cleanup", "stop a", "cleanup parts", ("cleanup returns", True)]
        )
        self.assertFalse(feature_record_path(self.ws).exists())

    def test_the_cleanup_parts_run_after_a_worker_that_cannot_stop(self):
        events = []
        workers = (self.make_worker(name="a", events=events, stop_error=OSError("stop failed")),)
        self.run_with_recorded_cleanup_parts(events=events, workers=workers, status=1)
        self.assertEqual(events[-3:], ["stop a", "cleanup parts", ("cleanup returns", False)])
        self.assertTrue(feature_record_path(self.ws).exists())

    def test_a_run_keeps_the_record_when_a_cleanup_part_fails(self):
        events = []
        self.run_with_recorded_cleanup_parts(events=events, parts_succeed=False, status=1)
        self.assertEqual(events[-1], ("cleanup returns", False))
        self.assertTrue(feature_record_path(self.ws).exists())

    def test_a_worker_that_cannot_start_ends_the_run_before_the_containers_start(self):
        events = []
        workers = (
            self.make_worker(name="a", events=events),
            self.make_worker(name="b", events=events, start_error=CommandError("cannot listen")),
        )
        with self.assertRaisesRegex(CommandError, "cannot listen"):
            self.run_with_plan(workers=workers, events=events)
        self.assertEqual(
            events, ["start a", "start b", "stop", "stop a", ("cleanup returns", True)]
        )

    def test_a_run_reports_a_worker_that_cannot_stop(self):
        events = []
        workers = (
            self.make_worker(name="a", events=events),
            self.make_worker(name="b", events=events, stop_error=OSError("stop failed")),
        )
        self.run_with_plan(workers=workers, events=events, status=1)
        self.assertIn(
            "cannot stop the workers of the features: stop failed",
            self.stderr.getvalue(),
        )
        self.assertEqual(events[-3:], ["stop b", "stop a", ("cleanup returns", False)])
        self.assertTrue(feature_record_path(self.ws).exists())

    def test_the_gateway_connects_to_the_address_of_the_network_holder(self):
        with (
            mock.patch("subprocess.run", return_value=completed(stdout="holder-id\n")) as run,
            mock.patch.object(
                lifecycle, "_inspect_ip_address", return_value=_HOLDER_IP_ADDRESS
            ) as inspect_ip_address,
            mock.patch.object(lifecycle, "AppGateway") as gateway_class,
        ):
            all_hooks_work = EventConjunction()
            gateway = lifecycle._start_gateway(
                ws=self.ws, endpoint=ENDPOINT, all_hooks_work=all_hooks_work, warn=mock.Mock()
            )
        self.assertIs(gateway, gateway_class.return_value)
        arguments = gateway_class.call_args.kwargs
        self.assertEqual(arguments["endpoint"], ENDPOINT)
        self.assertIs(arguments["relay_condition"], all_hooks_work)
        self.assertEqual(
            arguments["relay_error_explanation"],
            "A Chrome of the workspace runs without a working link hook. The possible causes are"
            " the following: Chrome has not yet accepted the commands of the link hook, the"
            " policy RemoteDebuggingAllowed of Chrome is false, or the link hook stopped.",
        )
        self.assertEqual(
            run.call_args.args[0][4:],
            ["ps", "-q", "--status", "running", "reserved_network-holder"],
        )
        inspect_ip_address.assert_called_once_with("holder-id")

    def test_the_address_of_a_container_comes_from_its_network(self):
        networks = {"normalbox-my-ws_default": {"IPAddress": "172.18.0.2", "Gateway": "172.18.0.1"}}
        result = completed(stdout=json.dumps(networks) + "\n")
        with mock.patch("subprocess.run", return_value=result) as run:
            self.assertEqual(lifecycle._inspect_ip_address("holder-id"), _HOLDER_IP_ADDRESS)
        self.assertEqual(
            run.call_args.args[0],
            [
                "docker",
                "inspect",
                "--format",
                "{{json .NetworkSettings.Networks}}",
                "--",
                "holder-id",
            ],
        )

    def test_reports_a_container_without_1_address(self):
        cases = {
            "no network": {},
            "2 networks": {"a": {"IPAddress": "172.18.0.2"}, "b": {"IPAddress": "172.19.0.2"}},
            "no address": {"a": {"IPAddress": ""}},
            "no address field": {"a": {}},
        }
        for label, networks in cases.items():
            with (
                self.subTest(label),
                mock.patch("subprocess.run", return_value=completed(stdout=json.dumps(networks))),
                self.assertRaisesRegex(
                    CommandError, "^Docker did not give 1 address of the container holder-id: "
                ),
            ):
                lifecycle._inspect_ip_address("holder-id")

    def start_containers(
        self, *, credential_proxy_config, run, restrict_box_egress, writable_bind_sources=()
    ):
        with (
            mock.patch.object(lifecycle, "write_plan", return_value=Path("/run/compose.json")),
            mock.patch("subprocess.run", run),
            mock.patch.object(lifecycle.egress, "restrict_box_egress", restrict_box_egress),
        ):
            lifecycle._start_containers(
                ws=self.ws,
                plan=mock.Mock(
                    credential_proxy_config=credential_proxy_config,
                    writable_bind_sources=writable_bind_sources,
                ),
                egress_image_id=_EGRESS_IMAGE_ID,
            )

    def test_no_container_starts_when_another_user_can_reach_a_path_that_the_box_writes(self):
        run = mock.Mock()
        sources = (Path("/home/user/ws"), Path("/run/dockerbot/ws"))
        refusal = CommandError("another user of the host can reach '/run/dockerbot/ws'")
        with (
            mock.patch.object(
                lifecycle, "check_writable_bind_source", side_effect=[None, refusal]
            ) as check,
            self.assertRaises(CommandError) as raised,
        ):
            self.start_containers(
                credential_proxy_config=None,
                run=run,
                restrict_box_egress=mock.Mock(),
                writable_bind_sources=sources,
            )
        self.assertIs(raised.exception, refusal)
        self.assertEqual([call.args[0] for call in check.call_args_list], list(sources))
        run.assert_not_called()

    def test_the_box_starts_after_the_egress_limits_are_in_its_network_namespace(self):
        run = mock.Mock(side_effect=[completed(), completed(stdout="holder-id\n"), completed()])
        command_counts_at_the_limits = []
        restrict_box_egress = mock.Mock(
            side_effect=lambda **kwargs: command_counts_at_the_limits.append(run.call_count)
        )
        self.start_containers(
            credential_proxy_config=None, run=run, restrict_box_egress=restrict_box_egress
        )
        up_arguments = ["-f", "/run/compose.json", "up", "-d", "--remove-orphans"]
        self.assertEqual(
            [call.args[0][4:] for call in run.call_args_list],
            [
                [*up_arguments, "reserved_network-holder"],
                ["ps", "-q", "--status", "running", "reserved_network-holder"],
                up_arguments,
            ],
        )
        self.assertEqual(command_counts_at_the_limits, [2])
        restrict_box_egress.assert_called_once_with(
            container="holder-id",
            image=_EGRESS_IMAGE_ID,
            allowed_addresses=[],
            timeout_in_seconds=30,
        )

    def test_the_egress_limits_allow_the_address_of_the_credential_proxy(self):
        networks = {"normalbox-my-ws_default": {"IPAddress": "172.18.0.3"}}
        run = mock.Mock(
            side_effect=[
                completed(),
                completed(stdout="credential-proxy-id\n"),
                completed(stdout=json.dumps(networks)),
                completed(stdout="holder-id\n"),
                completed(),
            ]
        )
        restrict_box_egress = mock.Mock()
        self.start_containers(
            credential_proxy_config="server {}", run=run, restrict_box_egress=restrict_box_egress
        )
        self.assertEqual(
            run.call_args_list[0].args[0][4:],
            [
                "-f",
                "/run/compose.json",
                "up",
                "-d",
                "--remove-orphans",
                "reserved_network-holder",
                "reserved_credential-proxy",
            ],
        )
        self.assertEqual(
            restrict_box_egress.call_args.kwargs["allowed_addresses"],
            [ipaddress.ip_address("172.18.0.3")],
        )

    def test_the_box_does_not_start_when_the_egress_limits_cannot_be_loaded(self):
        run = mock.Mock(side_effect=[completed(), completed(stdout="holder-id\n")])
        restrict_box_egress = mock.Mock(side_effect=CommandError("nft failed"))
        with self.assertRaisesRegex(CommandError, "^nft failed$"):
            self.start_containers(
                credential_proxy_config=None, run=run, restrict_box_egress=restrict_box_egress
            )
        self.assertEqual(run.call_count, 2)

    def test_the_box_does_not_start_when_the_network_holder_does_not_run(self):
        run = mock.Mock(side_effect=[completed(), completed()])
        restrict_box_egress = mock.Mock()
        with self.assertRaisesRegex(CommandError, "^the network holder does not run$"):
            self.start_containers(
                credential_proxy_config=None, run=run, restrict_box_egress=restrict_box_egress
            )
        restrict_box_egress.assert_not_called()
        self.assertEqual(run.call_count, 2)

    def test_the_box_does_not_start_when_the_credential_proxy_does_not_run(self):
        run = mock.Mock(side_effect=[completed(), completed()])
        restrict_box_egress = mock.Mock()
        with self.assertRaisesRegex(CommandError, "^the credential proxy does not run$"):
            self.start_containers(
                credential_proxy_config="server {}",
                run=run,
                restrict_box_egress=restrict_box_egress,
            )
        restrict_box_egress.assert_not_called()
        self.assertEqual(run.call_count, 2)

    def test_the_builder_gets_the_egress_limits_of_a_builder(self):
        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        self.build_images(rebuild=False)
        restrict_builder_egress = self.builder.build_image.call_args.kwargs["restrict_egress"]
        with mock.patch.object(lifecycle.egress, "restrict_builder_egress") as restrict_egress:
            restrict_builder_egress("builder-container")
        restrict_egress.assert_called_once_with(
            container="builder-container",
            image=_EGRESS_IMAGE_ID,
            timeout_in_seconds=30,
        )

    def test_a_run_reports_forwards_that_cannot_close(self):
        forward_registry_class = mock.Mock()
        forward_registry_class.return_value.close.side_effect = CommandError("docker rm failed")
        mocks = self.run_with_plan(forward_registry_class=forward_registry_class, status=1)
        self.assertIn("cannot close the forwards: docker rm failed", self.stderr.getvalue())
        self.assertIn(
            ["down", "--remove-orphans"], [call.args[0][4:] for call in mocks.run.call_args_list]
        )
        self.assertTrue(feature_record_path(self.ws).exists())

    def test_the_forwards_build_the_sidecar_image_when_they_first_need_it(self):
        forward_registry_class = mock.Mock()
        mocks = self.run_with_plan(forward_registry_class=forward_registry_class, rebuild=True)
        registry_arguments = forward_registry_class.call_args.kwargs
        self.assertEqual(registry_arguments["project"], "normalbox-my-ws")
        self.assertEqual(registry_arguments["warn"], mocks.context.warn)
        commands = []

        def run_command(command, **_options):
            commands.append(command)
            Path(command[command.index("--iidfile") + 1]).write_text(_SIDECAR_IMAGE_ID)
            return completed()

        provide_image = registry_arguments["provide_image"]
        with mock.patch("subprocess.run", side_effect=run_command):
            self.assertEqual(provide_image(), _SIDECAR_IMAGE_ID)
            self.assertEqual(provide_image(), _SIDECAR_IMAGE_ID)
        self.assertEqual(len(commands), 1)
        self.assertIn("--no-cache", commands[0])

    def test_the_forwards_use_the_sidecar_image_of_the_callbacks(self):
        forward_registry_class = mock.Mock()
        self.run_with_plan(relays_callbacks=True, forward_registry_class=forward_registry_class)
        with mock.patch("subprocess.run") as run:
            provided_image_id = forward_registry_class.call_args.kwargs["provide_image"]()
        self.assertEqual(provided_image_id, _SIDECAR_IMAGE_ID)
        run.assert_not_called()

    def test_the_forwards_find_the_running_box(self):
        forward_registry_class = mock.Mock()
        self.run_with_plan(forward_registry_class=forward_registry_class)
        find_box = forward_registry_class.call_args.kwargs["find_box_id"]
        with mock.patch("subprocess.run", return_value=completed(stdout="box-id\n")) as run:
            self.assertEqual(find_box(), "box-id")
        self.assertEqual(
            run.call_args.args[0][4:], ["ps", "-q", "--status", "running", "reserved_box"]
        )
        with (
            mock.patch("subprocess.run", return_value=completed(stdout="\n")),
            self.assertRaisesRegex(CommandError, "the box does not run"),
        ):
            find_box()

    def test_a_run_reports_relays_that_cannot_close(self):
        callback_registry_class = mock.Mock()
        callback_registry_class.return_value.close.side_effect = OSError("a failed close")
        mocks = self.run_with_plan(
            relays_callbacks=True, callback_registry_class=callback_registry_class, status=1
        )
        self.assertIn(
            "cannot close the relays of the callbacks: a failed close", self.stderr.getvalue()
        )
        self.assertIn(
            ["down", "--remove-orphans"], [call.args[0][4:] for call in mocks.run.call_args_list]
        )

    def test_the_relays_open_the_main_process_of_the_running_box(self):
        callback_registry_class = mock.Mock()
        self.run_with_plan(relays_callbacks=True, callback_registry_class=callback_registry_class)
        open_box = callback_registry_class.call_args.kwargs["open_box"]
        with (
            mock.patch("subprocess.run", return_value=completed(stdout="box-id\n")) as run,
            mock.patch.object(lifecycle.BoxProcess, "open") as open_process,
        ):
            self.assertIs(open_box(), open_process.return_value)
        self.assertEqual(
            run.call_args.args[0][4:], ["ps", "-q", "--status", "running", "reserved_box"]
        )
        open_process.assert_called_once_with("box-id", timeout_in_seconds=mock.ANY)

    def test_the_relays_do_not_open_a_box_that_does_not_run(self):
        with (
            mock.patch("subprocess.run", return_value=completed(stdout="\n")),
            mock.patch.object(lifecycle.BoxProcess, "open") as open_process,
            self.assertRaisesRegex(CommandError, "the box does not run"),
        ):
            lifecycle._open_box_process(self.ws)
        open_process.assert_not_called()

    def test_cleanup_runs_the_stop_script(self):
        results = [completed(stdout="box-id\n"), completed(), completed(stdout=""), completed()]
        with mock.patch("subprocess.run", side_effect=results) as run:
            self.assertTrue(lifecycle._cleanup(self.ws))
        commands = [call.args[0] for call in run.call_args_list]
        compose_cwds = {
            call.kwargs.get("cwd") for call in run.call_args_list if call.args[0][1] == "compose"
        }
        self.assertEqual(compose_cwds, {"/"})
        self.assertEqual(commands[1][4:6], ["exec", "-T"])
        self.assertIn("/workspaces/my-ws/.normalbox/stop.sh", commands[1])
        # The output of the stop script is not shown.
        self.assertEqual(run.call_args_list[1].kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(run.call_args_list[1].kwargs["stderr"], subprocess.PIPE)
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertEqual(commands[3][-2:], ["down", "--remove-orphans"])

    def test_cleanup_skips_stop_script_when_the_box_is_not_running(self):
        results = [completed(stdout=""), completed(stdout=""), completed()]
        with mock.patch("subprocess.run", side_effect=results) as run:
            self.assertTrue(lifecycle._cleanup(self.ws))
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[1][:2], ["docker", "ps"])
        self.assertEqual(commands[2][-2:], ["down", "--remove-orphans"])

    def test_cleanup_warns_when_stop_script_fails(self):
        results = [
            completed(stdout="box-id\n"),
            completed(returncode=3),
            completed(stdout="the output of the script\n"),
            completed(),
            completed(),
        ]
        with mock.patch("subprocess.run", side_effect=results):
            lifecycle._cleanup(self.ws)
        box_log = self.ws.state_dir / "box.log"
        self.assertRegex(
            self.stderr.getvalue(),
            r"cannot run stop\.sh: .*stop\.sh .* failed with status 3: ''\. The log of the box"
            rf" is in {re.escape(repr(str(box_log)))}\n",
        )
        self.assertEqual(box_log.read_text(), "the output of the script\n")

    def test_cleanup_warns_when_stop_script_does_not_finish(self):
        results = [
            completed(stdout="box-id\n"),
            subprocess.TimeoutExpired(cmd="docker", timeout=120),
            completed(returncode=1, stderr="no daemon"),
            completed(),
            completed(),
        ]
        with mock.patch("subprocess.run", side_effect=results):
            lifecycle._cleanup(self.ws)
        self.assertRegex(
            self.stderr.getvalue(),
            r"stop\.sh .* did not finish in 120 seconds\. The log of the box cannot be saved: "
            r".* failed with status 1: 'no daemon'\n",
        )

    def test_cleanup_removes_the_sidecars_before_the_box(self):
        results = [completed(stdout=""), completed(stdout="s1\ns2\n"), completed(), completed()]
        with mock.patch("subprocess.run", side_effect=results) as run:
            self.assertTrue(lifecycle._cleanup(self.ws))
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(
            commands[1],
            [
                "docker",
                "ps",
                "-a",
                "-q",
                "--filter",
                "label=world.flokart.normalbox.project=normalbox-my-ws",
            ],
        )
        self.assertEqual(commands[2], ["docker", "rm", "-f", "--", "s1", "s2"])
        self.assertEqual(commands[3][-2:], ["down", "--remove-orphans"])

    def test_the_record_of_the_features_is_removed_after_the_containers(self):
        write_feature_record(ws=self.ws, names=["vscode"])
        record_exists = []

        def run(command, **kwargs):
            record_exists.append(feature_record_path(self.ws).exists())
            return completed()

        with mock.patch("subprocess.run", side_effect=run) as run_mock:
            self.assertEqual(
                lifecycle._down_locked(self.ws, trust=BUILTIN_TRUST),
                lifecycle.exit_statuses.SUCCESS,
            )
        self.assertEqual(run_mock.call_args.args[0][-2:], ["down", "--remove-orphans"])
        self.assertTrue(record_exists[-1])
        self.assertFalse(feature_record_path(self.ws).exists())

    def test_the_record_of_the_features_stays_when_a_step_of_the_cleanup_fails(self):
        write_feature_record(ws=self.ws, names=["vscode", "dind"])
        with mock.patch("subprocess.run", return_value=completed(returncode=1)):
            self.assertEqual(
                lifecycle._down_locked(self.ws, trust=BUILTIN_TRUST),
                lifecycle.exit_statuses.FAILURE,
            )
        self.assertEqual(read_feature_record(self.ws), frozenset({"vscode", "dind"}))

    def down_with_recorded_steps(self, *, parts_succeed):
        """Stops the workspace without a supervisor, and returns the status and the steps."""
        write_feature_record(ws=self.ws, names=["dind", "vscode"])
        steps = []

        def cleanup(ws):
            steps.append("cleanup")
            return True

        def run_cleanup_parts(ws, *, features):
            steps.append("cleanup parts")
            return parts_succeed

        with (
            mock.patch.object(lifecycle, "_cleanup", side_effect=cleanup),
            mock.patch.object(lifecycle, "_run_cleanup_parts", side_effect=run_cleanup_parts),
        ):
            status = lifecycle._down_locked(self.ws, trust=BUILTIN_TRUST)
        return status, steps

    def test_a_stop_runs_the_cleanup_parts_after_the_cleanup(self):
        status, steps = self.down_with_recorded_steps(parts_succeed=True)
        self.assertEqual(status, lifecycle.exit_statuses.SUCCESS)
        self.assertEqual(steps, ["cleanup", "cleanup parts"])
        self.assertFalse(feature_record_path(self.ws).exists())

    def test_a_stop_fails_and_keeps_the_record_when_a_cleanup_part_fails(self):
        status, _ = self.down_with_recorded_steps(parts_succeed=False)
        self.assertEqual(status, lifecycle.exit_statuses.FAILURE)
        self.assertEqual(read_feature_record(self.ws), frozenset({"dind", "vscode"}))

    def test_a_record_with_a_feature_that_the_registry_lacks_cleans_up_the_others(self):
        write_feature_record(ws=self.ws, names=["dind", "gpu", "vscode"])
        with (
            mock.patch("subprocess.run", return_value=completed()),
            mock.patch.object(
                lifecycle, "_run_cleanup_parts", return_value=True
            ) as run_cleanup_parts,
        ):
            self.assertEqual(
                lifecycle._down_locked(self.ws, trust=BUILTIN_TRUST),
                lifecycle.exit_statuses.FAILURE,
            )
        run_cleanup_parts.assert_called_once_with(
            self.ws,
            features=(
                BUILTIN_TRUST.global_scoped_feature_registry["dind"],
                BUILTIN_TRUST.global_scoped_feature_registry["vscode"],
            ),
        )
        self.assertIn(
            "the host tools do not have the features that the run used: gpu",
            self.stderr.getvalue(),
        )
        self.assertEqual(read_feature_record(self.ws), frozenset({"dind", "gpu", "vscode"}))

    def test_a_stop_cleans_up_with_the_configurations_of_trust_yaml(self):
        write_feature_record(ws=self.ws, names=["dind", "vscode"])
        trust = parse_trust(
            yaml_document({"configurations": {"dind": dind_config(Path("/run/dockerbot"))}}),
            unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        )
        with (
            mock.patch("subprocess.run", return_value=completed()),
            mock.patch.object(
                lifecycle, "_run_cleanup_parts", return_value=True
            ) as run_cleanup_parts,
        ):
            lifecycle._down_locked(self.ws, trust=trust)
        dind, _ = run_cleanup_parts.call_args.kwargs["features"]
        self.assertEqual(
            dind.configuration,
            DindGlobalConfiguration(root=Path("/run/dockerbot"), command=DIND_COMMAND),
        )

    def test_cleanup_removes_the_box_when_the_sidecars_cannot_be_listed(self):
        results = [
            completed(stdout=""),
            completed(returncode=1, stderr="cannot connect"),
            completed(),
        ]
        with mock.patch("subprocess.run", side_effect=results) as run:
            self.assertFalse(lifecycle._cleanup(self.ws))
        self.assertEqual(run.call_args.args[0][-2:], ["down", "--remove-orphans"])
        self.assertIn("cannot remove the sidecars: 'docker ps", self.stderr.getvalue())

    def test_a_leftover_sidecar_is_found(self):
        results = [completed(stdout=""), completed(stdout="s1\n")]
        with mock.patch("subprocess.run", side_effect=results):
            self.assertEqual(lifecycle.find_leftover(self.ws), "a run left sidecars")

    def test_a_record_of_the_features_is_a_leftover(self):
        write_feature_record(ws=self.ws, names=["vscode", "dind"])
        with mock.patch("subprocess.run", return_value=completed(stdout="")):
            self.assertEqual(lifecycle.find_leftover(self.ws), "a cleanup of a run did not finish")

    def test_a_leftover_is_reported_when_the_sidecars_cannot_be_listed(self):
        results = [completed(stdout=""), completed(returncode=1, stderr="cannot connect")]
        with mock.patch("subprocess.run", side_effect=results):
            self.assertRegex(
                lifecycle.find_leftover(self.ws),
                r"^the sidecars cannot be listed: 'docker ps .*cannot connect",
            )

    def test_a_failed_start_cleans_up_through_the_context(self):
        events = []
        with (
            mock.patch.object(lifecycle, "SupervisorContext", _context_class(events=events)),
            mock.patch.object(lifecycle, "build_plan_draft", side_effect=CommandError("bad plan")),
            mock.patch.object(lifecycle, "_cleanup", return_value=True) as cleanup,
            self.assertRaisesRegex(CommandError, "bad plan"),
        ):
            self.run_supervisor()
        cleanup.assert_called_once()
        self.assertEqual(events[-1], ("cleanup returns", True))

    def test_a_start_without_a_socket_cleans_up(self):
        with (
            mock.patch.object(
                lifecycle, "SupervisorContext", side_effect=CommandError("cannot listen")
            ),
            mock.patch.object(lifecycle, "_cleanup", return_value=True) as cleanup,
            self.assertRaisesRegex(CommandError, "cannot listen"),
        ):
            self.run_supervisor()
        cleanup.assert_called_once()

    def test_an_interrupted_start_cleans_up(self):
        with (
            mock.patch.object(lifecycle, "SupervisorContext", _context_class()),
            mock.patch.object(lifecycle, "build_plan_draft", side_effect=KeyboardInterrupt),
            mock.patch.object(lifecycle, "_cleanup", return_value=True) as cleanup,
        ):
            self.assertEqual(self.run_supervisor(), 130)
        cleanup.assert_called_once()
        self.assertIn("normalbox: stopping", self.stderr.getvalue())

    def test_the_base_image_is_built_from_a_copy(self):
        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        builds = []

        def build_image(ws, *, bake_file, **kwargs):
            base = json.loads(bake_file.path.read_text())["target"]["base"]
            dockerfile = Path(base["dockerfile"])
            builds.append((Path(base["context"]), dockerfile, dockerfile.read_text()))

        self.builder.build_image.side_effect = build_image
        self.build_images(rebuild=False)
        ((context_dir, dockerfile, text),) = builds
        self.assertEqual(context_dir.parent, self.ws.runtime_dir)
        self.assertEqual(dockerfile, context_dir / "Dockerfile")
        self.assertEqual(text, "FROM scratch\n")
        self.assertFalse(context_dir.exists())

    def test_the_labels_of_the_image_are_checked_after_the_build(self):
        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        events = []
        self.builder.build_image.side_effect = lambda ws, **kwargs: events.append("build")
        self.image_labels.permit_only_oci_labels.side_effect = lambda ws, **kwargs: events.append(
            "labels"
        )
        self.build_images(rebuild=False)
        self.assertEqual(events, ["build", "labels"])
        self.image_labels.permit_only_oci_labels.assert_called_once_with(
            self.ws, timeout_in_seconds=lifecycle._SHORT_COMMAND_TIMEOUT_IN_SECONDS
        )

    def test_build_requires_a_dockerfile(self):
        with self.assertRaisesRegex(CommandError, r"\.normalbox/Dockerfile' does not exist"):
            self.build_images(rebuild=False)
        self.builder.build_image.assert_not_called()

    def test_build_starts_no_build_when_a_layer_cannot_give_its_build_args(self):
        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        write_bake_file = mock.MagicMock()
        write_bake_file.return_value.__enter__.side_effect = CommandError("no release")
        with (
            mock.patch.object(lifecycle, "write_bake_file", write_bake_file),
            self.assertRaisesRegex(CommandError, "no release"),
        ):
            self.build_images(rebuild=False)
        self.builder.build_image.assert_not_called()
        self.assertEqual(self.build_config_dirs, [])

    def test_build_refuses_a_linked_normalbox_dir(self):
        (self.root / ".normalbox" / "config.yaml").unlink()
        (self.root / ".normalbox").rmdir()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "Dockerfile").write_text("FROM scratch\n")
        (self.root / ".normalbox").symlink_to(outside)
        with self.assertRaisesRegex(CommandError, "must be a directory and not a symbolic link"):
            self.build_images(rebuild=False)
        self.builder.build_image.assert_not_called()

    def test_the_build_gets_the_environment_of_the_builds(self):
        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        config_dirs_during_the_build = []
        self.builder.build_image.side_effect = lambda ws, **kwargs: (
            config_dirs_during_the_build.append(self.build_config_dirs[0].is_dir())
        )
        self.build_images(rebuild=False)
        self.assertEqual(self.builder.build_image.call_args.args, (self.ws,))
        self.assertEqual(
            self.builder.build_image.call_args.kwargs["environment"], _BUILD_ENVIRONMENT
        )
        (config_dir,) = self.build_config_dirs
        self.assertEqual(config_dir.parent, self.ws.runtime_dir)
        self.assertEqual(config_dirs_during_the_build, [True])
        self.assertFalse(config_dir.exists())

    def test_the_build_runs_on_the_builder_image_that_the_pull_returns(self):
        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        self.builder.pull_builder_image.return_value = "pulled-image-id"
        self.build_images(rebuild=False)
        self.builder.pull_builder_image.assert_called_once_with(environment=_BUILD_ENVIRONMENT)
        self.assertEqual(
            self.builder.build_image.call_args.kwargs["builder_image"], "pulled-image-id"
        )

    def test_only_a_rebuild_discards_the_state_of_the_builder(self):
        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        for rebuild in (False, True):
            with self.subTest(rebuild=rebuild):
                self.build_images(rebuild=rebuild)
                self.assertIs(self.builder.build_image.call_args.kwargs["discard_state"], rebuild)

    def test_cleanup_removes_the_builder_with_the_environment_of_the_builds(self):
        config_dirs_during_the_removal = []
        self.builder.remove_builder.side_effect = lambda ws, **kwargs: (
            config_dirs_during_the_removal.append(self.build_config_dirs[0].is_dir())
        )
        with mock.patch("subprocess.run", return_value=completed()):
            self.assertTrue(lifecycle._cleanup(self.ws))
        self.assertEqual(self.builder.remove_builder.call_args.args, (self.ws,))
        self.assertEqual(
            self.builder.remove_builder.call_args.kwargs["environment"], _BUILD_ENVIRONMENT
        )
        (config_dir,) = self.build_config_dirs
        self.assertEqual(config_dir.parent, self.ws.runtime_dir)
        self.assertEqual(config_dirs_during_the_removal, [True])
        self.assertFalse(config_dir.exists())

    def test_cleanup_removes_the_containers_when_the_builder_cannot_be_removed(self):
        self.builder.remove_builder.side_effect = CommandError("docker buildx rm failed")
        with mock.patch("subprocess.run", return_value=completed()) as run:
            self.assertFalse(lifecycle._cleanup(self.ws))
        self.assertEqual(run.call_args.args[0][-2:], ["down", "--remove-orphans"])
        self.assertIn("cannot remove the builder: docker buildx rm failed", self.stderr.getvalue())

    def make_gateway_that_reaches_the_app(self):
        gateway = mock.Mock(endpoint=ENDPOINT)
        gateway.find_app_connect_error.return_value = None
        return gateway

    def test_wait_ready_saves_the_log_of_a_stopped_box(self):
        results = [completed(stdout=""), completed(stdout="box failed\n")]
        log = self.ws.state_dir / "box.log"
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaisesRegex(
                CommandError, f"the container stopped. See its log in {str(log)!r}"
            ),
        ):
            lifecycle._wait_ready(
                ws=self.ws,
                app=mock_app(responds=False),
                token="t",
                gateway=self.make_gateway_that_reaches_the_app(),
            )
        self.assertEqual(run.call_args.args[0][4:], ["logs", "--no-color", "reserved_box"])
        self.assertEqual(run.call_args.kwargs["errors"], "replace")
        self.assertTrue(run.call_args.kwargs["start_new_session"])
        self.assertEqual(log.read_text(), "box failed\n")
        self.assertEqual(os.stat(log).st_mode & 0o777, 0o600)

    def test_wait_ready_reports_a_log_that_cannot_be_written(self):
        results = [completed(stdout=""), completed(stdout="box failed\n")]
        self.ws.state_dir.parent.mkdir(parents=True)
        self.ws.state_dir.write_text("not a directory")
        with (
            mock.patch("subprocess.run", side_effect=results),
            self.assertRaisesRegex(CommandError, "Its log cannot be saved: cannot write"),
        ):
            lifecycle._wait_ready(
                ws=self.ws,
                app=mock_app(responds=False),
                token="t",
                gateway=self.make_gateway_that_reaches_the_app(),
            )

    def test_wait_ready_reports_a_log_that_cannot_be_saved(self):
        results = [completed(stdout=""), completed(returncode=1, stderr="no such service")]
        with (
            mock.patch("subprocess.run", side_effect=results),
            self.assertRaisesRegex(CommandError, "Its log cannot be saved: .*no such service"),
        ):
            lifecycle._wait_ready(
                ws=self.ws,
                app=mock_app(responds=False),
                token="t",
                gateway=self.make_gateway_that_reaches_the_app(),
            )

    def test_wait_ready_reports_a_failure_of_compose(self):
        failed_compose_result = completed(returncode=1, stderr="daemon is down")
        with (
            mock.patch("subprocess.run", return_value=failed_compose_result),
            self.assertRaisesRegex(CommandError, "daemon is down"),
        ):
            lifecycle._wait_ready(
                ws=self.ws,
                app=mock_app(responds=False),
                token="t",
                gateway=self.make_gateway_that_reaches_the_app(),
            )

    def wait_ready_until_the_deadline(self, gateway):
        with (
            mock.patch("subprocess.run", return_value=completed(stdout="id\n")),
            mock.patch.object(lifecycle.time, "monotonic", side_effect=[0, 0, 601]),
            mock.patch.object(lifecycle.time, "sleep"),
        ):
            lifecycle._wait_ready(
                ws=self.ws,
                app=mock_app(responds=False),
                token="t",
                gateway=gateway,
            )

    def test_wait_ready_gives_up_at_the_deadline(self):
        with self.assertRaisesRegex(CommandError, "^the app did not start in time$"):
            self.wait_ready_until_the_deadline(self.make_gateway_that_reaches_the_app())

    def test_wait_ready_tells_at_the_deadline_that_the_gateway_does_not_reach_the_app(self):
        gateway = mock.Mock(endpoint=ENDPOINT)
        gateway.find_app_connect_error.return_value = (
            "cannot connect to the app at 172.18.0.2:8000: timed out"
        )
        with self.assertRaisesRegex(
            CommandError,
            "^the app did not start in time. The app gateway cannot connect to the app at"
            " 172.18.0.2:8000: timed out$",
        ):
            self.wait_ready_until_the_deadline(gateway)


if __name__ == "__main__":
    unittest.main()
