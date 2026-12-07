import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox import commands
from normalbox.errors import CommandError


class CommandsTest(unittest.TestCase):
    def test_returns_the_output_and_replaces_bytes_that_are_not_utf_8(self):
        self.assertEqual(commands.capture_checked(["printf", "a\\377b"]), "a�b")

    def test_reports_a_failed_command_with_its_stderr(self):
        with self.assertRaisesRegex(CommandError, r"sh -c .* failed with status 3: bad"):
            commands.capture_checked(["sh", "-c", "echo bad >&2; exit 3"])

    def test_reports_a_command_that_cannot_start(self):
        missing = Path(self.enterContext(tempfile.TemporaryDirectory())) / "missing"
        with self.assertRaisesRegex(CommandError, f"cannot run {re.escape(str(missing))}"):
            commands.run_checked([str(missing)])

    def test_ends_a_command_at_its_deadline(self):
        with self.assertRaisesRegex(CommandError, "sleep 5 did not finish in 0.1 seconds"):
            commands.run_checked(["sleep", "5"], timeout_in_seconds=0.1)

    def test_runs_a_command_in_a_session_of_its_own(self):
        output = commands.capture_checked(["sh", "-c", "ps -o sid= -p $$"])
        self.assertNotEqual(int(output), os.getsid(0))

    def test_passes_the_given_descriptors(self):
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        os.write(write_fd, b"data")
        output = commands.capture_checked(
            ["sh", "-c", f"head -c 4 <&{read_fd}"], pass_fds=(read_fd,)
        )
        self.assertEqual(output, "data")

    def test_compose_runs_in_the_root_directory_with_the_project(self):
        with mock.patch.object(commands, "run_checked") as run:
            commands.run_compose(project="normalbox-my-ws", args=["down"], timeout_in_seconds=5)
        run.assert_called_once_with(
            ["docker", "compose", "-p", "normalbox-my-ws", "down"], cwd="/", timeout_in_seconds=5
        )


if __name__ == "__main__":
    unittest.main()
