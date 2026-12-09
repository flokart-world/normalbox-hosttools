import http.server
import io
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import uuid
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from normalbox import build_environment, builder, egress, egress_image, images, sidecar_image
from normalbox.errors import CommandError
from normalbox.features.base import ImageLayer
from normalbox.guest_config import GuestConfig
from normalbox.images import BakeFile
from normalbox.workspace import Workspace
from tests.docker_fixtures import (
    DOCKER_TIMEOUT_IN_SECONDS,
    PEER_PORT,
    SEND_FRAME_SCRIPT,
    UDP_PEER_COMMAND,
    inspect_network_field,
    received_payloads,
    run_docker,
    start_container,
)
from tests.grant_fixtures import make_grant
from tests.process_results import completed

_ENVIRONMENT = {"DOCKER_CONFIG": "/config-of-the-builds"}
_BAKE_FILE = BakeFile(path=Path("/b/bake.json"), context_dirs=(Path("/c"), Path("/l")))
_CREATE = ["docker", "buildx", "create", "--name", "normalbox-ws", "--driver", "docker-container"]
_BOOTSTRAP = ["docker", "buildx", "inspect", "--bootstrap", "normalbox-ws"]
_REMOVE = ["docker", "buildx", "rm", "normalbox-ws"]
_REMOVE_AND_KEEP_STATE = ["docker", "buildx", "rm", "--keep-state", "normalbox-ws"]
_BAKE = [
    "docker",
    "buildx",
    "bake",
    "--builder",
    "normalbox-ws",
    "--allow=fs.read=/c",
    "--allow=fs.read=/l",
    "-f",
    "/b/bake.json",
    "image",
]


