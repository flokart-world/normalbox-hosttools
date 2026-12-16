import http.server
import io
import json
import os
import platform
import signal
import subprocess
import tempfile
import threading
import unittest
import uuid
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from normalbox import (
    build_environment,
    builder,
    builder_egress,
    egress_image,
    images,
    seccomp,
    sidecar_image,
)
from normalbox.errors import CommandError
from normalbox.features.base import ImageLayer
from normalbox.guest_config import GuestConfig
from normalbox.images import BakeFile
from normalbox.workspace import Workspace
from tests.docker_fixtures import (
    DOCKER_TIMEOUT_IN_SECONDS,
    PEER_PORT,
    inspect_network_field,
    run_docker,
    start_container,
)
from tests.grant_fixtures import make_grant
from tests.process_results import completed
from tests.stderr_fd import capture_stderr_fd

_ENVIRONMENT = {"DOCKER_CONFIG": "/config-of-the-builds"}
_BAKE_FILE = BakeFile(path=Path("/b/bake.json"), context_dirs=(Path("/c"), Path("/l")))
_PULL = ["docker", "pull", "moby/buildkit:rootless"]
_INSPECT = ["docker", "image", "inspect", "--format", "{{.Id}}", "moby/buildkit:rootless"]
_REMOVE = ["docker", "rm", "--force", "normalbox-ws-builder"]
_FIND_EXITED = [
    "docker",
    "ps",
    "--all",
    "--quiet",
    "--filter",
    "name=^normalbox-ws-builder$",
    "--filter",
    "status=exited",
]
_SHOW_OUTPUT = ["docker", "logs", "normalbox-ws-builder"]
_DISCARD_STATE = ["docker", "volume", "rm", "--force", "normalbox-ws_builder-state"]
_RUN = [
    "docker",
    "run",
    "--detach",
    "--name",
    "normalbox-ws-builder",
    "--runtime",
    "runc",
    "--security-opt",
    "seccomp=<profile>",
    "--security-opt",
    "apparmor=unconfined",
    "--security-opt",
    "systempaths=unconfined",
    "--cap-drop",
    "ALL",
    "--cap-add",
    "SETUID",
    "--cap-add",
    "SETGID",
    "--volume",
    "normalbox-ws_builder-state:/home/user/.local/share/buildkit",
    "image-id",
]
_SECCOMP_OPTION_INDEX = _RUN.index("seccomp=<profile>")
_APPARMOR_OPTION_INDEX = _RUN.index("apparmor=unconfined")
_REGISTER = [
    "docker",
    "buildx",
    "create",
    "--name",
    "normalbox-ws",
    "--driver",
    "remote",
    "docker-container://normalbox-ws-builder",
]
_BAKE_COMMAND_PREFIX = [
    "docker",
    "buildx",
    "bake",
    "--builder",
    "normalbox-ws",
    "--allow=fs.read=/c",
    "--allow=fs.read=/l",
    "-f",
    "/b/bake.json",
    "--provenance=false",
]
_METADATA_OPTION_PREFIX = "--metadata-file="
_BUILD_FOR_DIGEST = [
    *_BAKE_COMMAND_PREFIX,
    "--set=image.output=type=image",
    f"{_METADATA_OPTION_PREFIX}<metadata>",
    "image",
]
_FIND_LOADED = ["docker", "image", "ls", "--quiet", "--no-trunc", "normalbox-workspace-ws:latest"]
_LOAD = [*_BAKE_COMMAND_PREFIX, "--set=image.output=type=docker", "image"]
_DIGEST_KEY = "containerimage.digest"
_DIGEST = "sha256:1234"
# The shell reports 128 plus the number of the signal that ended a program.
_STATUS_AFTER_SIGSYS = 128 + signal.SIGSYS


def _is_start(command):
    return command[:2] == ["docker", "run"]


def _find_metadata_file(command):
    for argument in command:
        if argument.startswith(_METADATA_OPTION_PREFIX):
            return Path(argument.removeprefix(_METADATA_OPTION_PREFIX))
    return None


def _commands(run):
    """Returns the commands of the calls of `run`, without the paths of the temporary files."""
    commands = [list(call.args[0]) for call in run.call_args_list]
    for command in commands:
        if _is_start(command):
            command[_SECCOMP_OPTION_INDEX] = "seccomp=<profile>"
        for index, argument in enumerate(command):
            if argument.startswith(_METADATA_OPTION_PREFIX):
                command[index] = f"{_METADATA_OPTION_PREFIX}<metadata>"
    return commands


