import contextlib
import os
import signal
import subprocess
import tempfile
import traceback
import unittest
import uuid
from pathlib import Path
from unittest import mock

from normalbox import user_scope
from normalbox.errors import CommandError
from tests.process_results import completed

_SCOPE = "normalbox-my-ws.scope"
_OUTSIDE = "/user.slice/user-1000.slice/session-3.scope"
_INSIDE = f"/user.slice/user-1000.slice/user@1000.service/app.slice/{_SCOPE}"
_SYSTEMD_TIMEOUT_IN_SECONDS = 30
# The message that busctl of systemd v257 printed for a scope that existed.
_UNIT_EXISTS_ERROR = f"Call failed: Unit {_SCOPE} was already loaded or has a fragment file."


def _is_busctl(command):
    return command[0] == "busctl"


class UserScopeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(user_scope.time, "sleep"))

    def test_the_own_cgroup_is_that_of_the_unified_hierarchy(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "cgroup"
            path.write_text(f"12:pids:/user.slice\n0::{_INSIDE}\n")
            with mock.patch.object(user_scope, "_OWN_CGROUP_PATH", path):
                self.assertEqual(user_scope._own_cgroup(), _INSIDE)
            path.write_text("12:pids:/user.slice\n")
            with mock.patch.object(user_scope, "_OWN_CGROUP_PATH", path):
                self.assertIsNone(user_scope._own_cgroup())

    def test_enter_scope_starts_a_scope_with_this_process_and_waits_for_the_move(self):
        with (
            mock.patch("subprocess.run", return_value=completed()) as run,
            mock.patch.object(
                user_scope, "_own_cgroup", side_effect=[_OUTSIDE, _OUTSIDE, _INSIDE]
            ) as own_cgroup,
        ):
            user_scope.enter_scope(_SCOPE)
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
                user_scope, "_own_cgroup", side_effect=[other_scope, other_scope, _INSIDE]
            ) as own_cgroup,
        ):
            user_scope.enter_scope(_SCOPE)
        self.assertEqual(own_cgroup.call_count, 3)

    def test_enter_scope_fails_at_once_without_the_unified_hierarchy(self):
        with (
            mock.patch("subprocess.run", return_value=completed()),
            mock.patch.object(user_scope, "_own_cgroup", return_value=None),
            mock.patch.object(user_scope.time, "monotonic", return_value=0),
            self.assertRaisesRegex(CommandError, "^this system has no unified hierarchy"),
        ):
            user_scope.enter_scope(_SCOPE)

    def enter_scope_after_a_failed_start(self, load_state_result):
        def run(command, **kwargs):
            if _is_busctl(command):
                return completed(returncode=1, stderr=_UNIT_EXISTS_ERROR)
            return load_state_result

        with mock.patch("subprocess.run", side_effect=run):
            user_scope.enter_scope(_SCOPE)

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
            f"^cannot start {_SCOPE} in the systemd user manager: busctl .* failed with"
            " status 1: Call failed: Unit .* fragment file. normalbox needs the user manager"
            " and the session bus of the user$",
        ):
            self.enter_scope_after_a_failed_start(completed(stdout="not-found\n"))

    def test_enter_scope_reports_both_failures_when_the_state_cannot_be_read(self):
        with self.assertRaisesRegex(
            CommandError,
            f"^cannot start {_SCOPE} in the systemd user manager: busctl .* failed with"
            " status 1: Call failed: Unit .* fragment file. The state of"
            f" {_SCOPE} cannot be read either: systemctl .* failed with status 1: no bus."
            " normalbox needs the user manager and the session bus of the user$",
        ):
            self.enter_scope_after_a_failed_start(completed(returncode=1, stderr="no bus"))

    def test_enter_scope_fails_when_this_process_does_not_move_in_time(self):
        with (
            mock.patch("subprocess.run", return_value=completed()),
            mock.patch.object(user_scope, "_own_cgroup", return_value=_OUTSIDE),
            mock.patch.object(user_scope.time, "monotonic", side_effect=[0, 0, 10]),
            self.assertRaisesRegex(
                CommandError, f"^normalbox did not move into {_SCOPE} in 10 seconds"
            ),
        ):
            user_scope.enter_scope(_SCOPE)

    def test_wait_until_scope_is_gone_polls_until_the_unit_is_not_found(self):
        results = [completed(stdout="loaded\n"), completed(stdout="not-found\n")]
        with mock.patch("subprocess.run", side_effect=results) as run:
            user_scope.wait_until_scope_is_gone(_SCOPE, timeout_in_seconds=30)
        self.assertEqual(
            run.call_args.args[0],
            ["systemctl", "--user", "show", "--property=LoadState", "--value", _SCOPE],
        )
        self.assertEqual(run.call_count, 2)

    def test_wait_until_scope_is_gone_fails_at_the_deadline(self):
        with (
            mock.patch("subprocess.run", return_value=completed(stdout="loaded\n")),
            mock.patch.object(user_scope.time, "monotonic", side_effect=[0, 0, 30]),
            self.assertRaisesRegex(CommandError, f"^{_SCOPE} still exists after 30 seconds"),
        ):
            user_scope.wait_until_scope_is_gone(_SCOPE, timeout_in_seconds=30)

    def test_wait_until_scope_is_gone_reports_a_failure_of_systemctl(self):
        with (
            mock.patch("subprocess.run", return_value=completed(returncode=1, stderr="no bus")),
            self.assertRaisesRegex(CommandError, "failed with status 1: no bus$"),
        ):
            user_scope.wait_until_scope_is_gone(_SCOPE, timeout_in_seconds=30)


