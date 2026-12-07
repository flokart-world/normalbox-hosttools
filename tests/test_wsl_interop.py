"""Checks the keeper of the interop server with a fake wsl.exe and setpriv of util-linux."""

import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from normalbox import HOSTTOOLS_ROOT, wsl_interop
from normalbox.errors import CommandError

INTEROP_PATH = "/run/WSL/3233568_interop"
NEW_INTEROP_PATH = "/run/WSL/99_interop"
DISTRO = "My Distro"
# The keeper and its watcher start and exit fast, so a longer time means a
# failure.
EXIT_TIMEOUT_IN_SEC = 10
# Longer than any test, so that a sleep ends only when a test ends it.
SLEEP_IN_SEC = 60

# Each fake wsl.exe checks the arguments and the working directory, writes the
# pid of the keeper to $KEEPER_PID_FILE, and then runs its own part. The exec
# keeps the pid, so the pid is the pid of the keeper.
_FAKE_WSL_START = (
    "#!/bin/sh\n"
    '[ "$1" = -d ] && [ "$2" = "$WSL_DISTRO_NAME" ] && [ "$3" = -e ]'
    ' || { echo "wsl.exe got: $*" >&2; exit 2; }\n'
    '[ "$(pwd)" = "$(dirname "$0")" ] || { echo "wsl.exe started in $(pwd)" >&2; exit 2; }\n'
    'echo $$ > "$KEEPER_PID_FILE"\n'
    "shift 3\n"
)


def _fake_wsl_with_watcher(interop_path: str) -> str:
    """Returns a fake wsl.exe that runs the watcher with `interop_path` as WSL_INTEROP."""
    return _FAKE_WSL_START + f'WSL_INTEROP="{interop_path}" exec "$@"\n'


def _fake_wsl_without_watcher(output: str) -> str:
    """Returns a fake wsl.exe that prints `output`, and then sleeps without the watcher."""
    return _FAKE_WSL_START + f"echo '{output}'\nexec sleep {SLEEP_IN_SEC}\n"


# Checks the arguments that the keeper gives to setpriv, and runs the rest
# without the signal when the owner exits.
_FAKE_SETPRIV = (
    "#!/bin/sh\n"
    '[ "$1" = --pdeathsig ] && [ "$2" = TERM ] || { echo "setpriv got: $*" >&2; exit 2; }\n'
    "shift 2\n"
    'exec "$@"\n'
)

# Starts the keeper in a process that the test can kill, and prints the
# WSL_INTEROP that the start sets.
_KEEPER_OWNER_SCRIPT = (
    "import os,time;"
    "from normalbox import wsl_interop;"
    "wsl_interop.start_interop_keeper();"
    "print(os.environ['WSL_INTEROP'],flush=True);"
    f"time.sleep({SLEEP_IN_SEC})"
)


class _Interrupted(Exception):
    """The exception that interrupts the start."""


class StartInteropKeeperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.programs = self.base / "bin"
        self.programs.mkdir()
        setpriv = shutil.which("setpriv")
        self.assertIsNotNone(setpriv, "the tests need setpriv of util-linux")
        self.setpriv_dir = os.path.dirname(setpriv)
        self.pid_file = self.base / "keeper.pid"
        patcher = mock.patch.dict(
            os.environ,
            {
                "PATH": f"{self.programs}:{self.setpriv_dir}",
                "WSL_DISTRO_NAME": DISTRO,
                "WSL_INTEROP": INTEROP_PATH,
                "KEEPER_PID_FILE": str(self.pid_file),
            },
            clear=True,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_program(self, *, name: str, text: str) -> None:
        program = self.programs / name
        program.write_text(text)
        program.chmod(0o755)

    def keeper_pid(self) -> int:
        return int(self.pid_file.read_text())

    def assert_keeper_is_gone(self) -> None:
        with self.assertRaises(ProcessLookupError):
            os.kill(self.keeper_pid(), 0)

    def run_keeper_owner(self) -> tuple[subprocess.Popen, int]:
        """Starts an owner process that starts the keeper, and returns it and a pidfd of the keeper.

        Asserts that the process prints the interop path of the keeper.
        """
        owner = subprocess.Popen(
            [sys.executable, "-c", _KEEPER_OWNER_SCRIPT],
            cwd=HOSTTOOLS_ROOT,
            stdout=subprocess.PIPE,
        )
        self.addCleanup(owner.wait)
        self.addCleanup(owner.kill)
        self.addCleanup(owner.stdout.close)
        self.assertEqual(owner.stdout.readline(), f"{NEW_INTEROP_PATH}\n".encode())
        keeper_pidfd = os.pidfd_open(self.keeper_pid())
        self.addCleanup(os.close, keeper_pidfd)
        return owner, keeper_pidfd

    def assert_exits(self, pidfd: int) -> None:
        readable, _, _ = select.select([pidfd], [], [], EXIT_TIMEOUT_IN_SEC)
        self.assertEqual(readable, [pidfd], "the keeper did not exit")

    def test_sets_the_interop_path_and_the_watcher_exits_with_the_owner(self):
        # Without the signal of setpriv, only the watcher can end the keeper.
        self.write_program(name="setpriv", text=_FAKE_SETPRIV)
        self.write_program(name="wsl.exe", text=_fake_wsl_with_watcher(NEW_INTEROP_PATH))
        owner, keeper_pidfd = self.run_keeper_owner()
        self.assertEqual(select.select([keeper_pidfd], [], [], 0)[0], [])
        owner.kill()
        self.assert_exits(keeper_pidfd)

    def test_the_keeper_ends_with_the_owner_also_without_the_watcher(self):
        self.write_program(name="wsl.exe", text=_fake_wsl_without_watcher(NEW_INTEROP_PATH))
        owner, keeper_pidfd = self.run_keeper_owner()
        owner.kill()
        self.assert_exits(keeper_pidfd)

    def test_an_interrupted_start_ends_the_keeper(self):
        # The keeper interrupts the start itself after it has written its pid,
        # while the start waits for its output.
        self.write_program(
            name="wsl.exe", text=_FAKE_WSL_START + f"kill -ALRM $PPID\nexec sleep {SLEEP_IN_SEC}\n"
        )

        def interrupt(signum, frame):
            raise _Interrupted

        previous = signal.signal(signal.SIGALRM, interrupt)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        with self.assertRaises(_Interrupted):
            wsl_interop.start_interop_keeper()
        self.assert_keeper_is_gone()
        self.assertEqual(os.environ["WSL_INTEROP"], INTEROP_PATH)

    def test_reports_the_errors_of_a_keeper_that_exits_without_its_interop_path(self):
        self.write_program(name="wsl.exe", text="#!/bin/sh\necho 'cannot start' >&2\nexit 3\n")
        with self.assertRaisesRegex(CommandError, "exited with status 3: cannot start$"):
            wsl_interop.start_interop_keeper()
        self.assertEqual(os.environ["WSL_INTEROP"], INTEROP_PATH)

    def test_rejects_and_ends_a_keeper_whose_output_is_not_the_path_of_an_interop_server(self):
        for output in ("/run/WSL/1_interop/x", "/tmp/x_interop", "", "/run/WSL/_interop"):
            self.write_program(name="wsl.exe", text=_fake_wsl_without_watcher(output))
            with (
                self.subTest(output),
                self.assertRaisesRegex(CommandError, "printed .*, not a path of WSL"),
            ):
                wsl_interop.start_interop_keeper()
            self.assert_keeper_is_gone()
            self.assertEqual(os.environ["WSL_INTEROP"], INTEROP_PATH)

    def test_reports_a_setpriv_that_cannot_run(self):
        self.write_program(name="wsl.exe", text=_fake_wsl_with_watcher(NEW_INTEROP_PATH))
        setpriv = self.programs / "setpriv"
        setpriv.write_text("")
        program_paths = {"setpriv": str(setpriv), "wsl.exe": str(self.programs / "wsl.exe")}
        # shutil.which skips a file that cannot run, so the test gives the path.
        with (
            mock.patch.object(wsl_interop.shutil, "which", side_effect=program_paths.get),
            self.assertRaisesRegex(CommandError, f"^cannot start {setpriv}: "),
        ):
            wsl_interop.start_interop_keeper()

    def test_reports_a_missing_program(self):
        self.write_program(name="wsl.exe", text=_fake_wsl_with_watcher(NEW_INTEROP_PATH))
        # Each PATH has the other program.
        paths = {"setpriv": str(self.programs), "wsl.exe": self.setpriv_dir}
        for name, path in paths.items():
            with (
                self.subTest(name),
                mock.patch.dict(os.environ, {"PATH": path}),
                self.assertRaisesRegex(CommandError, f"^{name} is not found"),
            ):
                wsl_interop.start_interop_keeper()

    def test_reports_a_missing_distribution(self):
        self.write_program(name="wsl.exe", text=_fake_wsl_with_watcher(NEW_INTEROP_PATH))
        del os.environ["WSL_DISTRO_NAME"]
        with self.assertRaisesRegex(CommandError, "WSL_DISTRO_NAME is not set"):
            wsl_interop.start_interop_keeper()

    def test_only_the_main_thread_can_start_the_keeper(self):
        errors = []

        def start():
            try:
                wsl_interop.start_interop_keeper()
            except RuntimeError as error:
                errors.append(error)

        thread = threading.Thread(target=start)
        thread.start()
        thread.join()
        self.assertEqual(len(errors), 1)
        self.assertEqual(os.environ["WSL_INTEROP"], INTEROP_PATH)


if __name__ == "__main__":
    unittest.main()
