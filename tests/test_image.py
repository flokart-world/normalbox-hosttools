import contextlib
import os
import re
import subprocess
import unittest
import uuid
from pathlib import Path
from typing import NamedTuple
from unittest import mock

from normalbox import image
from normalbox.config import Config
from normalbox.features.base import ImageLayer, LayerInputs
from normalbox.features.claude import ClaudeFlavorConfiguration
from normalbox.features.dind import DindGlobalConfiguration
from normalbox.flavors import Flavor
from normalbox.workspace import Workspace
from tests.dev_user_image_fixtures import build_dev_user_image, dev_user_dockerfile
from tests.docker_build_fixtures import (
    assert_declares_every_build_arg,
    build_args,
    with_check_call,
)
from tests.docker_run_fixtures import STARTUP_MARGIN_IN_SEC, run_container
from tests.grant_fixtures import make_grant

DOCKERFILE = (image.LAYER_CONTEXT / "Dockerfile").read_text()
BASE_DOCKERFILE = dev_user_dockerfile()


class LayerBuild(NamedTuple):
    ws: Workspace
    result: subprocess.CompletedProcess


class BaseBuildCommandTest(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))

    def command(self, *, no_cache=False):
        return image.base_build_command(
            self.ws, dockerfile=Path("/c/Dockerfile"), context_dir=Path("/c"), no_cache=no_cache
        )

    def test_builds_the_base_image_from_the_dockerfile(self):
        command = self.command()
        self.assertEqual(command[:2], ["docker", "build"])
        self.assertEqual(command[command.index("-t") + 1], "normalbox-ws-base")
        self.assertEqual(command[-3:], ["-f", "/c/Dockerfile", "/c"])
        self.assertNotIn("--no-cache", command)
        self.assertIn("--no-cache", self.command(no_cache=True))

    def test_passes_the_ids_of_the_host_user(self):
        # The ids differ, so that the test detects a swap.
        with mock.patch("os.getuid", return_value=1234), mock.patch("os.getgid", return_value=5678):
            command = self.command()
        self.assertEqual(build_args(command), {"HOST_UID": "1234", "HOST_GID": "5678"})


class FakeImageLayer(ImageLayer):
    """A layer whose context holds a Dockerfile with `text`, and the inputs it got.

    The layer returns `layer_build_args`.
    """

    def __init__(self, text, layer_build_args=None):
        self.text = text
        self.layer_build_args = layer_build_args or {}

    def build_args(self, inputs):
        return self.layer_build_args

    def write_context(self, directory, inputs):
        (directory / "Dockerfile").write_text(self.text)
        (directory / "inputs").write_text(repr(inputs))


@contextlib.contextmanager
def layer_command(ws, *, user="dev", no_cache=False):
    """Gives the command that builds the layer of the host tools for `ws` without features."""
    with image.layer_build_commands(
        ws, Config(user=user), global_configurations={}, image_layers=(), no_cache=no_cache
    ) as commands:
        (command,) = commands
        yield command


class BuildLayerCommandTest(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))

    def command(self, *, ws=None, no_cache=False):
        return layer_command(ws or self.ws, no_cache=no_cache)

    def test_builds_the_layers_of_the_features_in_order_before_the_layer_of_the_host_tools(self):
        flavor = Flavor(app_name="vscode", configurations={"claude": ClaudeFlavorConfiguration()})
        ws = Workspace(make_grant(name="ws", path=Path("/w/ws"), flavor=flavor))
        layers = (
            FakeImageLayer("FROM first\n", {"FIRST": "1"}),
            FakeImageLayer("FROM second\n"),
        )
        global_configurations = {"dind": DindGlobalConfiguration(root=Path("/run/dind"))}
        with image.layer_build_commands(
            ws,
            Config(user="dev"),
            global_configurations=global_configurations,
            image_layers=layers,
            no_cache=True,
        ) as commands:
            first, second, last = commands
            for command, name, args, text in (
                (
                    first,
                    "normalbox-ws-feature-0",
                    {"BASE": "normalbox-ws-base", "USER": "dev", "FIRST": "1"},
                    "FROM first\n",
                ),
                (
                    second,
                    "normalbox-ws-feature-1",
                    {"BASE": "normalbox-ws-feature-0", "USER": "dev"},
                    "FROM second\n",
                ),
            ):
                with self.subTest(name):
                    self.assertEqual(command[command.index("-t") + 1], name)
                    self.assertIn("--no-cache", command)
                    self.assertEqual(build_args(command), args)
                    context_dir = Path(command[-1])
                    self.assertEqual((context_dir / "Dockerfile").read_text(), text)
                    self.assertEqual(
                        (context_dir / "inputs").read_text(),
                        repr(
                            LayerInputs(
                                flavor_configurations=flavor.configurations,
                                global_configurations=global_configurations,
                            )
                        ),
                    )
            self.assertEqual(last[last.index("-t") + 1], "normalbox-ws")
            self.assertEqual(build_args(last)["BASE"], "normalbox-ws-feature-1")

    def test_the_host_tools_give_base_and_user_over_the_build_args_of_a_layer(self):
        layer = FakeImageLayer("FROM first\n", {"BASE": "other", "USER": "other"})
        with image.layer_build_commands(
            self.ws,
            Config(user="dev"),
            global_configurations={},
            image_layers=(layer,),
            no_cache=False,
        ) as commands:
            self.assertEqual(build_args(commands[0]), {"BASE": "normalbox-ws-base", "USER": "dev"})

    def test_builds_the_image_of_the_box_from_the_base_image(self):
        with self.command() as command:
            self.assertEqual(command[:2], ["docker", "build"])
            self.assertEqual(command[command.index("-t") + 1], "normalbox-ws")
            self.assertEqual(command[-1], str(image.LAYER_CONTEXT))
            self.assertEqual(build_args(command)["BASE"], "normalbox-ws-base")
            self.assertNotIn("--no-cache", command)
        with self.command(no_cache=True) as no_cache_command:
            self.assertIn("--no-cache", no_cache_command)

    def test_passes_the_user_and_the_uid_of_the_host_user(self):
        with mock.patch("os.getuid", return_value=1234), self.command() as command:
            args = build_args(command)
        self.assertEqual(args["USER"], "dev")
        self.assertEqual(args["HOST_UID"], "1234")


