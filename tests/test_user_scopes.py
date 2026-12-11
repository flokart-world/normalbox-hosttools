import os
import signal
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox import user_scopes
from normalbox.errors import CommandError
from tests.process_results import completed
from tests.scopes import SYSTEMD_TIMEOUT_IN_SECONDS, ScopeTestCase, needs_systemd

_SCOPE = "normalbox-my-ws.scope"
_OUTSIDE = "/user.slice/user-1000.slice/session-3.scope"
_INSIDE = f"/user.slice/user-1000.slice/user@1000.service/app.slice/{_SCOPE}"
# The message that busctl of systemd v257 printed for a scope that existed.
_UNIT_EXISTS_ERROR = f"Call failed: Unit {_SCOPE} was already loaded or has a fragment file."


def _is_busctl(command):
    return command[0] == "busctl"


class UserScopeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(user_scopes.time, "sleep"))

    def test_the_own_cgroup_is_that_of_the_unified_hierarchy(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "cgroup"
            path.write_text(f"12:pids:/user.slice\n0::{_INSIDE}\n")
            with mock.patch.object(user_scopes, "_OWN_CGROUP_PATH", path):
                self.assertEqual(user_scopes._own_cgroup(), _INSIDE)
            path.write_text("12:pids:/user.slice\n")
            with mock.patch.object(user_scopes, "_OWN_CGROUP_PATH", path):
                self.assertIsNone(user_scopes._own_cgroup())

    def test_enter_scope_starts_a_scope_with_this_process_and_waits_for_the_move(self):
        with (
            mock.patch("subprocess.run", return_value=completed()) as run,
            mock.patch.object(
                user_scopes, "_own_cgroup", side_effect=[_OUTSIDE, _OUTSIDE, _INSIDE]
            ) as own_cgroup,
        ):
            user_scopes.enter_scope(_SCOPE)
        self.assertEqual(
            run.call_args.args[0],
            [
                "busctl",
                "--user",
                "call",
                "org.freedesktop.systemd1",
                "/org/freedesktop/systemd1",
                "org.freedesktop.systemd1.Manager",
                "StartTransientUnit",
                "ssa(sv)a(sa(sv))",
                _SCOPE,
                "fail",
                "2",
                "PIDs",
                "au",
                "1",
                str(os.getpid()),
                "CollectMode",
                "s",
                "inactive-or-failed",
                "0",
            ],
        )
        self.assertEqual(own_cgroup.call_count, 3)

    def test_enter_scope_does_not_take_a_scope_with_the_name_as_a_suffix(self):
        other_scope = f"/user.slice/user-1000.slice/user@1000.service/app.slice/x{_SCOPE}"
        with (
            mock.patch("subprocess.run", return_value=completed()),
            mock.patch.object(
                user_scopes, "_own_cgroup", side_effect=[other_scope, other_scope, _INSIDE]
            ) as own_cgroup,
        ):
            user_scopes.enter_scope(_SCOPE)
        self.assertEqual(own_cgroup.call_count, 3)

    def test_enter_scope_fails_at_once_without_the_unified_hierarchy(self):
        with (
            mock.patch("subprocess.run", return_value=completed()),
            mock.patch.object(user_scopes, "_own_cgroup", return_value=None),
            mock.patch.object(user_scopes.time, "monotonic", return_value=0),
            self.assertRaisesRegex(CommandError, "^this system has no unified hierarchy"),
        ):
            user_scopes.enter_scope(_SCOPE)

    def enter_scope_after_a_failed_start(self, load_state_result):
        def run(command, **kwargs):
            if _is_busctl(command):
                return completed(returncode=1, stderr=_UNIT_EXISTS_ERROR)
            return load_state_result

        with mock.patch("subprocess.run", side_effect=run):
            user_scopes.enter_scope(_SCOPE)

    def test_enter_scope_reports_a_scope_that_already_exists(self):
        with self.assertRaisesRegex(
            CommandError,
            f"^{_SCOPE} already exists, so a process can remain in it. See"
            f" `systemctl --user status {_SCOPE}`$",
        ):
            self.enter_scope_after_a_failed_start(completed(stdout="loaded\n"))

    def test_enter_scope_reports_the_failure_of_busctl_when_the_scope_does_not_exist(self):
        with self.assertRaisesRegex(
            CommandError,
            f"^cannot start {_SCOPE} in the systemd user manager: 'busctl .*' failed with"
            " status 1: 'Call failed: Unit .* fragment file.'. normalbox needs the user manager"
            " and the session bus of the user$",
        ):
            self.enter_scope_after_a_failed_start(completed(stdout="not-found\n"))

    def test_enter_scope_reports_both_failures_when_the_state_cannot_be_read(self):
        with self.assertRaisesRegex(
            CommandError,
            f"^cannot start {_SCOPE} in the systemd user manager: 'busctl .*' failed with"
            " status 1: 'Call failed: Unit .* fragment file.'. The state of"
            f" {_SCOPE} cannot be read either: 'systemctl .*' failed with status 1: 'no bus'."
            " normalbox needs the user manager and the session bus of the user$",
        ):
            self.enter_scope_after_a_failed_start(completed(returncode=1, stderr="no bus"))

    def test_enter_scope_fails_when_this_process_does_not_move_in_time(self):
        with (
            mock.patch("subprocess.run", return_value=completed()),
            mock.patch.object(user_scopes, "_own_cgroup", return_value=_OUTSIDE),
            mock.patch.object(user_scopes.time, "monotonic", side_effect=[0, 0, 10]),
            self.assertRaisesRegex(
                CommandError, f"^normalbox did not move into {_SCOPE} in 10 seconds"
            ),
        ):
            user_scopes.enter_scope(_SCOPE)

    def test_wait_until_scope_is_gone_polls_until_the_unit_is_not_found(self):
        results = [completed(stdout="loaded\n"), completed(stdout="not-found\n")]
        with mock.patch("subprocess.run", side_effect=results) as run:
            user_scopes.wait_until_scope_is_gone(name=_SCOPE, timeout_in_seconds=30)
        self.assertEqual(
            run.call_args.args[0],
            ["systemctl", "--user", "show", "--property=LoadState", "--value", _SCOPE],
        )
        self.assertEqual(run.call_count, 2)

    def test_wait_until_scope_is_gone_fails_at_the_deadline(self):
        with (
            mock.patch("subprocess.run", return_value=completed(stdout="loaded\n")),
            mock.patch.object(user_scopes.time, "monotonic", side_effect=[0, 0, 30]),
            self.assertRaisesRegex(
                user_scopes.ScopeRemainsError, f"^{_SCOPE} still exists after 30 seconds"
            ),
        ):
            user_scopes.wait_until_scope_is_gone(name=_SCOPE, timeout_in_seconds=30)

    def test_wait_until_scope_is_gone_reports_a_failure_of_systemctl(self):
        with (
            mock.patch("subprocess.run", return_value=completed(returncode=1, stderr="no bus")),
            self.assertRaisesRegex(CommandError, "failed with status 1: 'no bus'$"),
        ):
            user_scopes.wait_until_scope_is_gone(name=_SCOPE, timeout_in_seconds=30)

    def test_stop_scope_stops_the_scope_with_systemctl(self):
        with mock.patch("subprocess.run", return_value=completed()) as run:
            user_scopes.stop_scope(_SCOPE)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["systemctl", "--user", "stop", _SCOPE])

    def test_stop_scope_returns_when_the_scope_is_gone_after_a_failed_stop(self):
        results = [completed(returncode=5, stderr="not loaded"), completed(stdout="not-found\n")]
        with mock.patch("subprocess.run", side_effect=results):
            user_scopes.stop_scope(_SCOPE)

    def test_stop_scope_reports_a_failed_stop_of_a_scope_that_exists(self):
        results = [completed(returncode=1, stderr="no bus"), completed(stdout="loaded\n")]
        with (
            mock.patch("subprocess.run", side_effect=results),
            self.assertRaisesRegex(CommandError, "failed with status 1: 'no bus'$"),
        ):
            user_scopes.stop_scope(_SCOPE)


