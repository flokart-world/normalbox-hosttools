import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox.dind import stop_dind_containers
from normalbox.errors import CommandError


def _completed(stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


class DindTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.dind_dir = self.base / "dind" / "my-ws"
        self.dind_dir.mkdir(parents=True)

    def bind_socket(self, path):
        server = self.enterContext(socket.socket(socket.AF_UNIX))
        server.bind(str(path))

    def test_docker_reaches_the_opened_socket_through_its_descriptor(self):
        self.bind_socket(self.dind_dir / "docker.sock")
        with mock.patch("subprocess.run", side_effect=[_completed("a\nb\n"), _completed()]) as run:
            stop_dind_containers("my-ws", self.base / "dind", timeout_in_seconds=5)
        for call in run.call_args_list:
            (socket_fd,) = call.kwargs["pass_fds"]
            self.assertEqual(
                call.args[0][:3], ["docker", "-H", f"unix:///proc/self/fd/{socket_fd}"]
            )
            self.assertTrue(call.kwargs["start_new_session"])
        self.assertEqual(run.call_args_list[0].args[0][3:], ["ps", "-q"])
        self.assertEqual(run.call_args_list[1].args[0][3:], ["stop", "--", "a", "b"])

    def test_refuses_a_link_to_another_socket(self):
        self.bind_socket(self.base / "host.sock")
        (self.dind_dir / "docker.sock").symlink_to(self.base / "host.sock")
        with (
            mock.patch("subprocess.run") as run,
            self.assertRaisesRegex(CommandError, "docker.sock is not a socket"),
        ):
            stop_dind_containers("my-ws", self.base / "dind", timeout_in_seconds=5)
        run.assert_not_called()

    def test_reports_a_missing_socket(self):
        with (
            mock.patch("subprocess.run") as run,
            self.assertRaisesRegex(CommandError, "cannot open .*docker.sock.*dind@my-ws"),
        ):
            stop_dind_containers("my-ws", self.base / "dind", timeout_in_seconds=5)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
