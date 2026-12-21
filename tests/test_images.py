import contextlib
import json
import os
import re
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import NamedTuple
from unittest import mock

from normalbox import images, lifecycle, seccomp
from normalbox.features.base import ImageLayer
from normalbox.guest_config import GuestConfig
from normalbox.workspace import Workspace
from tests import TESTS_ROOT
from tests.dev_user_image_fixtures import build_dev_user_image, dev_user_dockerfile
from tests.docker_build_fixtures import (
    assert_declares_every_build_arg,
    base_image_name,
    target_build_command,
    with_check_call,
)
from tests.docker_fixtures import run_docker, start_container
from tests.docker_run_fixtures import STARTUP_MARGIN_IN_SEC, run_container
from tests.grant_fixtures import make_grant

DOCKERFILE = (images.LAYER_CONTEXT / "Dockerfile").read_text()
BASE_DOCKERFILE = dev_user_dockerfile()


class LayerBuild(NamedTuple):
    ws: Workspace
    result: subprocess.CompletedProcess


class FakeImageLayer(ImageLayer):
    def __init__(self, *, text, layer_build_args=None):
        self.text = text
        self.layer_build_args = layer_build_args or {}

    def build_args(self):
        return self.layer_build_args

    def write_context(self, *, directory):
        (directory / "Dockerfile").write_text(self.text)


@contextlib.contextmanager
def bake_targets(*, ws, user="dev", image_layers=()):
    with images.write_bake_file(
        ws=ws,
        config=GuestConfig(user=user),
        image_layers=image_layers,
        dockerfile=Path("/c/Dockerfile"),
        context_dir=Path("/c"),
    ) as bake_file:
        yield json.loads(bake_file.path.read_text())["target"], bake_file


def layer_command(*, ws, user="dev"):
    return target_build_command(
        ws=ws,
        config=GuestConfig(user=user),
        image_layers=(),
        target=images.IMAGE_TARGET,
        tag=images.image_name(ws),
    )


class BakeFileTest(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))

    def test_the_base_target_builds_the_dockerfile_with_the_host_user_and_the_workspace(self):
        # The ids differ, so that the test detects a swap.
        with (
            mock.patch("os.getuid", return_value=1234),
            mock.patch("os.getgid", return_value=5678),
            bake_targets(ws=self.ws) as (targets, _),
        ):
            self.assertEqual(
                targets["base"],
                {
                    "context": "base",
                    "dockerfile": "Dockerfile",
                    "args": {
                        "HOST_UID": "1234",
                        "HOST_GID": "5678",
                        "NORMALBOX_WORKSPACE_DIR": "/workspaces/ws",
                    },
                },
            )

    def test_each_layer_of_a_feature_builds_on_the_target_before_it(self):
        layers = (
            FakeImageLayer(text="FROM first\n", layer_build_args={"FIRST": "1"}),
            FakeImageLayer(text="FROM second\n"),
        )
        with bake_targets(ws=self.ws, image_layers=layers) as (targets, bake_file):
            self.assertEqual(list(targets), ["base", "feature-0", "feature-1", "image"])
            for name, name_below, args, text in (
                ("feature-0", "base", {"USER": "dev", "FIRST": "1"}, "FROM first\n"),
                ("feature-1", "feature-0", {"USER": "dev"}, "FROM second\n"),
            ):
                with self.subTest(name):
                    target = targets[name]
                    base = target["args"]["BASE"]
                    self.assertEqual(target["args"], {**args, "BASE": base})
                    self.assertEqual(target["contexts"], {base: f"target:{name_below}"})
                    self.assertEqual(target["context"], name)
                    context_dir = bake_file.context_dirs[name]
                    self.assertEqual((context_dir / "Dockerfile").read_text(), text)
                    self.assertNotIn("tags", target)
                    self.assertNotIn("output", target)
            image = targets["image"]
            self.assertEqual(image["contexts"], {image["args"]["BASE"]: "target:feature-1"})

    def test_the_host_tools_give_base_and_user_over_the_build_args_of_a_layer(self):
        layer = FakeImageLayer(
            text="FROM first\n", layer_build_args={"BASE": "other", "USER": "other"}
        )
        with bake_targets(ws=self.ws, image_layers=(layer,)) as (targets, _):
            args = targets["feature-0"]["args"]
            self.assertEqual(args["USER"], "dev")
            self.assertEqual(list(targets["feature-0"]["contexts"]), [args["BASE"]])

    def test_only_the_image_target_names_an_image_and_no_target_states_an_output(self):
        with bake_targets(ws=self.ws) as (targets, _):
            image = targets["image"]
            self.assertEqual(image["context"], "image")
            self.assertEqual(image["contexts"], {image["args"]["BASE"]: "target:base"})
            self.assertEqual(image["tags"], ["normalbox-workspace-ws:latest"])
            self.assertNotIn("tags", targets["base"])
            for target in targets.values():
                self.assertNotIn("output", target)

    def test_the_image_target_gets_the_user_and_the_uid_of_the_host_user(self):
        with mock.patch("os.getuid", return_value=1234), bake_targets(ws=self.ws) as (targets, _):
            args = targets["image"]["args"]
        self.assertEqual(args["USER"], "dev")
        self.assertEqual(args["HOST_UID"], "1234")

    def test_gives_the_directory_of_the_build_context_of_each_target(self):
        layer = FakeImageLayer(text="FROM first\n")
        with bake_targets(ws=self.ws, image_layers=(layer,)) as (targets, bake_file):
            self.assertEqual(
                list(bake_file.context_dirs),
                [targets[name]["context"] for name in ("base", "feature-0", "image")],
            )
            self.assertEqual(bake_file.context_dirs["base"], Path("/c"))
            self.assertEqual(bake_file.context_dirs["image"], images.LAYER_CONTEXT)
            self.assertEqual(
                (bake_file.context_dirs["feature-0"] / "Dockerfile").read_text(), "FROM first\n"
            )

    def test_the_base_target_names_its_dockerfile_by_the_path_in_the_build_context(self):
        with images.write_bake_file(
            ws=self.ws,
            config=GuestConfig(user="dev"),
            image_layers=(),
            dockerfile=Path("/c/sub/Dockerfile"),
            context_dir=Path("/c"),
        ) as bake_file:
            base = json.loads(bake_file.path.read_text())["target"]["base"]
        self.assertEqual(base["dockerfile"], "sub/Dockerfile")

    def test_removes_the_files_of_the_layers_after_the_block(self):
        layer = FakeImageLayer(text="FROM first\n")
        with bake_targets(ws=self.ws, image_layers=(layer,)) as (targets, bake_file):
            layer_context_dir = bake_file.context_dirs["feature-0"]
            self.assertTrue(layer_context_dir.is_dir())
        self.assertFalse(layer_context_dir.exists())
        self.assertFalse(bake_file.path.exists())


