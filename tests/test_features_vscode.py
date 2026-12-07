import contextlib
import json
import os
import re
import subprocess
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest import mock

from normalbox import HOSTTOOLS_ROOT, images
from normalbox.builtin_registry import BUILTIN_REGISTRY
from normalbox.features.base import LayerSpec, RecipeSpec
from normalbox.features.claude import ClaudeFlavorConfiguration
from normalbox.features.vscode import feature, harness, serve_web
from normalbox.features.vscode.feature import (
    VscodeApp,
    VscodeFlavorConfiguration,
    VscodeImageLayer,
    VscodeIntegration,
    collect_vscode_extensions,
    find_vscode_flavor_configuration,
)
from normalbox.features.vscode.release import VscodeRelease
from normalbox.flavor import Flavor
from normalbox.guest_config import GuestConfig
from normalbox.workspace import Workspace
from tests.docker_build_fixtures import (
    RELEASE,
    assert_declares_every_build_arg,
    with_check_call,
)
from tests.feature_fixtures import PlainOther
from tests.grant_fixtures import make_grant

LAYER_SOURCE_DIR = HOSTTOOLS_ROOT / "image" / "features" / "vscode"
LAYER_DOCKERFILE = LAYER_SOURCE_DIR / "Dockerfile"
APP_SCRIPT_NAME = "app.sh"
# VS Code 1.148.0, so that the build of the layer can download its CLI. The
# hash is sha256hash of
# https://update.code.visualstudio.com/api/versions/commit:661626d0e72f97806550790a98fb87116c9db825/cli-alpine-x64/stable
REAL_RELEASE = VscodeRelease(
    commit="661626d0e72f97806550790a98fb87116c9db825",
    cli_sha256="2b31f4889230c5a70eeba92ff94c90a448c6c20f831c6aa542c89423b25496ae",
)


class FirstVscodeIntegration(VscodeIntegration):
    source = "first"
    extensions = ("first.one", "shared.one")


class SecondVscodeIntegration(VscodeIntegration):
    source = "second"
    extensions = ("second.one",)


class FindVscodeConfigurationTest(unittest.TestCase):
    def test_returns_the_configuration_of_vscode(self):
        vscode = VscodeFlavorConfiguration(settings={"editor.fontSize": 14})
        configurations = {"vscode": vscode, "claude": ClaudeFlavorConfiguration()}
        self.assertIs(find_vscode_flavor_configuration(configurations), vscode)

    def test_returns_the_default_configuration_without_one_of_vscode(self):
        configurations = {"claude": ClaudeFlavorConfiguration()}
        self.assertEqual(
            find_vscode_flavor_configuration(configurations), VscodeFlavorConfiguration()
        )


class VscodeFeatureTest(unittest.TestCase):
    def test_integrated_features_come_from_the_configuration_of_vscode(self):
        configurations = {"vscode": VscodeFlavorConfiguration(features=frozenset({"claude"}))}
        self.assertEqual(
            BUILTIN_REGISTRY["vscode"].integrated_feature_names_by_key(configurations),
            {"features": frozenset({"claude"})},
        )
        self.assertEqual(
            BUILTIN_REGISTRY["vscode"].integrated_feature_names_by_key({}),
            {"features": frozenset()},
        )


@contextlib.contextmanager
def selecting(release):
    """Makes the layer of vscode select `release`, and gives the mock of the selection."""
    with mock.patch.object(feature, "select_vscode_release", return_value=release) as select:
        yield select


def context_files(spec):
    """Returns the files of the context of the layer for `spec`, by name."""
    with tempfile.TemporaryDirectory() as directory_name:
        directory = Path(directory_name)
        VscodeImageLayer().write_context(directory=directory, spec=spec)
        return {path.name: path.read_bytes() for path in directory.iterdir()}


def configuration_defaults(configurations):
    """Returns the defaults of the settings in the harness of the context for `configurations`."""
    files = context_files(LayerSpec(flavor_configurations=configurations, global_configurations={}))
    with tempfile.TemporaryDirectory() as directory_name:
        vsix = Path(directory_name) / harness.VSIX_FILE_NAME
        vsix.write_bytes(files[harness.VSIX_FILE_NAME])
        with zipfile.ZipFile(vsix) as archive:
            package = json.loads(archive.read("extension/package.json"))
    return package["contributes"]["configurationDefaults"]


