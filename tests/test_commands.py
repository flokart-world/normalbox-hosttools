import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox import commands
from normalbox.errors import CommandError
from tests.process_results import completed
from tests.stderr_fd import capture_stderr_fd


class CommandsTest(unittest.TestCase):
    def test_returns_the_output_and_replaces_bytes_that_are_not_utf_8(self):
        self.assertEqual(commands.capture_checked(["printf", "a\\377b"]), "a�b")

    def test_reports_a_failed_command_with_its_stderr(self):
        with self.assertRaisesRegex(CommandError, r"sh -c .* failed with status 3: 'bad'"):
            commands.capture_checked(["sh", "-c", "echo bad >&2; exit 3"])

    def test_writes_the_output_of_a_command_without_a_sequence_that_writes_the_clipboard(self):
        output_file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "output"
        with capture_stderr_fd(output_file):
            commands.run_checked(["sh", "-c", r'printf "a\033]52;c;ZWNobw==\007b\n" >&2'])
        self.assertEqual(output_file.read_bytes(), b"ab\n")

    def test_reports_a_failed_command_with_its_arguments_as_a_quoted_string(self):
        with self.assertRaisesRegex(
            CommandError, r"^'sh -c exit 3 sh \\x1b\]0;title\\x07' failed with status 3: ''$"
        ):
            commands.capture_checked(["sh", "-c", "exit 3", "sh", "\x1b]0;title\x07"])

    def test_reports_a_command_that_cannot_start(self):
        missing = Path(self.enterContext(tempfile.TemporaryDirectory())) / "missing"
        with self.assertRaisesRegex(CommandError, f"cannot run {re.escape(repr(str(missing)))}"):
            commands.run_checked([str(missing)])

    def test_ends_a_command_at_its_deadline(self):
        with self.assertRaisesRegex(CommandError, "^'sleep 5' did not finish in 0.1 seconds$"):
            commands.run_checked(["sleep", "5"], timeout_in_seconds=0.1)

    def test_the_deadline_does_not_wait_for_a_program_that_the_command_left_running(self):
        pid_file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "pid"
        # The program in the background keeps the files of the output open
        # after the deadline has ended the command.
        script = f"sleep 30 & echo $! >{pid_file}; wait"
        with self.assertRaisesRegex(CommandError, "did not finish in 1 seconds"):
            commands.run_checked(["sh", "-c", script], timeout_in_seconds=1)
        left_program = int(pid_file.read_text())
        self.addCleanup(subprocess.run, ["kill", str(left_program)], capture_output=True)
        self.assertTrue(Path(f"/proc/{left_program}").exists())

    def test_runs_a_command_in_a_session_of_its_own(self):
        output = commands.capture_checked(["sh", "-c", "ps -o sid= -p $$"])
        self.assertNotEqual(int(output), os.getsid(0))

    def test_replaces_the_environment_with_the_given_one(self):
        output_file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "output"
        commands.run_checked(
            ["/bin/sh", "-c", f"env > {output_file}"], env={"ONLY_VARIABLE": "value"}
        )
        self.assertIn("ONLY_VARIABLE=value", output_file.read_text().splitlines())
        self.assertNotIn("HOME=", output_file.read_text())

    def test_captures_the_output_with_the_given_environment(self):
        output = commands.capture_checked(["/bin/sh", "-c", "env"], env={"ONLY_VARIABLE": "value"})
        self.assertIn("ONLY_VARIABLE=value", output.splitlines())
        self.assertNotIn("HOME=", output)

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

    def test_a_project_without_containers_and_networks_is_found_empty(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="\n")) as run:
            self.assertFalse(
                commands.compose_project_has_containers_or_networks(
                    project="normalbox-my-ws", timeout_in_seconds=5
                )
            )
        label_filter = ["--filter", "label=com.docker.compose.project=normalbox-my-ws"]
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [
                ["docker", "ps", "-a", "-q", *label_filter],
                ["docker", "network", "ls", "-q", *label_filter],
            ],
        )
        self.assertEqual({call.kwargs["timeout"] for call in run.call_args_list}, {5})

    def test_a_container_of_the_project_is_found(self):
        with mock.patch("subprocess.run", return_value=completed(stdout="c1\n")) as run:
            self.assertTrue(
                commands.compose_project_has_containers_or_networks(
                    project="normalbox-my-ws", timeout_in_seconds=5
                )
            )
        self.assertEqual(run.call_count, 1)

    def test_a_network_of_the_project_without_containers_is_found(self):
        results = [completed(stdout=""), completed(stdout="n1\n")]
        with mock.patch("subprocess.run", side_effect=results):
            self.assertTrue(
                commands.compose_project_has_containers_or_networks(
                    project="normalbox-my-ws", timeout_in_seconds=5
                )
            )

    def test_a_failed_listing_of_the_containers_raises(self):
        with (
            mock.patch("subprocess.run", return_value=completed(returncode=1, stderr="no daemon")),
            self.assertRaisesRegex(CommandError, "no daemon"),
        ):
            commands.compose_project_has_containers_or_networks(
                project="normalbox-my-ws", timeout_in_seconds=5
            )


if __name__ == "__main__":
    unittest.main()