class _ChildInScope:
    """A child process that tries to enter a scope, and stays until the test ends it.

    The test process stays out of every scope, because the move would last
    after the test.
    """

    def __init__(self, name: str) -> None:
        result_read, result_write = os.pipe()
        self._pid: int | None = os.fork()
        if self._pid == 0:
            try:
                os.close(result_read)
                try:
                    user_scope.enter_scope(name)
                    message = b"entered"
                except CommandError as enter_error:
                    message = str(enter_error).encode()
                os.write(result_write, message)
                os.close(result_write)
                while True:
                    signal.pause()
            except BaseException:
                # The parent reads an empty result when the child fails, so the
                # traceback is the only record of the cause.
                traceback.print_exc()
            finally:
                os._exit(os.EX_SOFTWARE)
        os.close(result_write)
        with os.fdopen(result_read, "rb") as result_file:
            self.result = result_file.read().decode()

    def cgroup(self) -> str:
        return Path(f"/proc/{self._pid}/cgroup").read_text()

    def end(self) -> None:
        if self._pid is None:
            return
        os.kill(self._pid, signal.SIGKILL)
        os.waitpid(self._pid, 0)
        self._pid = None


@unittest.skipUnless(
    os.environ.get("NORMALBOX_SYSTEMD_TESTS") == "1",
    "set NORMALBOX_SYSTEMD_TESTS=1 to start scopes in the systemd user manager",
)
class UserScopeSystemdTest(unittest.TestCase):
    def setUp(self):
        # A name of its own keeps each test apart from the runs of normalbox
        # and from the other tests.
        self.name = f"normalbox-test-{uuid.uuid4().hex}.scope"
        self.addCleanup(self.stop_scope)

    def stop_scope(self):
        with contextlib.suppress(subprocess.CalledProcessError):
            subprocess.run(
                ["systemctl", "--user", "stop", self.name],
                check=True,
                capture_output=True,
                timeout=_SYSTEMD_TIMEOUT_IN_SECONDS,
            )

    def enter_child(self):
        child = _ChildInScope(self.name)
        self.addCleanup(child.end)
        return child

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
        user_scope.wait_until_scope_is_gone(
            self.name, timeout_in_seconds=_SYSTEMD_TIMEOUT_IN_SECONDS
        )
        self.assertEqual(self.enter_child().result, "entered")

    def test_wait_until_scope_is_gone_returns_for_a_unit_that_never_existed(self):
        user_scope.wait_until_scope_is_gone(self.name, timeout_in_seconds=0)


if __name__ == "__main__":
    unittest.main()