class DockerfileTest(unittest.TestCase):
    def test_declares_every_build_arg_of_the_command(self):
        ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))
        with layer_command(ws=ws) as command:
            assert_declares_every_build_arg(test=self, dockerfile_text=DOCKERFILE, command=command)

    def test_sets_no_environment_variable(self):
        self.assertNotRegex(DOCKERFILE, re.compile(r"^ENV ", re.MULTILINE))


# The stub app waits at most this long for the start script.
STUB_WAIT_IN_SEC = 60
ENTRYPOINT_RUN_TIMEOUT_IN_SEC = STUB_WAIT_IN_SEC + STARTUP_MARGIN_IN_SEC
STUB_APP_PATH = "/usr/local/bin/stub-app"
STUB_APP = (
    (TESTS_ROOT / "images" / "stub-app.sh")
    .read_text()
    .replace("@STUB_WAIT_IN_SEC@", str(STUB_WAIT_IN_SEC))
)
ENTRYPOINT_ENV = {"NORMALBOX_WORKSPACE": "/home/dev/ws"}
FAILING_START_SCRIPT = "echo 'the start script ran'\nexit 1\n"
# The start script outlives the run, so that the run ends only by the app.
ENDLESS_START_SCRIPT = "sleep 600\n"


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to build images with Docker and the network",
)
class BuildLayerTest(unittest.TestCase):
    # A test only reads an image and runs containers from it, so the tests
    # share 1 build for the same arguments.
    _builds: dict[tuple, LayerBuild]

    @classmethod
    def setUpClass(cls):
        cls._builds = {}

    @classmethod
    def build_base(cls, *, base_uid=None):
        ws = Workspace(make_grant(name=f"test-{uuid.uuid4().hex[:12]}", path=Path("/w")))
        for name in (images.image_name(ws), base_image_name(ws)):
            cls.addClassCleanup(subprocess.run, ["docker", "rmi", "-f", name], capture_output=True)
        build_dev_user_image(base_image_name(ws), dockerfile=BASE_DOCKERFILE, base_uid=base_uid)
        return ws

    @classmethod
    def build(cls, *, base_uid=None, user="dev"):
        key = (base_uid, user)
        if key not in cls._builds:
            ws = cls.build_base(base_uid=base_uid)
            with layer_command(ws=ws, user=user) as command:
                result = subprocess.run(command, text=True, capture_output=True)
            cls._builds[key] = LayerBuild(ws, result)
        return cls._builds[key]

    def run_shell(self, script, *, ws):
        return subprocess.run(
            ["docker", "run", "--rm", "--entrypoint", "sh", images.image_name(ws), "-c", script],
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    def run_entrypoint(
        self,
        *,
        env=ENTRYPOINT_ENV,
        command=(STUB_APP_PATH, "--port", "8000"),
        start_script=FAILING_START_SCRIPT,
    ):
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        return run_container(
            test=self,
            image_name=images.image_name(ws),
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
        self.assertEqual(self.run_shell("id -u", ws=ws), f"{os.getuid()}\n")

    def test_passes_the_build_checks(self):
        ws = self.build_base()
        with layer_command(ws=ws) as command:
            result = subprocess.run(with_check_call(command), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_stops_when_the_user_has_another_uid(self):
        _, result = self.build(base_uid=os.getuid() + 1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"but the Unix user of the host has uid {os.getuid()}", result.stderr)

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
            env={**ENTRYPOINT_ENV, "XDG_RUNTIME_DIR": "/tmp/user/runtime"}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read("/tmp/app-runtime-dir-mode"), "700\n")

    def test_entrypoint_reports_a_runtime_dir_that_cannot_be_created(self):
        result, read = self.run_entrypoint(
            env={**ENTRYPOINT_ENV, "XDG_RUNTIME_DIR": "/proc/runtime"}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        problem = "cannot create the directory /proc/runtime of XDG_RUNTIME_DIR"
        self.assertIn(problem, read("/tmp/normalbox/problems").splitlines())
        self.assertIn(f"normalbox: {problem}", result.stderr)

    def test_entrypoint_exits_with_the_status_of_the_app(self):
        result, _ = self.run_entrypoint(env={**ENTRYPOINT_ENV, "STUB_APP_STATUS": "3"})
        self.assertEqual(result.returncode, 3)

    def test_entrypoint_stops_with_the_app_while_the_start_script_runs(self):
        env = {**ENTRYPOINT_ENV, "STUB_APP_EXIT_AT_ONCE": "1", "STUB_APP_STATUS": "3"}
        result, _ = self.run_entrypoint(env=env, start_script=ENDLESS_START_SCRIPT)
        self.assertEqual(result.returncode, 3)

    def test_the_command_of_the_stop_script_writes_to_the_log_of_the_container(self):
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        profile = Path(self.enterContext(tempfile.TemporaryDirectory())) / "seccomp.json"
        profile.write_text(json.dumps(seccomp.build_box_profile()))
        # The container has the init, the user, the seccomp profile and the
        # capabilities of the box, because each of them can deny the open of
        # a file of the process 1.
        container_id = start_container(
            self,
            "sleep",
            "600",
            image=images.image_name(ws),
            options=(
                *(f"-e{name}={value}" for name, value in ENTRYPOINT_ENV.items()),
                "--security-opt",
                f"seccomp={profile}",
                "--cap-drop",
                "NET_RAW",
                "--cap-drop",
                "AUDIT_WRITE",
            ),
        )
        run_docker(
            "exec",
            "-i",
            container_id,
            "sh",
            "-c",
            "cat >/tmp/stop.sh",
            input_text="echo output\necho error >&2\nexit 7\n",
        )
        script_run = run_docker(
            "exec",
            container_id,
            "bash",
            "-c",
            lifecycle._STOP_SCRIPT_COMMAND,
            "bash",
            "/tmp/stop.sh",
            "/tmp",
            check=False,
        )
        self.assertEqual((script_run.returncode, script_run.stdout, script_run.stderr), (7, "", ""))
        logs = run_docker("logs", container_id)
        self.assertEqual((logs.stdout, logs.stderr), ("output\n", "error\n"))

    def test_entrypoint_stops_without_a_command_of_the_app(self):
        result, _ = self.run_entrypoint(command=())
        self.assertEqual(result.returncode, 1)
        self.assertIn("normalbox: no command of the app was given", result.stderr)


if __name__ == "__main__":
    unittest.main()
