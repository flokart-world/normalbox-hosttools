import contextlib
import json
import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

from normalbox import HOSTTOOLS_ROOT, images
from normalbox.builtin_registry import BUILTIN_REGISTRY
from normalbox.features.base import LayerSpec, RecipeSpec
from normalbox.features.claude import (
    ClaudeFlavorConfiguration,
    ClaudeImageLayer,
)
from normalbox.flavor import Flavor
from normalbox.guest_config import GuestConfig
from normalbox.workspace import Workspace
from tests.docker_build_fixtures import (
    assert_declares_every_build_arg,
    with_check_call,
)
from tests.grant_fixtures import make_grant

LAYER_DOCKERFILE = HOSTTOOLS_ROOT / "image" / "features" / "claude" / "Dockerfile"


def context_files(configurations):
    """Returns the files of the context of the layer for `configurations`, by name."""
    with tempfile.TemporaryDirectory() as directory_name:
        directory = Path(directory_name)
        ClaudeImageLayer().write_context(
            directory=directory,
            spec=LayerSpec(flavor_configurations=configurations, global_configurations={}),
        )
        return {path.name: path.read_text() for path in directory.iterdir()}


class ClaudeContainerRecipeTest(unittest.TestCase):
    def test_the_recipe_sets_the_variable_that_the_feature_reserved(self):
        contribution = (
            BUILTIN_REGISTRY["claude"]
            .container_recipe()
            .contribute(
                RecipeSpec(
                    workspace_name="ws",
                    container_root="/workspaces/ws",
                    container_home="/home/dev",
                    host_home=None,
                    flavor_configurations={},
                    global_configurations={},
                    integrations=(),
                )
            )
        )
        self.assertEqual(
            {
                BUILTIN_REGISTRY.env_ledger[handle].env_name: value
                for handle, value in contribution.env.items()
            },
            {"CLAUDE_CONFIG_DIR": "/home/dev/.claude"},
        )


class ClaudeImageLayerTest(unittest.TestCase):
    def test_the_feature_has_the_layer(self):
        self.assertIsInstance(BUILTIN_REGISTRY["claude"].image_layer(), ClaudeImageLayer)

    def test_the_layer_has_no_build_args_of_its_own(self):
        self.assertEqual(
            ClaudeImageLayer().build_args(
                LayerSpec(flavor_configurations={}, global_configurations={})
            ),
            {},
        )

    def test_the_context_holds_the_dockerfile_of_the_layer(self):
        files = context_files({})
        self.assertEqual(sorted(files), [".claude.json", "Dockerfile", "settings.json"])
        self.assertEqual(files["Dockerfile"], LAYER_DOCKERFILE.read_text())

    def test_claude_json_has_the_global_settings_over_the_defaults(self):
        configuration = ClaudeFlavorConfiguration(
            global_settings={"leftArrowOpensAgents": False, "copyOnSelect": True}
        )
        self.assertEqual(
            json.loads(context_files({"claude": configuration})[".claude.json"]),
            {"copyOnSelect": True, "installMethod": "native", "leftArrowOpensAgents": False},
        )

    def test_claude_json_has_only_the_defaults_without_a_configuration_of_claude(self):
        self.assertEqual(
            json.loads(context_files({})[".claude.json"]),
            {"copyOnSelect": False, "installMethod": "native"},
        )

    def test_settings_json_has_the_user_settings(self):
        configuration = ClaudeFlavorConfiguration(user_settings={"model": "opus"})
        self.assertEqual(
            json.loads(context_files({"claude": configuration})["settings.json"]),
            {"model": "opus"},
        )

    def test_settings_json_is_empty_without_user_settings(self):
        self.assertEqual(json.loads(context_files({})["settings.json"]), {})

    def test_the_files_do_not_depend_on_the_order_of_the_settings(self):
        settings = {"a": 1, "b": 2}
        reversed_settings = dict(reversed(settings.items()))
        for name in ("global_settings", "user_settings"):
            with self.subTest(name):
                self.assertEqual(
                    context_files({"claude": ClaudeFlavorConfiguration(**{name: settings})}),
                    context_files(
                        {"claude": ClaudeFlavorConfiguration(**{name: reversed_settings})}
                    ),
                )

    def test_the_dockerfile_declares_every_build_arg_of_the_command(self):
        ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))
        with images.layer_build_commands(
            ws=ws,
            config=GuestConfig(),
            global_configurations={},
            image_layers=(ClaudeImageLayer(),),
            no_cache=False,
        ) as commands:
            assert_declares_every_build_arg(
                test=self, dockerfile_text=LAYER_DOCKERFILE.read_text(), command=commands[0]
            )


