import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox.builtin_registry import BUILTIN_REGISTRY
from normalbox.errors import CommandError
from normalbox.features.base import CleanupSpec, RecipeSpec
from normalbox.features.dind import DindGlobalConfiguration, stop_dind_containers
from normalbox.parsing import MissingKey
from tests.process_results import completed
from tests.trust_fixtures import scope_builtin_feature_globally


def _scope_globally(config):
    return scope_builtin_feature_globally("dind", config=config)


def _scope_to_flavor(global_config, *, config=None):
    """Returns dind with `global_config` in the global scope, and `config` in the flavor f."""
    return _scope_globally(global_config).scope_to_flavor(
        config={} if config is None else config, context="flavors.f.configurations.dind"
    )


class DindTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.dind_dir = self.base / "dind" / "my-ws"
        self.dind_dir.mkdir(parents=True)
        self.configuration = DindGlobalConfiguration(root=self.base / "dind")

    def config_value(self):
        """Returns the value in trust.yaml that gives self.configuration."""
        return {"root": str(self.configuration.root)}

    def bind_socket(self, path):
        server = self.enterContext(socket.socket(socket.AF_UNIX))
        server.bind(str(path))


class DindGlobalConfigurationTest(unittest.TestCase):
    def test_the_configuration_gives_the_root(self):
        self.assertEqual(
            _scope_globally({"root": "/run/dockerbot"}).configuration,
            DindGlobalConfiguration(root=Path("/run/dockerbot")),
        )

    def test_a_configuration_without_the_root_records_the_missing_key(self):
        self.assertEqual(
            _scope_globally({}).configuration,
            DindGlobalConfiguration(root=MissingKey(context="configurations.dind", key="root")),
        )

    def test_the_feature_takes_no_configuration_in_a_flavor(self):
        with self.assertRaisesRegex(
            CommandError,
            r"^flavors\.f\.configurations\.dind is not allowed, because feature dind has no"
            " settings in a flavor$",
        ):
            _scope_to_flavor({}, config={"root": "/run"})

    def test_rejects_an_unknown_key(self):
        with self.assertRaisesRegex(CommandError, r"configurations\.dind has unknown keys: 'sock'"):
            _scope_globally({"root": "/run/dockerbot", "sock": "/a"})


class DindContainerRecipeTest(DindTestCase):
    def contribute(self, *, workspace_name="my-ws", config=None):
        """Returns the contribution of dind with `config`, or with self.configuration by default."""
        feature = _scope_to_flavor(self.config_value() if config is None else config)
        return feature.container_recipe().contribute(
            RecipeSpec(
                workspace_name=workspace_name,
                container_root=f"/workspaces/{workspace_name}",
                container_home="/home/dev",
                host_home=None,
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

    def test_the_recipe_requires_the_root(self):
        with self.assertRaisesRegex(
            CommandError, r"^configurations\.dind must have the keys: root$"
        ):
            self.contribute(config={})

    def test_the_recipe_requires_the_directory_of_the_dind_of_the_workspace(self):
        with self.assertRaisesRegex(
            CommandError,
            r"other does not exist\. Start the DinD of workspace other on the host first\.",
        ):
            self.contribute(workspace_name="other")


class DindCleanupTest(DindTestCase):
    def run_cleanup(self, *, config=None):
        """Runs the cleanup of dind with `config`, or with self.configuration by default."""
        feature = _scope_globally(self.config_value() if config is None else config)
        feature.cleanup().run(CleanupSpec(workspace_name="my-ws", timeout_in_seconds=5))

    def test_the_cleanup_stops_the_containers_on_the_dind_of_the_workspace(self):
        self.bind_socket(self.dind_dir / "docker.sock")
        with mock.patch(
            "subprocess.run", side_effect=[completed(stdout="a\n"), completed()]
        ) as run:
            self.run_cleanup()
        self.assertEqual(run.call_args_list[1].args[0][3:], ["stop", "--", "a"])
        self.assertEqual(run.call_args_list[1].kwargs["timeout"], 5)

    def test_the_cleanup_requires_the_root(self):
        with (
            mock.patch("subprocess.run") as run,
            self.assertRaisesRegex(
                CommandError, r"^configurations\.dind must have the keys: root$"
            ),
        ):
            self.run_cleanup(config={})
        run.assert_not_called()


class StopDindContainersTest(DindTestCase):
    def test_docker_reaches_the_opened_socket_through_its_descriptor(self):
        self.bind_socket(self.dind_dir / "docker.sock")
        with mock.patch(
            "subprocess.run", side_effect=[completed(stdout="a\nb\n"), completed()]
        ) as run:
            stop_dind_containers(
                configuration=self.configuration,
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
                configuration=self.configuration,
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
                configuration=self.configuration,
                workspace_name="my-ws",
                timeout_in_seconds=5,
            )
        run.assert_not_called()

    def test_reports_a_missing_socket(self):
        with (
            mock.patch("subprocess.run") as run,
            self.assertRaisesRegex(
                CommandError,
                "cannot open .*docker.sock.*Start the DinD of workspace my-ws, or restart it",
            ),
        ):
            stop_dind_containers(
                configuration=self.configuration,
                workspace_name="my-ws",
                timeout_in_seconds=5,
            )
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