def _fake_run(results=None, *, metadata=None):
    """Returns a replacement of `subprocess.run` that writes the metadata file of a build.

    The calls return `results` in order, or raise the result that is an
    exception. Without `results`, each call succeeds with no output. A
    build that succeeds writes `metadata`, which by default states _DIGEST.
    """
    remaining_results = None if results is None else iter(results)
    if metadata is None:
        metadata = {"image": {_DIGEST_KEY: _DIGEST}}

    def run(command, **kwargs):
        result = completed() if remaining_results is None else next(remaining_results)
        if isinstance(result, BaseException):
            raise result
        metadata_file = _find_metadata_file(command)
        if metadata_file is not None and result.returncode == 0:
            metadata_file.write_text(json.dumps(metadata))
        return result

    return run


class BuilderCommandTest(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        self.restrict_egress = mock.Mock()

    def build(self, *, discard_state=False, apparmor_profile_name=None):
        builder.build_image(
            self.ws,
            builder_image="image-id",
            apparmor_profile_name=apparmor_profile_name,
            bake_file=_BAKE_FILE,
            discard_state=discard_state,
            environment=_ENVIRONMENT,
            restrict_egress=self.restrict_egress,
        )

    def test_the_pull_returns_the_id_of_the_pulled_image(self):
        results = [completed(), completed(stdout="sha256:1234\n")]
        with mock.patch("subprocess.run", side_effect=results) as run:
            image = builder.pull_builder_image(environment=_ENVIRONMENT)
        self.assertEqual(image, "sha256:1234")
        self.assertEqual(_commands(run), [_PULL, _INSPECT])
        pull, inspect = run.call_args_list
        self.assertEqual(pull.kwargs["env"], _ENVIRONMENT)
        self.assertEqual(inspect.kwargs["env"], _ENVIRONMENT)
        self.assertIsNone(pull.kwargs["timeout"])
        self.assertIsNotNone(inspect.kwargs["timeout"])

    def test_the_builder_runs_under_the_named_apparmor_profile(self):
        with mock.patch("subprocess.run", side_effect=_fake_run()) as run:
            self.build(apparmor_profile_name="profile-of-the-builder")
        run_command = _commands(run)[1]
        self.assertEqual(run_command[_APPARMOR_OPTION_INDEX], "apparmor=profile-of-the-builder")

    def test_a_build_runs_on_a_builder_that_exists_only_during_the_build(self):
        with mock.patch("subprocess.run", side_effect=_fake_run()) as run:
            self.build()
        self.assertEqual(
            _commands(run),
            [_REMOVE, _RUN, _REGISTER, _BUILD_FOR_DIGEST, _FIND_LOADED, _LOAD, _REMOVE],
        )
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"], _ENVIRONMENT)
        remove_stale, start, register, build, find_loaded, load, remove = run.call_args_list
        for call in (build, load):
            self.assertEqual(call.kwargs["cwd"], "/")
            self.assertIsNone(call.kwargs["timeout"])
        for call in (remove_stale, start, register, find_loaded, remove):
            self.assertIsNotNone(call.kwargs["timeout"])

    def test_a_build_does_not_load_the_image_that_docker_has(self):
        results = [completed(), completed(), completed(), completed()]
        results += [completed(stdout=f"{_DIGEST}\n"), completed()]
        with mock.patch("subprocess.run", side_effect=_fake_run(results)) as run:
            self.build()
        self.assertEqual(
            _commands(run), [_REMOVE, _RUN, _REGISTER, _BUILD_FOR_DIGEST, _FIND_LOADED, _REMOVE]
        )

    def test_a_build_loads_the_image_when_docker_has_another_image(self):
        results = [completed(), completed(), completed(), completed()]
        results += [completed(stdout="sha256:5678\n"), completed(), completed()]
        with mock.patch("subprocess.run", side_effect=_fake_run(results)) as run:
            self.build()
        self.assertEqual(
            _commands(run),
            [_REMOVE, _RUN, _REGISTER, _BUILD_FOR_DIGEST, _FIND_LOADED, _LOAD, _REMOVE],
        )

    def test_a_build_fails_when_the_metadata_of_the_build_states_no_digest(self):
        without_digest = (
            {},
            {"image": {}},
            {"image": []},
            [],
            {"image": {_DIGEST_KEY: 1}},
            {"image": {_DIGEST_KEY: ""}},
        )
        for metadata in without_digest:
            with (
                self.subTest(metadata=metadata),
                mock.patch("subprocess.run", side_effect=_fake_run(metadata=metadata)) as run,
                self.assertRaisesRegex(CommandError, "^cannot read the digest of the built image"),
            ):
                self.build()
            self.assertEqual(
                _commands(run), [_REMOVE, _RUN, _REGISTER, _BUILD_FOR_DIGEST, _FIND_EXITED, _REMOVE]
            )

    def test_a_failed_load_removes_the_builder(self):
        results = [completed(), completed(), completed(), completed(), completed()]
        results += [completed(returncode=1), completed(), completed()]
        with (
            mock.patch("subprocess.run", side_effect=_fake_run(results)) as run,
            self.assertRaisesRegex(CommandError, "output=type=docker .*' failed with status 1"),
        ):
            self.build()
        self.assertEqual(
            _commands(run),
            [
                _REMOVE,
                _RUN,
                _REGISTER,
                _BUILD_FOR_DIGEST,
                _FIND_LOADED,
                _LOAD,
                _FIND_EXITED,
                _REMOVE,
            ],
        )

    def test_the_builder_starts_with_the_seccomp_profile_of_the_builder(self):
        profiles = []
        write_metadata = _fake_run()

        def read_profile(command, **kwargs):
            if _is_start(command):
                path = command[_SECCOMP_OPTION_INDEX].removeprefix("seccomp=")
                profiles.append(json.loads(Path(path).read_text()))
            return write_metadata(command, **kwargs)

        with mock.patch("subprocess.run", side_effect=read_profile):
            self.build()
        self.assertEqual(profiles, [seccomp.build_builder_profile()])

    def test_the_container_of_the_builder_gets_the_egress_limits_before_the_build(self):
        commands_before_the_limits = []
        with mock.patch("subprocess.run", side_effect=_fake_run()) as run:
            self.restrict_egress.side_effect = lambda container_name: (
                commands_before_the_limits.extend(_commands(run))
            )
            self.build()
        self.restrict_egress.assert_called_once_with("normalbox-ws-builder")
        self.assertEqual(commands_before_the_limits, [_REMOVE, _RUN])

    def test_a_build_does_not_run_when_the_egress_limits_cannot_be_loaded(self):
        self.restrict_egress.side_effect = CommandError("nft failed")
        with (
            mock.patch("subprocess.run", return_value=completed()) as run,
            self.assertRaisesRegex(CommandError, "^nft failed$"),
        ):
            self.build()
        self.assertEqual(_commands(run), [_REMOVE, _RUN, _FIND_EXITED, _REMOVE])

    def test_a_build_can_discard_the_state_of_the_builder_first(self):
        with mock.patch("subprocess.run", side_effect=_fake_run()) as run:
            self.build(discard_state=True)
        self.assertEqual(
            _commands(run),
            [
                _REMOVE,
                _DISCARD_STATE,
                _RUN,
                _REGISTER,
                _BUILD_FOR_DIGEST,
                _FIND_LOADED,
                _LOAD,
                _REMOVE,
            ],
        )

    def test_a_build_does_not_start_a_builder_when_the_old_container_cannot_be_removed(self):
        with (
            mock.patch("subprocess.run", return_value=completed(returncode=1)) as run,
            self.assertRaisesRegex(CommandError, "'docker rm .*' failed with status 1"),
        ):
            self.build()
        self.assertEqual(_commands(run), [_REMOVE])

    def test_an_interrupted_start_of_the_builder_removes_the_builder(self):
        results = [completed(), KeyboardInterrupt(), completed()]
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.build()
        self.assertEqual(_commands(run), [_REMOVE, _RUN, _REMOVE])
        self.assertEqual(self.stderr.getvalue(), "")

    def test_a_failed_build_removes_the_builder(self):
        results = [
            completed(),
            completed(),
            completed(),
            completed(returncode=1),
            completed(),
            completed(),
        ]
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaisesRegex(CommandError, "'docker buildx bake .*' failed with status 1"),
        ):
            self.build()
        self.assertEqual(
            _commands(run), [_REMOVE, _RUN, _REGISTER, _BUILD_FOR_DIGEST, _FIND_EXITED, _REMOVE]
        )
        self.assertEqual(self.stderr.getvalue(), "")

    def test_a_failed_build_shows_the_output_of_a_builder_that_exited(self):
        self.restrict_egress.side_effect = CommandError("nft failed")
        results = [completed(), completed(), completed(stdout="1234\n"), completed(), completed()]
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaisesRegex(CommandError, "^nft failed$"),
        ):
            self.build()
        self.assertEqual(_commands(run), [_REMOVE, _RUN, _FIND_EXITED, _SHOW_OUTPUT, _REMOVE])
        find_exited, show_output = run.call_args_list[2:4]
        for call in (find_exited, show_output):
            self.assertEqual(call.kwargs["env"], _ENVIRONMENT)
            self.assertIsNotNone(call.kwargs["timeout"])
        self.assertNotEqual(show_output.kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(
            self.stderr.getvalue(),
            "normalbox: warning: the builder exited. Its output follows.\n",
        )

    def test_an_interrupted_search_for_the_exited_builder_removes_the_builder(self):
        results = [
            completed(),
            completed(),
            completed(),
            completed(returncode=1),
            KeyboardInterrupt(),
            completed(),
        ]
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.build()
        self.assertEqual(
            _commands(run), [_REMOVE, _RUN, _REGISTER, _BUILD_FOR_DIGEST, _FIND_EXITED, _REMOVE]
        )

    def test_a_failed_build_reports_its_error_when_the_output_cannot_be_shown(self):
        results = [
            completed(),
            completed(),
            completed(),
            completed(returncode=1),
            completed(returncode=2),
            completed(),
        ]
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaisesRegex(CommandError, "'docker buildx bake .*' failed with status 1"),
        ):
            self.build()
        self.assertEqual(
            _commands(run), [_REMOVE, _RUN, _REGISTER, _BUILD_FOR_DIGEST, _FIND_EXITED, _REMOVE]
        )
        self.assertRegex(
            self.stderr.getvalue(),
            "warning: cannot show the output of the builder: 'docker ps .*' failed with status 2",
        )

    def test_an_interrupted_build_removes_the_builder(self):
        results = [completed(), completed(), completed(), KeyboardInterrupt(), completed()]
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.build()
        self.assertEqual(_commands(run), [_REMOVE, _RUN, _REGISTER, _BUILD_FOR_DIGEST, _REMOVE])

    def test_a_failed_build_reports_its_error_when_the_builder_cannot_be_removed(self):
        results = [
            completed(),
            completed(),
            completed(),
            completed(returncode=1),
            completed(),
            completed(returncode=2),
        ]
        with (
            mock.patch("subprocess.run", side_effect=results),
            self.assertRaisesRegex(CommandError, "'docker buildx bake .*' failed with status 1"),
        ):
            self.build()
        self.assertRegex(
            self.stderr.getvalue(),
            "warning: cannot remove the builder: 'docker rm .*' failed with status 2",
        )

    def test_a_build_fails_when_the_builder_cannot_be_removed(self):
        results = [completed(), completed(), completed(), completed(), completed(), completed()]
        results += [completed(returncode=2)]
        with (
            mock.patch("subprocess.run", side_effect=_fake_run(results)),
            self.assertRaisesRegex(CommandError, "'docker rm .*' failed with status 2"),
        ):
            self.build()

    def test_the_removal_removes_the_container_of_the_builder(self):
        with mock.patch("subprocess.run", return_value=completed()) as run:
            builder.remove_builder(self.ws, environment=_ENVIRONMENT)
        self.assertEqual(_commands(run), [_REMOVE])
        self.assertEqual(run.call_args.kwargs["env"], _ENVIRONMENT)
        self.assertIsNotNone(run.call_args.kwargs["timeout"])