@needs_systemd
class UserScopeSystemdTest(ScopeTestCase):
    def test_a_child_moves_into_the_scope(self):
        child = self.enter_child()
        self.assertEqual(child.result, "entered")
        self.assertTrue(child.cgroup().rstrip("\n").endswith(f"/{self.name}"))

    def test_a_second_scope_with_the_name_is_refused_until_the_first_one_is_gone(self):
        first = self.enter_child()
        self.assertEqual(first.result, "entered")
        second = self.enter_child()
        self.assertRegex(second.result, f"^{self.name} already exists")
        first.end()
        user_scopes.wait_until_scope_is_gone(
            name=self.name, timeout_in_seconds=SYSTEMD_TIMEOUT_IN_SECONDS
        )
        self.assertEqual(self.enter_child().result, "entered")

    def test_stop_scope_ends_the_processes_of_the_scope(self):
        child = self.enter_child()
        self.assertEqual(child.result, "entered")
        user_scopes.stop_scope(self.name)
        user_scopes.wait_until_scope_is_gone(
            name=self.name, timeout_in_seconds=SYSTEMD_TIMEOUT_IN_SECONDS
        )
        self.assertEqual(child.wait(), -signal.SIGTERM)

    def test_stop_scope_returns_for_a_unit_that_never_existed(self):
        user_scopes.stop_scope(self.name)

    def test_wait_until_scope_is_gone_returns_for_a_unit_that_never_existed(self):
        user_scopes.wait_until_scope_is_gone(name=self.name, timeout_in_seconds=0)


if __name__ == "__main__":
    unittest.main()