class VscodeImageLayerTest(unittest.TestCase):
    def test_the_feature_has_the_layer(self):
        self.assertIsInstance(BUILTIN_REGISTRY["vscode"].image_layer(), VscodeImageLayer)

    def test_the_context_holds_the_dockerfile_the_script_of_the_app_and_the_harness(self):
        files = context_files(LayerSpec(flavor_configurations={}, global_configurations={}))
        self.assertEqual(set(files), {"Dockerfile", harness.VSIX_FILE_NAME, APP_SCRIPT_NAME})
        self.assertEqual(files["Dockerfile"], LAYER_DOCKERFILE.read_bytes())
        self.assertEqual(files[APP_SCRIPT_NAME], (LAYER_SOURCE_DIR / APP_SCRIPT_NAME).read_bytes())

    def test_the_build_args_give_the_selected_release(self):
        with selecting(RELEASE) as select:
            args = VscodeImageLayer().build_args(
                LayerSpec(flavor_configurations={}, global_configurations={})
            )
        select.assert_called_once_with()
        self.assertEqual(
            args,
            {
                "VSCODE_COMMIT": RELEASE.commit,
                "VSCODE_CLI_URL": RELEASE.cli_url,
                "VSCODE_CLI_SHA256": RELEASE.cli_sha256,
                "HARNESS_ID": "normalbox.harness",
            },
        )

    def test_the_harness_gives_the_settings_of_vscode_in_the_flavor(self):
        configurations = {
            "vscode": VscodeFlavorConfiguration(settings={"claudeCode.useTerminal": True})
        }
        self.assertEqual(
            configuration_defaults(configurations),
            {
                "terminal.integrated.enableKittyKeyboardProtocol": False,
                "terminal.integrated.rightClickBehavior": "nothing",
                "claudeCode.useTerminal": True,
            },
        )

    def test_the_harness_gives_only_its_defaults_without_a_configuration_of_vscode(self):
        self.assertEqual(
            configuration_defaults({}),
            {
                "terminal.integrated.enableKittyKeyboardProtocol": False,
                "terminal.integrated.rightClickBehavior": "nothing",
            },
        )

    def test_the_dockerfile_declares_every_build_arg_of_the_command(self):
        ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))
        with (
            selecting(RELEASE),
            images.layer_build_commands(
                ws=ws,
                config=GuestConfig(),
                global_configurations={},
                image_layers=(VscodeImageLayer(),),
                no_cache=False,
            ) as commands,
        ):
            assert_declares_every_build_arg(
                test=self, dockerfile_text=LAYER_DOCKERFILE.read_text(), command=commands[0]
            )

    def test_the_feature_reserves_each_variable_that_the_dockerfile_sets(self):
        names = set(re.findall(r"^ENV (\w+)=", LAYER_DOCKERFILE.read_text(), re.MULTILINE))
        reserved = {
            entry.env_name
            for entry in BUILTIN_REGISTRY.env_ledger.values()
            if entry.feature_name == "vscode"
        }
        self.assertEqual(names, {"NORMALBOX_VSCODE_COMMIT", "NORMALBOX_VSCODE_HARNESS_ID"})
        self.assertLessEqual(names, reserved)


class VscodeAppTest(unittest.TestCase):
    def test_the_feature_has_the_app(self):
        self.assertIsInstance(BUILTIN_REGISTRY["vscode"].app(), VscodeApp)

    def test_the_command_runs_the_script_that_the_layer_installs(self):
        (installed,) = re.findall(
            rf"^COPY .*\b{re.escape(APP_SCRIPT_NAME)} (\S+)$",
            LAYER_DOCKERFILE.read_text(),
            re.MULTILINE,
        )
        self.assertEqual(VscodeApp().command(), (installed,))

    def test_the_urls_are_those_of_serve_web(self):
        app = VscodeApp()
        self.assertEqual(app.window_url(47100), "http://localhost:47100/")
        self.assertEqual(app.token_url(port=47100, token="t"), "http://localhost:47100/?tkn=t")

    def test_the_check_of_the_response_gives_the_port_and_the_token_to_serve_web(self):
        with mock.patch.object(serve_web, "responds", return_value=True) as responds:
            self.assertTrue(VscodeApp().responds(port=47100, token="t"))
        responds.assert_called_once_with(port=47100, token="t")


class VscodeContainerRecipeTest(unittest.TestCase):
    def contribute(self, *, configurations=None, integrations=()):
        return (
            BUILTIN_REGISTRY["vscode"]
            .container_recipe()
            .contribute(
                RecipeSpec(
                    workspace_name="ws",
                    container_root="/workspaces/ws",
                    container_home="/home/dev",
                    host_home=None,
                    flavor_configurations=configurations or {},
                    global_configurations={},
                    integrations=integrations,
                )
            )
        )

    def test_the_recipe_gives_the_volumes_of_the_cli_and_the_server(self):
        self.assertEqual(
            dict(self.contribute().volumes),
            {"vscode-cli": "/home/dev/.vscode/cli", "vscode-server": "/home/dev/.vscode-server"},
        )

    def test_the_recipe_sets_the_extensions_of_the_integrations_and_of_the_configuration(self):
        contribution = self.contribute(
            configurations={"vscode": VscodeFlavorConfiguration(extensions=("configured.one",))},
            integrations=(FirstVscodeIntegration(), PlainOther()),
        )
        self.assertEqual(
            {
                BUILTIN_REGISTRY.env_ledger[handle].env_name: value
                for handle, value in contribution.env.items()
            },
            {"NORMALBOX_VSCODE_EXTENSIONS": "first.one shared.one configured.one"},
        )