class BuilderCommandTest(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        self.restrict_egress = mock.Mock()

    def build(self, *, discard_state=False):
        builder.build_image(
            self.ws,
            bake_file=_BAKE_FILE,
            discard_state=discard_state,
            environment=_ENVIRONMENT,
            restrict_egress=self.restrict_egress,
        )

    def test_a_build_runs_on_a_builder_that_exists_only_during_the_build(self):
        with mock.patch("subprocess.run", return_value=completed()) as run:
            self.build()
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [_CREATE, _BOOTSTRAP, _BAKE, _REMOVE_AND_KEEP_STATE],
        )
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"], _ENVIRONMENT)
        create, bootstrap, bake, remove = run.call_args_list
        self.assertEqual(bake.kwargs["cwd"], "/")
        self.assertIsNone(bake.kwargs["timeout"])
        self.assertIsNone(bootstrap.kwargs["timeout"])
        self.assertIsNotNone(create.kwargs["timeout"])
        self.assertIsNotNone(remove.kwargs["timeout"])

    def test_the_container_of_the_builder_gets_the_egress_limits_before_the_build(self):
        commands_before_the_limits = []
        with mock.patch("subprocess.run", return_value=completed()) as run:
            self.restrict_egress.side_effect = lambda container_name: (
                commands_before_the_limits.extend(call.args[0] for call in run.call_args_list)
            )
            self.build()
        self.restrict_egress.assert_called_once_with("buildx_buildkit_normalbox-ws0")
        self.assertEqual(commands_before_the_limits, [_CREATE, _BOOTSTRAP])

    def test_a_build_does_not_run_when_the_egress_limits_cannot_be_loaded(self):
        self.restrict_egress.side_effect = CommandError("nft failed")
        with (
            mock.patch("subprocess.run", return_value=completed()) as run,
            self.assertRaisesRegex(CommandError, "^nft failed$"),
        ):
            self.build()
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [_CREATE, _BOOTSTRAP, _CREATE, _REMOVE_AND_KEEP_STATE],
        )

    def test_a_build_can_discard_the_state_of_the_builder_first(self):
        with mock.patch("subprocess.run", return_value=completed()) as run:
            self.build(discard_state=True)
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [
                _CREATE,
                _BOOTSTRAP,
                _REMOVE,
                _CREATE,
                _BOOTSTRAP,
                _BAKE,
                _REMOVE_AND_KEEP_STATE,
            ],
        )
        self.assertIsNone(run.call_args_list[1].kwargs["timeout"])

    def test_an_interrupted_start_of_the_builder_removes_the_builder(self):
        results = [completed(), KeyboardInterrupt(), completed(returncode=1), completed()]
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.build(discard_state=True)
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [_CREATE, _BOOTSTRAP, _CREATE, _REMOVE_AND_KEEP_STATE],
        )
        self.assertEqual(self.stderr.getvalue(), "")

    def test_a_failed_removal_of_the_state_removes_the_builder(self):
        # The failed removal can remove the record of the builder, so the
        # builder is recorded again.
        results = [completed(), completed(), completed(returncode=1), completed(), completed()]
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaisesRegex(CommandError, "docker buildx rm normalbox-ws failed"),
        ):
            self.build(discard_state=True)
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [_CREATE, _BOOTSTRAP, _REMOVE, _CREATE, _REMOVE_AND_KEEP_STATE],
        )

    def test_a_failed_build_removes_the_builder(self):
        results = [
            completed(),
            completed(),
            completed(returncode=1),
            completed(returncode=1),
            completed(),
        ]
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaisesRegex(CommandError, "docker buildx bake .* failed with status 1"),
        ):
            self.build()
        self.assertEqual(run.call_args.args[0], _REMOVE_AND_KEEP_STATE)

    def test_an_interrupted_build_removes_the_builder(self):
        results = [
            completed(),
            completed(),
            KeyboardInterrupt(),
            completed(returncode=1),
            completed(),
        ]
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.build()
        self.assertEqual(run.call_args.args[0], _REMOVE_AND_KEEP_STATE)

    def test_a_failed_build_reports_its_error_when_the_builder_cannot_be_removed(self):
        results = [
            completed(),
            completed(),
            completed(returncode=1),
            completed(returncode=1),
            completed(returncode=2),
        ]
        with (
            mock.patch("subprocess.run", side_effect=results),
            self.assertRaisesRegex(CommandError, "docker buildx bake .* failed with status 1"),
        ):
            self.build()
        self.assertRegex(
            self.stderr.getvalue(),
            "warning: cannot remove the builder: docker buildx rm .* failed with status 2",
        )

    def test_a_build_fails_when_the_builder_cannot_be_removed(self):
        results = [completed(), completed(), completed(), completed(returncode=2)]
        with (
            mock.patch("subprocess.run", side_effect=results),
            self.assertRaisesRegex(CommandError, "docker buildx rm .* failed with status 2"),
        ):
            self.build()

    def test_the_removal_records_the_builder_before_it_removes_the_container(self):
        with mock.patch("subprocess.run", return_value=completed()) as run:
            builder.remove_builder(self.ws, environment=_ENVIRONMENT)
        self.assertEqual(
            [call.args[0] for call in run.call_args_list], [_CREATE, _REMOVE_AND_KEEP_STATE]
        )
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"], _ENVIRONMENT)
            self.assertIsNotNone(call.kwargs["timeout"])


_BASE_DOCKERFILE = 'FROM busybox\nARG HOST_UID\nRUN adduser -D -u "$HOST_UID" dev\n'


class _FileLayer(ImageLayer):
    def build_args(self):
        return {}

    def write_context(self, *, directory):
        (directory / "Dockerfile").write_text(
            'ARG BASE\nFROM ${BASE}\nARG USER\nRUN echo "${USER}" > /layer-user\n'
        )