# Mimics the installer of Claude Code 2.1.337. It writes the configuration
# with a generated ID and a backup of it, leaves the directory of the
# downloads, and puts the program in ~/.local/bin.
FAKE_INSTALLER = """\
#!/bin/bash
set -eu
mkdir -p "$HOME/.claude/downloads" "$HOME/.local/bin" "$CLAUDE_CONFIG_DIR/backups"
echo '{"userID": "generated"}' >"$CLAUDE_CONFIG_DIR/.claude.json"
cp "$CLAUDE_CONFIG_DIR/.claude.json" "$CLAUDE_CONFIG_DIR/backups/"
printf '#!/bin/sh\\necho "1.0.0 (Claude Code)"\\n' >"$HOME/.local/bin/claude"
chmod 755 "$HOME/.local/bin/claude"
"""
# Replaces curl. It gives the fake installer for the URL of the installer and
# fails for any other URL, so that the build uses no network.
FAKE_CURL = """\
#!/bin/sh
output=
previous=
for arg in "$@"; do
    [ "$previous" != -o ] || output=$arg
    previous=$arg
done
case " $* " in
    *" https://claude.ai/install.sh "*) exec cp /usr/local/lib/fake-install.sh "$output" ;;
esac
echo "fake curl: unexpected request: $*" >&2
exit 1
"""
BASE_DOCKERFILE = """\
FROM debian:trixie-slim
ARG BASE_UID
COPY curl /usr/local/bin/curl
COPY install.sh /usr/local/lib/fake-install.sh
RUN chmod 755 /usr/local/bin/curl && useradd -m -u "$BASE_UID" dev
USER dev
"""


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to build images with Docker",
)
class BuildClaudeLayerTest(unittest.TestCase):
    @classmethod
    @contextlib.contextmanager
    def layer_command(cls):
        """Gives the command that builds the layer of claude."""
        with images.layer_build_commands(
            ws=cls.ws,
            config=GuestConfig(user="dev"),
            global_configurations={},
            image_layers=(ClaudeImageLayer(),),
            no_cache=False,
        ) as commands:
            yield commands[0]

    @classmethod
    def setUpClass(cls):
        flavor = Flavor(
            app_name="vscode",
            configurations={
                "claude": ClaudeFlavorConfiguration(
                    global_settings={"a": 1}, user_settings={"b": 2}
                )
            },
        )
        cls.ws = Workspace(
            make_grant(name=f"test-{uuid.uuid4().hex[:12]}", path=Path("/w"), flavor=flavor)
        )
        cls.layer_image = images.feature_image_name(ws=cls.ws, index=0)
        for image_name in (images.base_image_name(cls.ws), cls.layer_image):
            cls.addClassCleanup(
                subprocess.run, ["docker", "rmi", "-f", image_name], capture_output=True
            )
        with tempfile.TemporaryDirectory() as context_dir_name:
            context_dir = Path(context_dir_name)
            (context_dir / "Dockerfile").write_text(BASE_DOCKERFILE)
            (context_dir / "curl").write_text(FAKE_CURL)
            (context_dir / "install.sh").write_text(FAKE_INSTALLER)
            subprocess.run(
                ["docker", "build", "-q", "-t", images.base_image_name(cls.ws)]
                + ["--build-arg", f"BASE_UID={os.getuid()}", str(context_dir)],
                capture_output=True,
                check=True,
            )
        with cls.layer_command() as command:
            cls.result = subprocess.run(command, text=True, capture_output=True)

    def run_shell(self, script):
        """Returns the output of `script`, which runs in the image of the layer."""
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

    def test_the_user_installs_claude_code(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        self.assertEqual(self.run_shell('stat -c "%U" /home/dev/.local/bin/claude'), "dev\n")

    def test_the_volume_gets_only_the_mount_points_and_the_initial_configuration(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        script = 'cd /home/dev && find .claude | sort | xargs stat -c "%U %a %n"'
        self.assertEqual(
            self.run_shell(script).splitlines(),
            [
                "dev 755 .claude",
                "dev 600 .claude/.claude.json",
                "dev 755 .claude/projects",
                "dev 644 .claude/settings.json",
            ],
        )
        self.assertEqual(
            json.loads(self.run_shell("cat /home/dev/.claude/.claude.json")),
            {"a": 1, "copyOnSelect": False, "installMethod": "native"},
        )
        self.assertEqual(
            json.loads(self.run_shell("cat /home/dev/.claude/settings.json")), {"b": 2}
        )