class CollectVscodeExtensionsTest(unittest.TestCase):
    def test_lists_the_extensions_of_the_integrations_and_then_of_the_configuration(self):
        configurations = {
            "vscode": VscodeFlavorConfiguration(extensions=("configured.one", "shared.one"))
        }
        self.assertEqual(
            collect_vscode_extensions(
                integrations=[FirstVscodeIntegration(), SecondVscodeIntegration()],
                flavor_configurations=configurations,
            ),
            ("first.one", "shared.one", "second.one", "configured.one", "shared.one"),
        )

    def test_ignores_an_integration_with_another_feature(self):
        self.assertEqual(
            collect_vscode_extensions(integrations=[PlainOther()], flavor_configurations={}), ()
        )


# The base image needs the commands that the layer runs.
BASE_DOCKERFILE = """\
FROM debian:trixie-slim
ARG BASE_UID
RUN apt-get update -qq && apt-get install -y -qq curl ca-certificates >/dev/null \\
    && useradd -m -u "$BASE_UID" dev
USER dev
"""
VOLUME_DIRS = {".vscode": "755", ".vscode/cli": "755", ".vscode-server": "755"}


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to build images with Docker and the network",
)
class BuildVscodeLayerTest(unittest.TestCase):
    @classmethod
    def build_layer(cls, *, release, check_only=False):
        """Builds the layer of vscode with `release`, and returns the result.

        With `check_only`, the build only checks the Dockerfile.
        """
        with (
            selecting(release),
            images.layer_build_commands(
                ws=cls.ws,
                config=GuestConfig(user="dev"),
                global_configurations={},
                image_layers=(VscodeImageLayer(),),
                no_cache=False,
            ) as commands,
        ):
            command = with_check_call(commands[0]) if check_only else commands[0]
            return subprocess.run(command, text=True, capture_output=True)

    @classmethod
    def setUpClass(cls):
        flavor = Flavor(
            app_name="vscode",
            configurations={"vscode": VscodeFlavorConfiguration(settings={"a": 1})},
        )
        cls.ws = Workspace(
            make_grant(name=f"test-{uuid.uuid4().hex[:12]}", path=Path("/w"), flavor=flavor)
        )
        cls.layer_image = images.feature_image_name(ws=cls.ws, index=0)
        for image_name in (images.base_image_name(cls.ws), cls.layer_image):
            cls.addClassCleanup(
                subprocess.run, ["docker", "rmi", "-f", image_name], capture_output=True
            )
        subprocess.run(
            ["docker", "build", "-q", "-t", images.base_image_name(cls.ws)]
            + ["--build-arg", f"BASE_UID={os.getuid()}", "-"],
            input=BASE_DOCKERFILE,
            text=True,
            capture_output=True,
            check=True,
        )
        cls.result = cls.build_layer(release=REAL_RELEASE)

    def run_shell(self, script):
        """Returns the output of `script`, which runs in the image of the layer."""
        return subprocess.run(
            ["docker", "run", "--rm", self.layer_image, "sh", "-c", script],
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    def test_passes_the_build_checks(self):
        result = self.build_layer(release=REAL_RELEASE, check_only=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ends_as_the_user(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        self.assertEqual(self.run_shell("id -un"), "dev\n")

    def test_installs_the_cli_of_the_release(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        output = self.run_shell('echo "$NORMALBOX_VSCODE_COMMIT"; code --version').splitlines()
        self.assertEqual(output[0], REAL_RELEASE.commit)
        self.assertIn(f"(commit {REAL_RELEASE.commit})", output[1])

    def test_installs_the_harness_with_its_id(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        output = self.run_shell(
            'echo "$NORMALBOX_VSCODE_HARNESS_ID";'
            " test -f /usr/local/lib/normalbox/vscode/harness.vsix && echo ok"
        )
        self.assertEqual(output, "normalbox.harness\nok\n")

    def test_gives_the_user_the_mount_points_of_the_volumes(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        script = 'cd /home/dev && stat -c "%U %a %n" ' + " ".join(VOLUME_DIRS)
        output = self.run_shell(script).splitlines()
        self.assertEqual(output, [f"dev {VOLUME_DIRS[name]} {name}" for name in VOLUME_DIRS])

    def test_stops_when_the_cli_has_another_hash(self):
        result = self.build_layer(
            release=VscodeRelease(commit=REAL_RELEASE.commit, cli_sha256="0" * 64)
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"the CLI of VS Code {REAL_RELEASE.commit} does not have", result.stderr)


if __name__ == "__main__":
    unittest.main()