class DockerfileTest(unittest.TestCase):
    def test_declares_every_build_arg_of_the_command(self):
        ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))
        with layer_command(ws) as command:
            assert_declares_every_build_arg(self, DOCKERFILE, command)

    def test_sets_no_environment_variable(self):
        self.assertNotRegex(DOCKERFILE, re.compile(r"^ENV ", re.MULTILINE))


# The stub app waits at most this long for the start script.
STUB_WAIT_IN_SEC = 60
ENTRYPOINT_RUN_TIMEOUT_IN_SEC = STUB_WAIT_IN_SEC + STARTUP_MARGIN_IN_SEC
STUB_APP_PATH = "/usr/local/bin/stub-app"
# Replaces the command of an app. The stub records its arguments, its
# NORMALBOX_STATUS_DIR, and the mode of XDG_RUNTIME_DIR when the variable is
# set. It prints a line, and runs until the entrypoint has reported the
# failure of the start script in the problems and in the log. Then it exits
# with STUB_APP_STATUS, or with 0 when the variable is not set.
# STUB_APP_EXIT_AT_ONCE makes it exit at once.
STUB_APP = """\
#!/bin/sh
echo "$*" >/tmp/app-arguments
echo "${NORMALBOX_STATUS_DIR:-}" >/tmp/app-status-dir
if [ -n "${XDG_RUNTIME_DIR:-}" ]; then
    stat -c %a "$XDG_RUNTIME_DIR" >/tmp/app-runtime-dir-mode
fi
echo "the app ran"
if [ -z "${STUB_APP_EXIT_AT_ONCE:-}" ]; then
    for _ in $(seq @STUB_WAIT_IN_SEC@); do
        grep -qF "start.sh failed" "$NORMALBOX_STATUS_DIR/problems" \\
            && grep -qF "start.sh failed" "$NORMALBOX_STATUS_DIR/start.log" \\
            && break
        sleep 1
    done
fi
exit "${STUB_APP_STATUS:-0}"
""".replace("@STUB_WAIT_IN_SEC@", str(STUB_WAIT_IN_SEC))
MOUNT_POINT_DIRS = {".ssh": "700"}
ENTRYPOINT_ENV = {"NORMALBOX_WORKSPACE": "/home/dev/ws"}
FAILING_START_SCRIPT = "echo 'the start script ran'\nexit 1\n"
# The start script outlives the run, so that the run ends only by the app.
ENDLESS_START_SCRIPT = "sleep 600\n"


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to build images with Docker and the network",
)
class BuildLayerTest(unittest.TestCase):
    # The builds of the class by their arguments. A test only reads an image
    # and runs containers from it, so the tests share 1 build for the same
    # arguments.
    _builds: dict[tuple, LayerBuild]

    @classmethod
    def setUpClass(cls):
        cls._builds = {}

    @classmethod
    def build_base(cls, *, base_uid=None):
        """Builds a base image whose user dev has `base_uid`.

        Returns the workspace of the base image. The images of the workspace
        are removed after the tests of the class.
        """
        ws = Workspace(make_grant(name=f"test-{uuid.uuid4().hex[:12]}", path=Path("/w")))
        for name in (image.image_name(ws), image.base_image_name(ws)):
            cls.addClassCleanup(subprocess.run, ["docker", "rmi", "-f", name], capture_output=True)
        build_dev_user_image(
            image.base_image_name(ws), dockerfile=BASE_DOCKERFILE, base_uid=base_uid
        )
        return ws

    @classmethod
    def build(cls, *, base_uid=None, user="dev"):
        """Builds the layer on a base image whose user dev has `base_uid`.

        Returns the workspace and the result of the build of the layer. A
        call with the arguments of an earlier call returns the earlier build.
        """
        key = (base_uid, user)
        if key not in cls._builds:
            ws = cls.build_base(base_uid=base_uid)
            with layer_command(ws, user=user) as command:
                result = subprocess.run(command, text=True, capture_output=True)
            cls._builds[key] = LayerBuild(ws, result)
        return cls._builds[key]

    def run_shell(self, ws, script):
        """Returns the output of `script`, which runs in the image of `ws` as its user."""
        return subprocess.run(
            ["docker", "run", "--rm", "--entrypoint", "sh", image.image_name(ws), "-c", script],
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    def run_entrypoint(
        self,
        env=ENTRYPOINT_ENV,
        *,
        command=(STUB_APP_PATH, "--port", "8000"),
        start_script=FAILING_START_SCRIPT,
    ):
        """Runs the entrypoint of the built layer with `command` and the stub app."""
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        return run_container(
            self,
            image.image_name(ws),
            env=env,
            command=command,
            files={
                "/usr/local/bin": {"stub-app": STUB_APP},
                "/home/dev": {"ws/.normalbox/start.sh": start_script},
            },
            timeout_in_seconds=ENTRYPOINT_RUN_TIMEOUT_IN_SEC,
        )

    def test_runs_as_the_user(self):
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.run_shell(ws, "id -u"), f"{os.getuid()}\n")

    def test_passes_the_build_checks(self):
        ws = self.build_base()
        with layer_command(ws) as command:
            result = subprocess.run(with_check_call(command), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_gives_the_user_the_directories_of_the_mount_points(self):
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        script = 'cd "$HOME" && stat -c "%U %a %n" ' + " ".join(MOUNT_POINT_DIRS)
        output = self.run_shell(ws, script).splitlines()
        self.assertEqual(
            output, [f"dev {MOUNT_POINT_DIRS[name]} {name}" for name in MOUNT_POINT_DIRS]
        )

    def test_stops_when_the_user_has_another_uid(self):
        _, result = self.build(base_uid=os.getuid() + 1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"but the host user has uid {os.getuid()}", result.stderr)

    def test_stops_when_the_image_has_no_user(self):
        _, result = self.build(user="absent")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("the image has no user absent", result.stderr)

    def test_entrypoint_runs_the_command_of_the_app_with_the_status_dir(self):
        result, read = self.run_entrypoint()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read("/tmp/app-arguments"), "--port 8000\n")
        self.assertEqual(read("/tmp/app-status-dir"), "/tmp/normalbox\n")

    def test_entrypoint_keeps_the_app_after_a_failed_start_script(self):
        result, read = self.run_entrypoint()
        self.assertEqual(result.returncode, 0, result.stderr)
        problem = "/home/dev/ws/.normalbox/start.sh failed"
        self.assertEqual(read("/tmp/normalbox/problems").splitlines(), [problem])
        self.assertIn(f"normalbox: {problem}", result.stderr)
        log = read("/tmp/normalbox/start.log")
        self.assertIn("the start script ran", log)
        self.assertIn(f"normalbox: {problem}", log)
        self.assertNotIn("the app ran", log)

    def test_entrypoint_creates_the_runtime_dir_before_the_app_starts(self):
        result, read = self.run_entrypoint(
            {**ENTRYPOINT_ENV, "XDG_RUNTIME_DIR": "/tmp/user/runtime"}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read("/tmp/app-runtime-dir-mode"), "700\n")

    def test_entrypoint_reports_a_runtime_dir_that_cannot_be_created(self):
        result, read = self.run_entrypoint({**ENTRYPOINT_ENV, "XDG_RUNTIME_DIR": "/proc/runtime"})
        self.assertEqual(result.returncode, 0, result.stderr)
        problem = "cannot create the directory /proc/runtime of XDG_RUNTIME_DIR"
        self.assertIn(problem, read("/tmp/normalbox/problems").splitlines())
        self.assertIn(f"normalbox: {problem}", result.stderr)

    def test_entrypoint_exits_with_the_status_of_the_app(self):
        result, _ = self.run_entrypoint({**ENTRYPOINT_ENV, "STUB_APP_STATUS": "3"})
        self.assertEqual(result.returncode, 3)

    def test_entrypoint_stops_with_the_app_while_the_start_script_runs(self):
        env = {**ENTRYPOINT_ENV, "STUB_APP_EXIT_AT_ONCE": "1", "STUB_APP_STATUS": "3"}
        result, _ = self.run_entrypoint(env, start_script=ENDLESS_START_SCRIPT)
        self.assertEqual(result.returncode, 3)

    def test_entrypoint_stops_without_a_command_of_the_app(self):
        result, _ = self.run_entrypoint(command=())
        self.assertEqual(result.returncode, 1)
        self.assertIn("normalbox: no command of the app was given", result.stderr)


if __name__ == "__main__":
    unittest.main()
