import contextlib
import os
import socket
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from normalbox import HOSTTOOLS_ROOT
from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.errors import CommandError
from normalbox.features import ssh
from normalbox.features.base import BindMount, RecipeSpec, WorkspaceVolumeMount
from normalbox.features.ssh import (
    SshGlobalConfiguration,
    SshImageLayer,
)
from normalbox.guest_config import GuestConfig
from normalbox.parsing import MissingKey
from normalbox.trust import parse_trust
from normalbox.workspace import Workspace
from tests.dev_user_image_fixtures import build_dev_user_image, dev_user_dockerfile
from tests.docker_build_fixtures import (
    assert_declares_every_build_arg,
    base_image_name,
    feature_layer_build_command,
    layer_image_name,
    with_check_call,
)
from tests.docker_client_fixtures import TEST_DOCKER_CLIENT
from tests.grant_fixtures import make_grant
from tests.trust_fixtures import scope_builtin_feature_globally
from tests.yaml_fixtures import yaml_document

LAYER_DOCKERFILE = HOSTTOOLS_ROOT / "normalbox" / "features" / "ssh" / "image" / "Dockerfile"


def _scope_globally(config):
    return scope_builtin_feature_globally("ssh", config=config)


def _scope_to_flavor(config, *, agents=None):
    return _scope_globally({} if agents is None else {"agents": agents}).scope_to_flavor(
        config=config, context="flavors.f.configurations.ssh"
    )


def _trust_with_ssh(configurations):
    return yaml_document(
        {
            "configurations": configurations,
            "flavors": {
                "f": {
                    "app": "vscode",
                    "features": ["ssh"],
                    "configurations": {"ssh": {"agent": "ai"}},
                }
            },
        }
    )


class SshConfigurationTest(unittest.TestCase):
    def test_the_global_configuration_gives_the_agents_by_name(self):
        self.assertEqual(
            _scope_globally({"agents": {"ai": "/run/ai.sock", "ci": "/run/ci.sock"}}).configuration,
            SshGlobalConfiguration(agents={"ai": Path("/run/ai.sock"), "ci": Path("/run/ci.sock")}),
        )

    def test_the_flavor_configuration_gives_the_socket_of_the_agent(self):
        self.assertEqual(
            _scope_to_flavor(
                {"agent": "ai"}, agents={"ai": "/run/ai.sock", "ci": "/run/ci.sock"}
            ).agent_socket,
            Path("/run/ai.sock"),
        )

    def test_a_flavor_configuration_without_the_agent_records_the_missing_key(self):
        self.assertEqual(
            _scope_to_flavor({}).agent_socket,
            MissingKey(context="flavors.f.configurations.ssh", key="agent"),
        )

    def test_a_configuration_without_the_agents_records_the_missing_key(self):
        self.assertEqual(
            _scope_globally({}).configuration,
            SshGlobalConfiguration(agents=MissingKey(context="configurations.ssh", key="agents")),
        )

    def test_the_agents_are_read_only(self):
        configuration = SshGlobalConfiguration(agents={"ai": Path("/run/ai.sock")})
        with self.assertRaises(TypeError):
            configuration.agents["ci"] = Path("/run/ci.sock")

    def test_rejects_invalid_configurations(self):
        global_cases = {
            "agents not a mapping": (
                {"agents": ["/run/ai.sock"]},
                r"^configurations\.ssh\.agents must be a mapping",
            ),
            "agent name in capitals": (
                {"agents": {"AI": "/run/ai.sock"}},
                r"^configurations\.ssh\.agents has the name 'AI'",
            ),
            "relative socket": (
                {"agents": {"ai": "ai.sock"}},
                r"^configurations\.ssh\.agents\.ai must be an absolute path",
            ),
            "unknown key in the global scope": (
                {"agents": {}, "agent": "ai"},
                "has unknown keys: 'agent'",
            ),
        }
        for label, (value, message) in global_cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                _scope_globally(value)
        flavor_cases = {
            "agent not a string": (
                {"agent": ["ai"]},
                r"^flavors\.f\.configurations\.ssh\.agent must be a string",
            ),
            "unknown key in a flavor": (
                {"agent": "ai", "agents": {}},
                "has unknown keys: 'agents'",
            ),
        }
        for label, (value, message) in flavor_cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                _scope_to_flavor(value, agents={"ai": "/run/ai.sock"})


class SshScopeToFlavorTest(unittest.TestCase):
    def test_accepts_an_agent_that_the_global_scope_defines(self):
        trust = parse_trust(
            _trust_with_ssh({"ssh": {"agents": {"ai": "/run/ai.sock"}}}),
            unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        )
        self.assertEqual(
            trust.global_scoped_feature_registry["ssh"].configuration.agents,
            {"ai": Path("/run/ai.sock")},
        )

    def test_rejects_an_agent_that_the_global_scope_does_not_define(self):
        with self.assertRaisesRegex(
            CommandError,
            r"^flavors\.f\.configurations\.ssh\.agent has the name 'ai', which the agents in"
            " the global scope do not define$",
        ):
            parse_trust(
                _trust_with_ssh({"ssh": {"agents": {"ci": "/run/ci.sock"}}}),
                unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
            )

    def test_a_flavor_that_names_an_agent_requires_the_agents_of_the_global_scope(self):
        with self.assertRaisesRegex(
            CommandError, r"^configurations\.ssh must have the keys: agents$"
        ):
            parse_trust(_trust_with_ssh({}), unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)

    def test_accepts_a_flavor_that_names_no_agent(self):
        trust = parse_trust(
            yaml_document(
                {
                    "flavors": {"f": {"app": "vscode", "configurations": {"ssh": {}}}},
                    "workspaces": {"ws": {"path": "/a", "flavor": "f"}},
                }
            ),
            unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        )
        self.assertEqual(
            trust.workspaces["ws"].flavor.flavor_scoped_feature_registry["ssh"].agent_socket,
            MissingKey(context="flavors.f.configurations.ssh", key="agent"),
        )


class SshContainerRecipeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.agent = self.base / "ai.sock"
        self.warn = mock.Mock()

    def bind_agent(self):
        listener = self.enterContext(socket.socket(socket.AF_UNIX))
        listener.bind(os.fspath(self.agent))

    def contribute(self, *, config=None):
        feature = _scope_to_flavor(
            {"agent": "ai"} if config is None else config, agents={"ai": str(self.agent)}
        )
        return feature.container_recipe().contribute(
            RecipeSpec(
                workspace_name="my-ws",
                container_root="/workspaces/my-ws",
                container_home="/home/dev",
                runtime_dir=self.base / "features" / "ssh",
                warn=self.warn,
                integrations=(),
                docker_client=TEST_DOCKER_CLIENT,
            )
        )

    def test_the_recipe_mounts_the_filter_with_ssh_auth_sock_and_keeps_ssh_in_a_volume(self):
        self.bind_agent()
        with mock.patch.object(ssh, "AgentFilter") as agent_filter:
            contribution = self.contribute()
        filter_socket = self.base / "features" / "ssh" / "agent.sock"
        self.assertEqual(
            contribution.mounts,
            (
                WorkspaceVolumeMount(name="dotssh", target="/home/dev/.ssh"),
                BindMount(source=filter_socket, target="/run/normalbox/ssh-agent.sock"),
            ),
        )
        self.assertEqual(contribution.workers, (agent_filter.return_value,))
        agent_filter.assert_called_once_with(
            exposed=filter_socket, original=self.agent, warn=self.warn
        )
        self.assertEqual(
            {
                BUILTIN_UNSCOPED_REGISTRY.env_ledger[handle].env_name: value
                for handle, value in contribution.env.items()
            },
            {"SSH_AUTH_SOCK": "/run/normalbox/ssh-agent.sock"},
        )
        self.assertEqual(contribution.warnings, ())

    def test_the_recipe_requires_the_agent(self):
        with self.assertRaisesRegex(
            CommandError, r"^flavors\.f\.configurations\.ssh must have the keys: agent$"
        ):
            self.contribute(config={})

    def test_the_recipe_requires_a_socket(self):
        cases = {"missing file": lambda: None, "regular file": lambda: self.agent.write_text("")}
        for label, create in cases.items():
            with self.subTest(label):
                self.agent.unlink(missing_ok=True)
                create()
                with self.assertRaisesRegex(
                    CommandError, f"the agent {str(self.agent)!r} of ssh is not a socket"
                ):
                    self.contribute()


class SshImageLayerTest(unittest.TestCase):
    def test_the_feature_has_the_layer(self):
        self.assertIsInstance(_scope_to_flavor({}).image_layer(), SshImageLayer)

    def test_the_context_holds_only_the_dockerfile_of_the_layer(self):
        with tempfile.TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            SshImageLayer().write_context(directory=directory)
            self.assertEqual([path.name for path in directory.iterdir()], ["Dockerfile"])
            self.assertEqual((directory / "Dockerfile").read_text(), LAYER_DOCKERFILE.read_text())

    def test_the_dockerfile_declares_every_build_arg_of_the_command(self):
        ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))
        with feature_layer_build_command(
            ws=ws,
            config=GuestConfig(),
            image_layers=(SshImageLayer(),),
        ) as command:
            assert_declares_every_build_arg(
                test=self, dockerfile_text=LAYER_DOCKERFILE.read_text(), command=command
            )


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to build images with Docker",
)
class BuildSshLayerTest(unittest.TestCase):
    @classmethod
    @contextlib.contextmanager
    def layer_command(cls):
        with feature_layer_build_command(
            ws=cls.ws,
            config=GuestConfig(user="dev"),
            image_layers=(SshImageLayer(),),
        ) as command:
            yield command

    @classmethod
    def setUpClass(cls):
        cls.ws = Workspace(make_grant(name=f"test-{uuid.uuid4().hex[:12]}", path=Path("/w")))
        cls.layer_image = layer_image_name(cls.ws)
        for image_name in (base_image_name(cls.ws), cls.layer_image):
            cls.addClassCleanup(
                subprocess.run, ["docker", "rmi", "-f", image_name], capture_output=True
            )
        build_dev_user_image(base_image_name(cls.ws), dockerfile=dev_user_dockerfile("USER dev"))
        with cls.layer_command() as command:
            cls.result = subprocess.run(command, text=True, capture_output=True)

    def run_shell(self, script):
        return subprocess.run(
            ["docker", "run", "--rm", self.layer_image, "sh", "-c", script],
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    def test_passes_the_build_checks(self):
        with self.layer_command() as command:
            result = subprocess.run(with_check_call(command), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_the_layer_ends_as_the_user(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        self.assertEqual(self.run_shell("id -un"), "dev\n")

    def test_the_image_has_an_empty_ssh_of_the_user(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        self.assertEqual(
            self.run_shell('cd /home/dev && find .ssh | xargs stat -c "%U %a %n"'),
            "dev 700 .ssh\n",
        )


if __name__ == "__main__":
    unittest.main()
