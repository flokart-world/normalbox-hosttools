import socket
import tempfile
import unittest
from pathlib import Path

from dind_host import dockerbot_dind
from normalbox import HOSTTOOLS_ROOT
from normalbox.entry_names import ENTRY_NAME_RE
from normalbox.features import dind


class NamePatternTest(unittest.TestCase):
    def test_the_pattern_is_that_of_normalbox(self):
        self.assertEqual(dockerbot_dind.NAME_PATTERN, ENTRY_NAME_RE.pattern)


class ReadyLineTest(unittest.TestCase):
    def test_the_line_is_that_of_normalbox(self):
        self.assertEqual(dockerbot_dind.READY_LINE.encode(), dind._READY_LINE)


class WorkspaceNameTest(unittest.TestCase):
    def test_refuses_a_text_that_systemd_can_read_as_syntax(self):
        for text in ("a b", "%n", "$HOME", "a;b", '"a"', "a\\b"):
            with (
                self.subTest(text=text),
                self.assertRaisesRegex(ValueError, "is not the name of a workspace$"),
            ):
                dockerbot_dind.WorkspaceName(text)


class BuildSliceNameTest(unittest.TestCase):
    def test_the_name_has_no_character_that_puts_the_slice_in_another_slice(self):
        slice_name = dockerbot_dind.build_slice_name(dockerbot_dind.WorkspaceName("a-b-c"))
        self.assertNotIn("-", slice_name)

    def test_2_workspaces_get_2_slices(self):
        names = [dockerbot_dind.WorkspaceName(text) for text in ("a-b", "ab", "a", "b")]
        slice_names = {dockerbot_dind.build_slice_name(name) for name in names}
        self.assertEqual(len(slice_names), len(names))


class ParseArgumentsTest(unittest.TestCase):
    def test_returns_the_action_and_the_name(self):
        for action in ("run", "run-in-unit", "stop"):
            with self.subTest(action=action):
                self.assertEqual(
                    dockerbot_dind.parse_arguments([action, "my-ws"]), (action, "my-ws")
                )

    def test_refuses_another_action(self):
        with self.assertRaisesRegex(
            ValueError, "^the action must be one of run, run-in-unit, stop, and not 'enable'$"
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


class BuildDindUnitCommandTest(unittest.TestCase):
    def setUp(self):
        self.command = dockerbot_dind.build_dind_unit_command(dockerbot_dind.WorkspaceName("my-ws"))

    def test_the_unit_gets_the_streams_of_the_caller(self):
        self.assertIn("--pipe", self.command)
        self.assertIn("--unit=dind-my-ws.service", self.command)
        self.assertEqual(
            self.command[-3:], ["/usr/local/libexec/dockerbot-dind", "run-in-unit", "my-ws"]
        )

    def test_the_unit_has_the_stop_command_as_exec_stop_and_as_exec_stop_post(self):
        stop = "-/usr/bin/systemd-cat --identifier=dind-my-ws /usr/bin/docker stop -t 20 dind-my-ws"
        self.assertIn(f"--property=ExecStop={stop}", self.command)
        self.assertIn(f"--property=ExecStopPost={stop}", self.command)


class BuildContainerCommandTest(unittest.TestCase):
    def test_the_container_has_its_own_network_and_the_directory_of_the_workspace(self):
        command = dockerbot_dind.build_container_command(dockerbot_dind.WorkspaceName("my-ws"))
        self.assertIn("dind-my-ws-net", command)
        self.assertIn("/run/dockerbot/my-ws:/run/dind", command)
        self.assertIn("dind-my-ws-data:/home/rootless/.local/share/docker", command)

    def test_the_container_has_only_the_capabilities_that_the_id_maps_need(self):
        command = dockerbot_dind.build_container_command(dockerbot_dind.WorkspaceName("my-ws"))
        self.assertNotIn("--privileged", command)
        self.assertIn("--cap-drop=ALL", command)
        cap_add_arguments = [argument for argument in command if argument.startswith("--cap-add")]
        self.assertEqual(cap_add_arguments, ["--cap-add=SETUID", "--cap-add=SETGID"])

    def test_the_dind_listens_only_on_its_socket(self):
        command = dockerbot_dind.build_container_command(dockerbot_dind.WorkspaceName("my-ws"))
        self.assertEqual(
            command[-3:], ["docker:dind-rootless", "dockerd", "--host=unix:///run/dind/docker.sock"]
        )


class DindSubordinateIdsTest(unittest.TestCase):
    def test_no_range_holds_the_id_of_dockerbot(self):
        # In the DinD container, the ID 0 is `dockerbot` on the host.
        lines = (HOSTTOOLS_ROOT / "dind_host" / "dind-subordinate-ids").read_text().splitlines()
        for line in lines:
            with self.subTest(line=line):
                _owner, start, count = line.split(":")
                self.assertNotIn(0, range(int(start), int(start) + int(count)))


if __name__ == "__main__":
    unittest.main()
