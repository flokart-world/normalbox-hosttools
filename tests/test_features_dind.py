import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox.builtin_registry import BUILTIN_REGISTRY
from normalbox.errors import CommandError
from normalbox.features.base import CleanupSpec, RecipeSpec
from normalbox.features.dind import DindGlobalConfiguration, stop_dind_containers
from tests.process_results import completed

_DIND = BUILTIN_REGISTRY["dind"]


class DindTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.dind_dir = self.base / "dind" / "my-ws"
        self.dind_dir.mkdir(parents=True)
        self.global_configurations = {"dind": DindGlobalConfiguration(root=self.base / "dind")}

    def bind_socket(self, path):
        server = self.enterContext(socket.socket(socket.AF_UNIX))
        server.bind(str(path))


class DindGlobalConfigurationTest(unittest.TestCase):
    def test_the_configuration_gives_the_root(self):
        parse = _DIND.global_configuration_parser()
        self.assertEqual(
            parse({"root": "/run/dockerbot"}, context="configurations.dind"),
            DindGlobalConfiguration(root=Path("/run/dockerbot")),
        )

    def test_the_feature_takes_no_configuration_in_a_flavor(self):
        self.assertIsNone(_DIND.flavor_configuration_parser())

    def test_rejects_an_unknown_key(self):
        parse = _DIND.global_configuration_parser()
        with self.assertRaisesRegex(CommandError, r"configurations\.dind has unknown keys: 'sock'"):
            parse({"root": "/run/dockerbot", "sock": "/a"}, context="configurations.dind")


class DindContainerRecipeTest(DindTestCase):
    def contribute(self, *, workspace_name="my-ws", global_configurations=None):
        return _DIND.container_recipe().contribute(
            RecipeSpec(
                workspace_name=workspace_name,
                container_root=f"/workspaces/{workspace_name}",
                container_home="/home/dev",
                host_home=None,
                flavor_configurations={},
                global_configurations=(
                    self.global_configurations
                    if global_configurations is None
                    else global_configurations
                ),
                integrations=(),
            )
        )

    def test_the_recipe_mounts_the_directory_of_the_dind_and_sets_docker_host(self):
        contribution = self.contribute()
        self.assertEqual(
            [(mount.source, mount.target, mount.read_only) for mount in contribution.bind_mounts],
            [(self.dind_dir, "/run/dind", False)],
        )
        self.assertEqual(
            {
                BUILTIN_REGISTRY.env_ledger[handle].env_name: value
                for handle, value in contribution.env.items()
            },
            {"DOCKER_HOST": "unix:///run/dind/docker.sock"},
        )

    def test_the_recipe_requires_the_configuration_of_dind(self):
        with self.assertRaisesRegex(
            CommandError,
            "workspace my-ws has the feature dind, but the global scope has no configuration of"
            " dind",
        ):
            self.contribute(global_configurations={})

    def test_the_recipe_requires_the_directory_of_the_dind_of_the_workspace(self):
        with self.assertRaisesRegex(
            CommandError,
            r"other does not exist\. Start the dind of workspace other on the host first\.",
        ):
            self.contribute(workspace_name="other")


class DindCleanupTest(DindTestCase):
    def run_cleanup(self, *, global_configurations=None):
        _DIND.cleanup().run(
            CleanupSpec(
                workspace_name="my-ws",
                global_configurations=(
                    self.global_configurations
                    if global_configurations is None
                    else global_configurations
                ),
                timeout_in_seconds=5,
            )
        )

    def test_the_cleanup_stops_the_containers_on_the_dind_of_the_workspace(self):
        self.bind_socket(self.dind_dir / "docker.sock")
        with mock.patch(
            "subprocess.run", side_effect=[completed(stdout="a\n"), completed()]
        ) as run:
            self.run_cleanup()
        self.assertEqual(run.call_args_list[1].args[0][3:], ["stop", "--", "a"])
        self.assertEqual(run.call_args_list[1].kwargs["timeout"], 5)

    def test_the_cleanup_requires_the_configuration_of_dind(self):
        with (
            mock.patch("subprocess.run") as run,
            self.assertRaisesRegex(CommandError, "the global scope has no configuration of dind"),
        ):
            self.run_cleanup(global_configurations={})
        run.assert_not_called()


class StopDindContainersTest(DindTestCase):
    def test_docker_reaches_the_opened_socket_through_its_descriptor(self):
        self.bind_socket(self.dind_dir / "docker.sock")
        with mock.patch(
            "subprocess.run", side_effect=[completed(stdout="a\nb\n"), completed()]
        ) as run:
            stop_dind_containers(
                global_configurations=self.global_configurations,
                workspace_name="my-ws",
                timeout_in_seconds=5,
            )
        for call in run.call_args_list:
            (socket_fd,) = call.kwargs["pass_fds"]
            self.assertEqual(
                call.args[0][:3], ["docker", "-H", f"unix:///proc/self/fd/{socket_fd}"]
            )
            self.assertTrue(call.kwargs["start_new_session"])
        self.assertEqual(run.call_args_list[0].args[0][3:], ["ps", "-q"])
        self.assertEqual(run.call_args_list[1].args[0][3:], ["stop", "--", "a", "b"])

    def test_stops_nothing_when_no_container_runs(self):
        self.bind_socket(self.dind_dir / "docker.sock")
        with mock.patch("subprocess.run", return_value=completed(stdout="")) as run:
            stop_dind_containers(
                global_configurations=self.global_configurations,
                workspace_name="my-ws",
                timeout_in_seconds=5,
            )
        run.assert_called_once()

    def test_refuses_a_link_to_another_socket(self):
        self.bind_socket(self.base / "host.sock")
        (self.dind_dir / "docker.sock").symlink_to(self.base / "host.sock")
        with (
            mock.patch("subprocess.run") as run,
            self.assertRaisesRegex(CommandError, "docker.sock is not a socket"),
        ):
            stop_dind_containers(
                global_configurations=self.global_configurations,
                workspace_name="my-ws",
                timeout_in_seconds=5,
            )
        run.assert_not_called()

    def test_reports_a_missing_socket(self):
        with (
            mock.patch("subprocess.run") as run,
            self.assertRaisesRegex(
                CommandError,
                "cannot open .*docker.sock.*Start the dind of workspace my-ws, or restart it",
            ),
        ):
            stop_dind_containers(
                global_configurations=self.global_configurations,
                workspace_name="my-ws",
                timeout_in_seconds=5,
            )
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