class _RecordingHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"content\n")

    def log_message(self, format, *args):
        pass


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to build images with Docker and the network",
)
class BuildOnBuilderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.egress_image_id = egress_image.build(no_cache=False)
        # The image has ncat, with which the peers listen.
        cls.ncat_image_id = sidecar_image.build(no_cache=False)

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ws = Workspace(make_grant(name=f"test-{uuid.uuid4().hex[:12]}", path=Path("/w")))
        self.context_dir = self.base / "context"
        self.context_dir.mkdir()
        self.helper_calls = self.base / "helper-calls"
        helper_dir = self.base / "bin"
        helper_dir.mkdir()
        # With an empty configuration, Docker 29.10.1 ran the helper
        # docker-credential-pass when PATH had the program pass.
        for name in ("pass", "docker-credential-pass"):
            program = helper_dir / name
            program.write_text(f"#!/bin/sh\necho called >> {self.helper_calls}\nexit 1\n")
            program.chmod(0o755)
        self.enterContext(
            mock.patch.dict(os.environ, {"PATH": f"{helper_dir}:{os.environ['PATH']}"})
        )
        # Buildx v0.39.1 gives these names to the container and to the
        # volume of the state of a builder.
        self.builder_container = f"buildx_buildkit_normalbox-{self.ws.name}0"
        self.addCleanup(self.remove_from_docker)

    def remove_from_docker(self):
        for command in (
            ["docker", "rm", "-f", self.builder_container],
            ["docker", "volume", "rm", f"{self.builder_container}_state"],
            ["docker", "rmi", "-f", images.image_name(self.ws)],
        ):
            subprocess.run(command, capture_output=True)

    def environment(self):
        config_dir = Path(tempfile.mkdtemp(dir=self.base))
        return build_environment.prepare_build_environment(config_dir=config_dir)

    def restrict_builder_egress(self, container_name):
        egress.restrict_builder_egress(
            container=container_name,
            image=self.egress_image_id,
            timeout_in_seconds=DOCKER_TIMEOUT_IN_SECONDS,
        )

    def build(self, dockerfile_text, *, image_layers=(), discard_state=False, limits_egress=True):
        dockerfile = self.context_dir / "Dockerfile"
        dockerfile.write_text(dockerfile_text)
        with images.write_bake_file(
            ws=self.ws,
            config=GuestConfig(user="dev"),
            image_layers=image_layers,
            dockerfile=dockerfile,
            context_dir=self.context_dir,
        ) as bake_file:
            builder.build_image(
                self.ws,
                bake_file=bake_file,
                discard_state=discard_state,
                environment=self.environment(),
                restrict_egress=self.restrict_builder_egress if limits_egress else mock.Mock(),
            )

    def read_from_image(self, path):
        return subprocess.run(
            ["docker", "run", "--rm", "--entrypoint", "cat", images.image_name(self.ws), path],
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    def docker_names(self, *command):
        return subprocess.run(
            ["docker", *command, "--filter", f"name={self.builder_container}", "-q"],
            text=True,
            capture_output=True,
            check=True,
        ).stdout.split()

    def assert_only_the_state_of_the_builder_remains(self):
        self.assertEqual(self.docker_names("ps", "-a"), [])
        self.assertEqual(self.docker_names("volume", "ls"), [f"{self.builder_container}_state"])

    def test_a_build_loads_the_image_with_each_layer_into_docker(self):
        self.build(_BASE_DOCKERFILE + "RUN echo base > /base\n", image_layers=(_FileLayer(),))
        self.assertEqual(self.read_from_image("/base"), "base\n")
        self.assertEqual(self.read_from_image("/layer-user"), "dev\n")
        self.assert_only_the_state_of_the_builder_remains()

    def test_a_build_does_not_ask_the_default_credential_helper(self):
        self.build(_BASE_DOCKERFILE)
        self.assertFalse(self.helper_calls.exists())

    def test_a_build_cannot_read_an_image_of_the_daemon(self):
        local_image = f"normalbox-{self.ws.name}-test-local"
        self.addCleanup(subprocess.run, ["docker", "rmi", "-f", local_image], capture_output=True)
        subprocess.run(
            ["docker", "build", "-q", "-t", local_image, "-"],
            input="FROM busybox\n",
            text=True,
            capture_output=True,
            check=True,
        )
        with self.assertRaises(CommandError):
            self.build(f"FROM {local_image}\n")
        self.assert_only_the_state_of_the_builder_remains()

    def test_a_build_cannot_run_a_privileged_step(self):
        with self.assertRaises(CommandError):
            self.build("FROM busybox\nRUN --security=insecure true\n")
        self.assert_only_the_state_of_the_builder_remains()

    def test_a_build_cannot_read_the_loopback_interface_of_the_host(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), _RecordingHandler)
        server.paths = []
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with self.assertRaises(CommandError):
                self.build(f"FROM busybox\nADD http://127.0.0.1:{server.server_port}/file /file\n")
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
        self.assertEqual(server.paths, [])

    def start_peer(self, *command):
        # The peer is on the default bridge network, as the builder is.
        return start_container(self, *command, image=self.ncat_image_id)

    def test_a_build_step_cannot_connect_to_a_private_address(self):
        peer = self.start_peer("ncat", "-lk", str(PEER_PORT))
        peer_address = inspect_network_field(peer, field="IPAddress")
        connect = f"nc -w 5 {peer_address} {PEER_PORT} < /dev/null"
        run_docker("run", "--rm", "busybox", "sh", "-c", connect)
        with self.assertRaises(CommandError):
            self.build(_BASE_DOCKERFILE + f"RUN {connect}\n")
        self.build(_BASE_DOCKERFILE + "RUN nc -w 20 example.com 80 < /dev/null\n")

    def test_a_build_step_cannot_send_a_frame_from_a_packet_socket_to_a_private_address(self):
        peer = self.start_peer(*UDP_PEER_COMMAND)
        shutil.copy(SEND_FRAME_SCRIPT, self.context_dir / "send_frame.py")
        own_address = "$(ip -4 -o addr show eth0 | awk '{print $4}' | cut -d/ -f1)"

        def build_step_that_sends(payload, *, limits_egress):
            self.build(
                "FROM python:3-alpine\n"
                'ARG HOST_UID\nRUN adduser -D -u "$HOST_UID" dev\n'
                "COPY send_frame.py /\n"
                "RUN python /send_frame.py"
                f" --destination={inspect_network_field(peer, field='IPAddress')}"
                f" --destination-mac={inspect_network_field(peer, field='MacAddress')}"
                f" --source={own_address} --port={PEER_PORT} --payload={payload}\n",
                limits_egress=limits_egress,
            )

        build_step_that_sends("without-limits", limits_egress=False)
        # The send of a dropped frame fails, so the build step fails.
        with self.assertRaises(CommandError):
            build_step_that_sends("with-limits", limits_egress=True)
        self.assertEqual(received_payloads(peer), ["without-limits"])

    def cache_mount_log(self, entry, *, discard_state=False):
        self.build(
            _BASE_DOCKERFILE
            + f"RUN --mount=type=cache,target=/c echo {entry} >> /c/log && cp /c/log /log\n",
            discard_state=discard_state,
        )
        return self.read_from_image("/log").split()

    def test_the_builder_keeps_a_cache_mount_until_a_build_discards_the_state(self):
        self.assertEqual(self.cache_mount_log("1"), ["1"])
        self.assertEqual(self.cache_mount_log("2"), ["1", "2"])
        self.assertEqual(self.cache_mount_log("3", discard_state=True), ["3"])

    def test_the_removal_removes_the_container_that_a_killed_run_left(self):
        environment = self.environment()
        subprocess.run(
            ["docker", "buildx", "create", "--name", f"normalbox-{self.ws.name}", "--bootstrap"],
            env=environment,
            capture_output=True,
            check=True,
        )
        self.assertEqual(len(self.docker_names("ps", "-a")), 1)
        builder.remove_builder(self.ws, environment=self.environment())
        self.assert_only_the_state_of_the_builder_remains()

    def test_the_removal_succeeds_without_a_container(self):
        builder.remove_builder(self.ws, environment=self.environment())
        self.assertEqual(self.docker_names("ps", "-a"), [])


if __name__ == "__main__":
    unittest.main()
