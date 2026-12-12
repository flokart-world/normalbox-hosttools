import socket
import tempfile
import unittest
from pathlib import Path

from dind_host import dockerbot_dind
from normalbox.entry_names import ENTRY_NAME_RE
from normalbox.features import dind


class NamePatternTest(unittest.TestCase):
    def test_the_pattern_is_that_of_normalbox(self):
        self.assertEqual(dockerbot_dind.NAME_PATTERN, ENTRY_NAME_RE.pattern)


class ReadyLineTest(unittest.TestCase):
    def test_the_line_is_that_of_normalbox(self):
        self.assertEqual(dockerbot_dind.READY_LINE.encode(), dind._READY_LINE)


class ParseArgumentsTest(unittest.TestCase):
    def test_returns_the_action_and_the_name(self):
        for action in ("run", "hold-input"):
            with self.subTest(action=action):
                self.assertEqual(
                    dockerbot_dind.parse_arguments([action, "my-ws"]), (action, "my-ws")
                )

    def test_refuses_another_action(self):
        with self.assertRaisesRegex(
            ValueError, "^the action must be one of run, hold-input, and not 'enable'$"
        ):
            dockerbot_dind.parse_arguments(["enable", "my-ws"])

    def test_refuses_a_name_that_is_not_the_name_of_a_workspace(self):
        for name in ("..", "a/b", "-a", "a.service", ""):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "is not the name of a workspace$"),
            ):
                dockerbot_dind.parse_arguments(["run", name])

    def test_refuses_another_count_of_arguments(self):
        for arguments in ([], ["run"], ["run", "a", "b"]):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(ValueError, "^usage: "):
                dockerbot_dind.parse_arguments(arguments)


class IsSocketTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = f"{self.tmp.name}/docker.sock"

    def test_a_socket_is_a_socket(self):
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(self.path)
        self.assertTrue(dockerbot_dind._is_socket(self.path))

    def test_a_missing_file_and_another_file_are_no_socket(self):
        self.assertFalse(dockerbot_dind._is_socket(self.path))
        Path(self.path).write_text("")
        self.assertFalse(dockerbot_dind._is_socket(self.path))

    def test_raises_the_error_of_a_path_that_cannot_be_read(self):
        Path(self.path).write_text("")
        with self.assertRaises(NotADirectoryError):
            dockerbot_dind._is_socket(f"{self.path}/docker.sock")


class BuildHoldInputCommandTest(unittest.TestCase):
    def test_the_input_unit_gets_the_streams_and_is_bound_to_the_unit_of_the_dind(self):
        command = dockerbot_dind.build_hold_input_command("my-ws")
        self.assertIn("--pipe", command)
        self.assertIn("--unit=dind-input-my-ws.service", command)
        self.assertIn("--property=BindsTo=dind@my-ws.service", command)
        self.assertEqual(command[-3:], ["/usr/local/libexec/dockerbot-dind", "hold-input", "my-ws"])


if __name__ == "__main__":
    unittest.main()