_BASE_DOCKERFILE = 'FROM busybox\nARG HOST_UID\nRUN adduser -D -u "$HOST_UID" dev\n'
_FIRST_DOCKERFILE = _BASE_DOCKERFILE + "RUN echo first > /text\n"
_SECOND_DOCKERFILE = _BASE_DOCKERFILE + "RUN echo second > /text\n"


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
        cls.builder_image = os.environ.get(
            "NORMALBOX_TEST_BUILDKIT_IMAGE"
        ) or builder.pull_builder_image(environment=os.environ)
        cls.egress_image_id = egress_image.build(no_cache=False)
        # The image has ncat, with which the peers listen.
        cls.ncat_image_id = sidecar_image.build(no_cache=False)

    def remove_from_docker(self):
        for command in (
            ["docker", "rm", "-f", self.builder_container],
            ["docker", "volume", "rm", self.state_volume],
            ["docker", "rmi", "-f", images.image_name(self.ws)],
        ):
            subprocess.run(command, capture_output=True)

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ws = Workspace(make_grant(name=f"test-{uuid.uuid4().hex[:12]}", path=Path("/w")))
        self.context_dir = self.base / "context"
        self.context_dir.mkdir()
        self.helper_calls = self.base / "helper-calls"
        helper_dir = self.base / "bin"
        helper_dir.mkdir()
        # With an empty configuration, docker uses the helper
        # docker-credential-pass when PATH has the helper and the program pass
        # ("Default behavior" in docs/reference/commandline/login.md of
        # Docker CLI v29.10.1).
        for name in ("pass", "docker-credential-pass"):
            program = helper_dir / name
            program.write_text(f"#!/bin/sh\necho called >> {self.helper_calls}\nexit 1\n")
            program.chmod(0o755)
        self.enterContext(
            mock.patch.dict(os.environ, {"PATH": f"{helper_dir}:{os.environ['PATH']}"})
        )
        self.builder_container = f"normalbox-{self.ws.name}-builder"
        self.state_volume = f"normalbox-{self.ws.name}_builder-state"
        self.addCleanup(self.remove_from_docker)

    def environment(self):
        config_dir = Path(tempfile.mkdtemp(dir=self.base))
        return build_environment.prepare_build_environment(config_dir=config_dir)

    def restrict_builder_egress(self, container_name):
        builder_egress.restrict(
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
                builder_image=self.builder_image,
                apparmor_profile_name=None,
                bake_file=bake_file,
                discard_state=discard_state,
                environment=self.environment(),
                restrict_egress=self.restrict_builder_egress if limits_egress else mock.Mock(),
            )

    def build_and_count_loads(self, dockerfile_text):
        """Builds `dockerfile_text`, and returns how many commands loaded the image into Docker."""
        with mock.patch.object(builder, "run_checked", wraps=builder.run_checked) as run_checked:
            self.build(dockerfile_text)
        commands = [call.args[0] for call in run_checked.call_args_list]
        return sum("--set=image.output=type=docker" in command for command in commands)

    def read_from_image(self, path):
        return subprocess.run(
            ["docker", "run", "--rm", "--entrypoint", "cat", images.image_name(self.ws), path],
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    def docker_names(self, *command):
        return subprocess.run(
            ["docker", *command, "--filter", f"name=normalbox-{self.ws.name}", "-q"],
            text=True,
            capture_output=True,
            check=True,
        ).stdout.split()

    def assert_only_the_state_of_the_builder_remains(self):
        self.assertEqual(self.docker_names("ps", "-a"), [])
        self.assertEqual(self.docker_names("volume", "ls"), [self.state_volume])

    def test_a_build_loads_the_image_with_each_layer_into_docker(self):
        self.build(_BASE_DOCKERFILE + "RUN echo base > /base\n", image_layers=(_FileLayer(),))
        self.assertEqual(self.read_from_image("/base"), "base\n")
        self.assertEqual(self.read_from_image("/layer-user"), "dev\n")
        self.assert_only_the_state_of_the_builder_remains()

    def test_a_build_of_the_same_files_does_not_load_the_image_again(self):
        self.assertEqual(self.build_and_count_loads(_FIRST_DOCKERFILE), 1)
        self.assertEqual(self.build_and_count_loads(_FIRST_DOCKERFILE), 0)
        self.assertEqual(self.read_from_image("/text"), "first\n")

    def test_a_build_of_a_changed_dockerfile_loads_the_image(self):
        self.build(_FIRST_DOCKERFILE)
        self.assertEqual(self.build_and_count_loads(_SECOND_DOCKERFILE), 1)
        self.assertEqual(self.read_from_image("/text"), "second\n")

    def test_a_build_loads_the_image_that_was_removed_from_docker(self):
        self.build(_FIRST_DOCKERFILE)
        run_docker("rmi", "-f", images.image_name(self.ws))
        self.assertEqual(self.build_and_count_loads(_FIRST_DOCKERFILE), 1)
        self.assertEqual(self.read_from_image("/text"), "first\n")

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

    def test_a_failed_build_shows_the_output_of_a_builder_that_exited(self):
        exiting_image = f"normalbox-{self.ws.name}-test-exiting"
        self.addCleanup(subprocess.run, ["docker", "rmi", "-f", exiting_image], capture_output=True)
        subprocess.run(
            ["docker", "build", "-q", "-t", exiting_image, "-"],
            input='FROM busybox\nCMD ["sh", "-c", "echo output-of-the-builder >&2; exit 1"]\n',
            text=True,
            capture_output=True,
            check=True,
        )
        self.builder_image = exiting_image
        output = self.base / "stderr"
        with capture_stderr_fd(output), self.assertRaises(CommandError):
            self.build(_BASE_DOCKERFILE)
        self.assertIn("output-of-the-builder\n", output.read_text())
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

    def assert_a_build_step_cannot_open_a_socket(self, *, family, socket_type):
        open_socket = (
            f'python -c "import socket; socket.socket(socket.{family}, socket.{socket_type})"'
        )
        self.build(
            "FROM python:3-alpine\n"
            'ARG HOST_UID\nRUN adduser -D -u "$HOST_UID" dev\n'
            f"RUN {open_socket} 2>&1 | grep PermissionError\n",
            limits_egress=False,
        )

    def test_a_build_step_cannot_open_a_packet_socket(self):
        self.assert_a_build_step_cannot_open_a_socket(family="AF_PACKET", socket_type="SOCK_RAW")

    def test_a_build_step_cannot_open_a_socket_of_vsock(self):
        self.assert_a_build_step_cannot_open_a_socket(family="AF_VSOCK", socket_type="SOCK_STREAM")

    def test_a_build_step_cannot_create_a_user_namespace(self):
        self.build(_BASE_DOCKERFILE + 'RUN unshare -U true 2>&1 | grep "Operation not permitted"\n')

    @unittest.skipUnless(platform.machine() == "x86_64", "the program of the test is for x86")
    def test_the_kernel_ends_a_program_of_the_32_bit_abi_in_a_build_step(self):
        # A daemon under a filter that denies the 32-bit ABI gives the same
        # result without the profile of the builder.
        self.build(
            "FROM --platform=linux/386 i386/busybox:musl AS x86\n"
            + _BASE_DOCKERFILE
            + "COPY --from=x86 /bin/busybox /busybox-x86\n"
            + f'RUN /busybox-x86 true; test "$?" -eq {_STATUS_AFTER_SIGSYS}\n'
        )

    @unittest.skipUnless(platform.machine() == "x86_64", "x32 is an ABI of x86-64")
    def test_the_kernel_ends_a_program_that_makes_a_system_call_of_the_x32_abi_in_a_build_step(
        self,
    ):
        # A system call of the ABI x32 has the bit 0x40000000 in its number.
        # 39 is getpid.
        call_getpid_of_x32 = 'python -c "import ctypes; ctypes.CDLL(None).syscall(0x40000000 | 39)"'
        self.build(
            "FROM python:3-alpine\n"
            'ARG HOST_UID\nRUN adduser -D -u "$HOST_UID" dev\n'
            f'RUN {call_getpid_of_x32}; test "$?" -eq {_STATUS_AFTER_SIGSYS}\n',
            limits_egress=False,
        )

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
        run_docker("run", "-d", "--name", self.builder_container, "busybox", "sleep", "inf")
        builder.remove_builder(self.ws, environment=self.environment())
        self.assertEqual(self.docker_names("ps", "-a"), [])

    def test_a_build_replaces_the_container_that_a_killed_run_left(self):
        run_docker("run", "-d", "--name", self.builder_container, "busybox", "sleep", "inf")
        self.build(_BASE_DOCKERFILE)
        self.assert_only_the_state_of_the_builder_remains()

    def test_the_removal_succeeds_without_a_container(self):
        builder.remove_builder(self.ws, environment=self.environment())
        self.assertEqual(self.docker_names("ps", "-a"), [])


if __name__ == "__main__":
    unittest.main()
