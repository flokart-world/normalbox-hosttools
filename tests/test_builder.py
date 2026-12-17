import contextlib
import dataclasses
import http.server
import io
import json
import os
import platform
import signal
import subprocess
import tarfile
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
from normalbox.commands import pipe_checked
from normalbox.docker_client import DockerClient, create_docker_client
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
_DOCKER_CLIENT = DockerClient(environment=_ENVIRONMENT)
_PULL = ["docker", "pull", "moby/buildkit:rootless"]
_INSPECT = ["docker", "image", "inspect", "--format", "{{.Id}}", "moby/buildkit:rootless"]
_PULL_BUILDX = ["docker", "pull", "docker/buildx-bin:latest"]
_INSPECT_BUILDX = [
    "docker",
    "image",
    "inspect",
    "--format",
    "{{.Id}}",
    "docker/buildx-bin:latest",
]
_BUILDER = "normalbox-ws-builder"
_BUILDX_SOURCE = "normalbox-ws-buildx-source"
_BUILD_DIR = "/opt/normalbox"
_REMOVE = ["docker", "rm", "--force", _BUILDER, _BUILDX_SOURCE]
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
_SHOW_OUTPUT = ["docker", "logs", _BUILDER]
_DISCARD_STATE = ["docker", "volume", "rm", "--force", "normalbox-ws_builder-state"]
_RUN = [
    "docker",
    "run",
    "--detach",
    "--name",
    _BUILDER,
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
_SEND_FILES = ["docker", "cp", "-", f"{_BUILDER}:/"]
_CREATE_BUILDX_SOURCE = [
    "docker",
    "create",
    "--name",
    _BUILDX_SOURCE,
    "buildx-image-id",
    "/buildx",
]
_COPY_BUILDX = [
    *["docker", "cp", f"{_BUILDX_SOURCE}:/buildx", "-"],
    "|",
    *["docker", "cp", "-", f"{_BUILDER}:{_BUILD_DIR}"],
]
_BUILDX_IN_BUILDER = [
    "--user",
    "1000:1000",
    "--workdir",
    _BUILD_DIR,
    _BUILDER,
    f"{_BUILD_DIR}/buildx",
]
_BUILDX = ["docker", "exec", *_BUILDX_IN_BUILDER]
_BUILDX_ON_TERMINAL = ["docker", "exec", "--tty", *_BUILDX_IN_BUILDER]
_REGISTER = [
    *_BUILDX,
    "create",
    "--name",
    "normalbox",
    "--driver",
    "remote",
    "unix:///run/user/1000/buildkit/buildkitd.sock",
]
_BAKE_ARGUMENTS = ["bake", "--builder", "normalbox", "-f", "bake.json", "--provenance=false"]
_BAKE = [*_BUILDX, *_BAKE_ARGUMENTS]
_DIGEST_BUILD_ARGUMENTS = [
    *_BAKE_ARGUMENTS,
    "--set=image.output=type=image",
    f"--metadata-file={_BUILD_DIR}/metadata.json",
    "image",
]
_BUILD_FOR_DIGEST = [*_BUILDX, *_DIGEST_BUILD_ARGUMENTS]
_BUILD_FOR_DIGEST_ON_TERMINAL = [*_BUILDX_ON_TERMINAL, *_DIGEST_BUILD_ARGUMENTS]
_READ_METADATA = ["docker", "exec", _BUILDER, "cat", f"{_BUILD_DIR}/metadata.json"]
_FIND_LOADED = ["docker", "image", "ls", "--quiet", "--no-trunc", "normalbox-workspace-ws:latest"]
_LOAD = [*_BAKE, "--set=image.output=type=docker,dest=-", "image", "|", "docker", "load"]
_PREPARE = [
    _RUN,
    _SEND_FILES,
    _CREATE_BUILDX_SOURCE,
    _COPY_BUILDX,
    _REGISTER,
]
_DIGEST_KEY = "containerimage.digest"
_DIGEST = "sha256:1234"
# The shell reports 128 plus the number of the signal that ended a program.
_STATUS_AFTER_SIGSYS = 128 + signal.SIGSYS


def _is_start(command):
    return command[:2] == ["docker", "run"]


class _FakeDocker:
    """Replaces the commands of Docker, and records them in the order of their start.

    `commands` has each command without the path of a temporary file. A
    pipe of 2 commands is 1 command with the item "|" between them. `calls`
    has the keyword arguments of each command in the same order.

    Each item of `outcomes` is a command and its outcome. A command takes
    the first outcome of its own that no command took before. The outcome
    is the result of the command, or an exception that the command raises.
    A command without an outcome succeeds. Then the read of the metadata
    gives `metadata`, which by default states _DIGEST, and any other
    command gives no output.
    """

    def __init__(self, outcomes=(), *, metadata=None):
        self.commands = []
        self.calls = []
        self.archive = None
        self._outcomes = list(outcomes)
        self._metadata = {"image": {_DIGEST_KEY: _DIGEST}} if metadata is None else metadata

    def _record(self, command, kwargs):
        recorded_command = list(command)
        if _is_start(recorded_command):
            recorded_command[_SECCOMP_OPTION_INDEX] = "seccomp=<profile>"
        self.commands.append(recorded_command)
        self.calls.append(kwargs)
        for index, (outcome_command, outcome) in enumerate(self._outcomes):
            if outcome_command == recorded_command:
                del self._outcomes[index]
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
        return None

    def run(self, command, **kwargs):
        if list(command) == _SEND_FILES:
            self.archive = kwargs["stdin"].read()
        outcome = self._record(command, kwargs)
        if outcome is not None:
            return outcome
        if list(command) == _READ_METADATA:
            return completed(stdout=json.dumps(self._metadata))
        return completed()

    def pipe(self, *, source, sink, **kwargs):
        self._record([*source, "|", *sink], kwargs)

    def call_of(self, command):
        return self.calls[self.commands.index(command)]


class BuilderCommandTest(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        # The commands depend on whether the output is a terminal, so each
        # test fixes that.
        self.stdout_isatty = self.enterContext(mock.patch("sys.stdout.isatty", return_value=False))
        self.restrict_egress = mock.Mock()
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bake_path = self.base / "written-bake.json"
        bake_path.write_text('{"target": {}}')
        self.context_dir = self.base / "context"
        self.context_dir.mkdir()
        self.bake_file = BakeFile(path=bake_path, context_dirs={"base": self.context_dir})

    def fake_docker(self, outcomes=(), *, metadata=None):
        docker = _FakeDocker(outcomes, metadata=metadata)
        self.enterContext(mock.patch("subprocess.run", side_effect=docker.run))
        self.enterContext(
            mock.patch("normalbox.docker_client.pipe_checked", side_effect=docker.pipe)
        )
        return docker

    def build(self, *, discard_state=False, apparmor_profile_name=None):
        builder.build_image(
            self.ws,
            builder_images=builder.BuilderImageSet(
                buildkit_image="image-id", buildx_image="buildx-image-id"
            ),
            apparmor_profile_name=apparmor_profile_name,
            bake_file=self.bake_file,
            discard_state=discard_state,
            docker_client=_DOCKER_CLIENT,
            restrict_egress=self.restrict_egress,
        )

    def test_the_pull_returns_the_ids_of_the_pulled_images(self):
        results = [
            completed(),
            completed(stdout="sha256:1234\n"),
            completed(),
            completed(stdout="sha256:5678\n"),
        ]
        with mock.patch("subprocess.run", side_effect=results) as run:
            builder_images = builder.pull_builder_images(docker_client=_DOCKER_CLIENT)
        self.assertEqual(
            builder_images,
            builder.BuilderImageSet(buildkit_image="sha256:1234", buildx_image="sha256:5678"),
        )
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [_PULL, _INSPECT, _PULL_BUILDX, _INSPECT_BUILDX],
        )
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"], _ENVIRONMENT)
        pull, inspect, pull_buildx, inspect_buildx = run.call_args_list
        for call in (pull, pull_buildx):
            self.assertIsNone(call.kwargs["timeout"])
        for call in (inspect, inspect_buildx):
            self.assertIsNotNone(call.kwargs["timeout"])

    def test_the_builder_runs_under_the_named_apparmor_profile(self):
        docker = self.fake_docker()
        self.build(apparmor_profile_name="profile-of-the-builder")
        run_command = docker.commands[1]
        self.assertEqual(run_command[_APPARMOR_OPTION_INDEX], "apparmor=profile-of-the-builder")

    def test_a_build_runs_on_a_builder_that_exists_only_during_the_build(self):
        docker = self.fake_docker()
        self.build()
        self.assertEqual(
            docker.commands,
            [_REMOVE, *_PREPARE, _BUILD_FOR_DIGEST, _READ_METADATA, _FIND_LOADED, _LOAD, _REMOVE],
        )
        for call in docker.calls:
            self.assertEqual(call["env"], _ENVIRONMENT)
        for command in (_BUILD_FOR_DIGEST, _LOAD):
            self.assertEqual(docker.call_of(command)["cwd"], "/")
        # The user can interrupt these commands, and they take longer on a
        # busy host.
        for command in (
            _SEND_FILES,
            _CREATE_BUILDX_SOURCE,
            _REGISTER,
            _BUILD_FOR_DIGEST,
            _READ_METADATA,
        ):
            self.assertIsNone(docker.call_of(command)["timeout"])
        for command in (_REMOVE, _RUN, _FIND_LOADED):
            self.assertIsNotNone(docker.call_of(command)["timeout"])

    def read_archive(self, docker):
        with tarfile.open(fileobj=io.BytesIO(docker.archive)) as archive:
            return {
                entry.name: (
                    entry,
                    archive.extractfile(entry).read() if entry.isfile() else None,
                )
                for entry in archive.getmembers()
            }

    def test_the_builder_gets_the_files_of_the_build_as_files_of_the_user_of_buildkit(self):
        (self.context_dir / "Dockerfile").write_text("FROM scratch\n")
        script = self.context_dir / "sub" / "script.sh"
        script.parent.mkdir()
        script.write_text("#!/bin/sh\n")
        script.chmod(0o750)
        # Only the owner can read the directory, as in the copy of the
        # build context that normalbox makes.
        self.context_dir.chmod(0o700)
        docker = self.fake_docker()
        self.build()
        entries = self.read_archive(docker)
        self.assertEqual(
            sorted(entries),
            [
                "opt/normalbox",
                "opt/normalbox/bake.json",
                "opt/normalbox/base",
                "opt/normalbox/base/Dockerfile",
                "opt/normalbox/base/sub",
                "opt/normalbox/base/sub/script.sh",
            ],
        )
        for name, (entry, _) in entries.items():
            with self.subTest(name):
                self.assertEqual((entry.uid, entry.gid), (1000, 1000))
        self.assertEqual(entries["opt/normalbox/bake.json"][1], b'{"target": {}}')
        self.assertEqual(entries["opt/normalbox/base/Dockerfile"][1], b"FROM scratch\n")
        self.assertEqual(entries["opt/normalbox"][0].mode, 0o700)
        self.assertEqual(entries["opt/normalbox/base"][0].mode, 0o700)
        self.assertEqual(entries["opt/normalbox/base/sub/script.sh"][0].mode, 0o750)

    def test_the_builder_gets_a_symbolic_link_as_a_link_and_not_the_file_that_it_names(self):
        # The copy of the build context that normalbox makes has no link,
        # but the archive must store a symbolic link of any build context
        # as a link.
        outside = self.base / "outside"
        outside.write_text("content outside the build context\n")
        (self.context_dir / "file-link").symlink_to(outside)
        (self.context_dir / "directory-link").symlink_to(self.base)
        docker = self.fake_docker()
        self.build()
        entries = self.read_archive(docker)
        self.assertEqual(
            sorted(entries),
            [
                "opt/normalbox",
                "opt/normalbox/bake.json",
                "opt/normalbox/base",
                "opt/normalbox/base/directory-link",
                "opt/normalbox/base/file-link",
            ],
        )
        for name, target in (("file-link", outside), ("directory-link", self.base)):
            entry, content = entries[f"opt/normalbox/base/{name}"]
            self.assertTrue(entry.issym())
            self.assertEqual(entry.linkname, str(target))
            self.assertIsNone(content)
        self.assertNotIn(b"content outside the build context", docker.archive)

    def test_a_build_does_not_start_buildx_when_a_file_of_the_build_cannot_be_read(self):
        self.bake_file = BakeFile(
            path=self.bake_file.path, context_dirs={"base": self.base / "missing"}
        )
        docker = self.fake_docker()
        with self.assertRaisesRegex(CommandError, "^cannot read the files of the build: "):
            self.build()
        self.assertEqual(docker.commands, [_REMOVE, _RUN, _FIND_EXITED, _REMOVE])

    def commands_with_a_terminal(self, docker):
        return [command for command in docker.commands if "--tty" in command]

    def test_buildx_gets_a_terminal_for_the_first_build_when_the_output_is_a_terminal(self):
        self.stdout_isatty.return_value = True
        docker = self.fake_docker()
        self.build()
        self.assertEqual(self.commands_with_a_terminal(docker), [_BUILD_FOR_DIGEST_ON_TERMINAL])

    def test_buildx_gets_no_terminal_when_the_output_is_no_terminal(self):
        docker = self.fake_docker()
        self.build()
        self.assertEqual(self.commands_with_a_terminal(docker), [])

    def test_a_build_does_not_load_the_image_that_docker_has(self):
        docker = self.fake_docker([(_FIND_LOADED, completed(stdout=f"{_DIGEST}\n"))])
        self.build()
        self.assertEqual(
            docker.commands,
            [_REMOVE, *_PREPARE, _BUILD_FOR_DIGEST, _READ_METADATA, _FIND_LOADED, _REMOVE],
        )

    def test_a_build_loads_the_image_when_docker_has_another_image(self):
        docker = self.fake_docker([(_FIND_LOADED, completed(stdout="sha256:5678\n"))])
        self.build()
        self.assertEqual(docker.commands[-3:], [_FIND_LOADED, _LOAD, _REMOVE])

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
            docker = _FakeDocker(metadata=metadata)
            with (
                self.subTest(metadata=metadata),
                mock.patch("subprocess.run", side_effect=docker.run),
                mock.patch("normalbox.docker_client.pipe_checked", side_effect=docker.pipe),
                self.assertRaisesRegex(CommandError, "^cannot read the digest of the built image"),
            ):
                self.build()
            self.assertEqual(
                docker.commands,
                [_REMOVE, *_PREPARE, _BUILD_FOR_DIGEST, _READ_METADATA, _FIND_EXITED, _REMOVE],
            )

    def test_a_build_fails_when_the_metadata_of_the_build_is_no_json(self):
        docker = self.fake_docker([(_READ_METADATA, completed(stdout="not json"))])
        with self.assertRaisesRegex(CommandError, "^cannot read the digest of the built image"):
            self.build()
        self.assertEqual(docker.commands[-2:], [_FIND_EXITED, _REMOVE])

    def test_a_failed_load_removes_the_builder(self):
        docker = self.fake_docker([(_LOAD, CommandError("the load failed"))])
        with self.assertRaisesRegex(CommandError, "^the load failed$"):
            self.build()
        self.assertEqual(docker.commands[-4:], [_FIND_LOADED, _LOAD, _FIND_EXITED, _REMOVE])

    def test_a_failed_copy_of_buildx_removes_the_builder_and_the_source_of_buildx(self):
        docker = self.fake_docker([(_COPY_BUILDX, CommandError("the copy failed"))])
        with self.assertRaisesRegex(CommandError, "^the copy failed$"):
            self.build()
        self.assertEqual(
            docker.commands,
            [
                _REMOVE,
                _RUN,
                _SEND_FILES,
                _CREATE_BUILDX_SOURCE,
                _COPY_BUILDX,
                _FIND_EXITED,
                _REMOVE,
            ],
        )

    def test_the_builder_starts_with_the_seccomp_profile_of_the_builder(self):
        profiles = []
        docker = _FakeDocker()

        def read_profile(command, **kwargs):
            if _is_start(command):
                path = command[_SECCOMP_OPTION_INDEX].removeprefix("seccomp=")
                profiles.append(json.loads(Path(path).read_text()))
            return docker.run(command, **kwargs)

        with (
            mock.patch("subprocess.run", side_effect=read_profile),
            mock.patch("normalbox.docker_client.pipe_checked", side_effect=docker.pipe),
        ):
            self.build()
        self.assertEqual(profiles, [seccomp.build_builder_profile()])

    def test_the_container_of_the_builder_gets_the_egress_limits_before_it_gets_a_file(self):
        commands_before_the_limits = []
        docker = self.fake_docker()
        self.restrict_egress.side_effect = lambda container_name: commands_before_the_limits.extend(
            docker.commands
        )
        self.build()
        self.restrict_egress.assert_called_once_with(_BUILDER)
        self.assertEqual(commands_before_the_limits, [_REMOVE, _RUN])

    def test_a_build_does_not_run_when_the_egress_limits_cannot_be_loaded(self):
        self.restrict_egress.side_effect = CommandError("nft failed")
        docker = self.fake_docker()
        with self.assertRaisesRegex(CommandError, "^nft failed$"):
            self.build()
        self.assertEqual(docker.commands, [_REMOVE, _RUN, _FIND_EXITED, _REMOVE])

    def test_a_build_can_discard_the_state_of_the_builder_first(self):
        docker = self.fake_docker()
        self.build(discard_state=True)
        self.assertEqual(docker.commands[:3], [_REMOVE, _DISCARD_STATE, _RUN])

    def test_a_build_does_not_start_a_builder_when_the_old_container_cannot_be_removed(self):
        docker = self.fake_docker([(_REMOVE, completed(returncode=1))])
        with self.assertRaisesRegex(CommandError, "'docker rm .*' failed with status 1"):
            self.build()
        self.assertEqual(docker.commands, [_REMOVE])

    def test_an_interrupted_start_of_the_builder_removes_the_builder(self):
        docker = self.fake_docker([(_RUN, KeyboardInterrupt())])
        with self.assertRaises(KeyboardInterrupt):
            self.build()
        self.assertEqual(docker.commands, [_REMOVE, _RUN, _REMOVE])
        self.assertEqual(self.stderr.getvalue(), "")

    def test_a_failed_build_removes_the_builder(self):
        docker = self.fake_docker([(_BUILD_FOR_DIGEST, completed(returncode=1))])
        with self.assertRaisesRegex(CommandError, "'docker exec .* bake .*' failed with status 1"):
            self.build()
        self.assertEqual(
            docker.commands, [_REMOVE, *_PREPARE, _BUILD_FOR_DIGEST, _FIND_EXITED, _REMOVE]
        )
        self.assertEqual(self.stderr.getvalue(), "")

    def test_a_failed_build_shows_the_output_of_a_builder_that_exited(self):
        self.restrict_egress.side_effect = CommandError("nft failed")
        docker = self.fake_docker([(_FIND_EXITED, completed(stdout="1234\n"))])
        with self.assertRaisesRegex(CommandError, "^nft failed$"):
            self.build()
        self.assertEqual(docker.commands, [_REMOVE, _RUN, _FIND_EXITED, _SHOW_OUTPUT, _REMOVE])
        for command in (_FIND_EXITED, _SHOW_OUTPUT):
            self.assertEqual(docker.call_of(command)["env"], _ENVIRONMENT)
            self.assertIsNotNone(docker.call_of(command)["timeout"])
        self.assertNotEqual(docker.call_of(_SHOW_OUTPUT)["stdout"], subprocess.PIPE)
        self.assertEqual(
            self.stderr.getvalue(),
            "normalbox: warning: the builder exited. Its output follows.\n",
        )

    def test_an_interrupted_search_for_the_exited_builder_removes_the_builder(self):
        docker = self.fake_docker(
            [(_BUILD_FOR_DIGEST, completed(returncode=1)), (_FIND_EXITED, KeyboardInterrupt())]
        )
        with self.assertRaises(KeyboardInterrupt):
            self.build()
        self.assertEqual(docker.commands[-3:], [_BUILD_FOR_DIGEST, _FIND_EXITED, _REMOVE])

    def test_a_failed_build_reports_its_error_when_the_output_cannot_be_shown(self):
        docker = self.fake_docker(
            [
                (_BUILD_FOR_DIGEST, completed(returncode=1)),
                (_FIND_EXITED, completed(returncode=2)),
            ]
        )
        with self.assertRaisesRegex(CommandError, "'docker exec .* bake .*' failed with status 1"):
            self.build()
        self.assertEqual(docker.commands[-3:], [_BUILD_FOR_DIGEST, _FIND_EXITED, _REMOVE])
        self.assertRegex(
            self.stderr.getvalue(),
            "warning: cannot show the output of the builder: 'docker ps .*' failed with status 2",
        )

    def test_an_interrupted_build_removes_the_builder(self):
        docker = self.fake_docker([(_BUILD_FOR_DIGEST, KeyboardInterrupt())])
        with self.assertRaises(KeyboardInterrupt):
            self.build()
        self.assertEqual(docker.commands[-2:], [_BUILD_FOR_DIGEST, _REMOVE])

    def test_a_failed_build_reports_its_error_when_the_builder_cannot_be_removed(self):
        self.fake_docker(
            [
                (_REMOVE, completed()),
                (_BUILD_FOR_DIGEST, completed(returncode=1)),
                (_REMOVE, completed(returncode=2)),
            ]
        )
        with self.assertRaisesRegex(CommandError, "'docker exec .* bake .*' failed with status 1"):
            self.build()
        self.assertRegex(
            self.stderr.getvalue(),
            "warning: cannot remove the builder: 'docker rm .*' failed with status 2",
        )

    def test_a_build_fails_when_the_builder_cannot_be_removed(self):
        self.fake_docker([(_REMOVE, completed()), (_REMOVE, completed(returncode=2))])
        with self.assertRaisesRegex(CommandError, "'docker rm .*' failed with status 2"):
            self.build()

    def test_the_removal_removes_the_containers_of_the_builder(self):
        docker = self.fake_docker()
        builder.remove_builder(self.ws, docker_client=_DOCKER_CLIENT)
        self.assertEqual(docker.commands, [_REMOVE])
        self.assertEqual(docker.calls[0]["env"], _ENVIRONMENT)
        self.assertIsNotNone(docker.calls[0]["timeout"])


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
        cls.builder_images = builder.pull_builder_images(
            docker_client=DockerClient(environment=None)
        )
        test_buildkit_image = os.environ.get("NORMALBOX_TEST_BUILDKIT_IMAGE")
        if test_buildkit_image:
            cls.builder_images = dataclasses.replace(
                cls.builder_images, buildkit_image=test_buildkit_image
            )
        cls.egress_image_id = egress_image.build(
            no_cache=False, docker_client=create_docker_client()
        )
        # The image has ncat, with which the peers listen.
        cls.ncat_image_id = sidecar_image.build(
            no_cache=False, docker_client=create_docker_client()
        )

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

    def prepare_docker_client(self):
        config_dir = Path(tempfile.mkdtemp(dir=self.base))
        environment = build_environment.prepare_build_environment(config_dir=config_dir)
        return DockerClient(environment=environment)

    def restrict_builder_egress(self, container_name):
        builder_egress.restrict(
            container=container_name,
            image=self.egress_image_id,
            docker_client=create_docker_client(),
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
                builder_images=self.builder_images,
                apparmor_profile_name=None,
                bake_file=bake_file,
                discard_state=discard_state,
                docker_client=self.prepare_docker_client(),
                restrict_egress=self.restrict_builder_egress if limits_egress else mock.Mock(),
            )

    def build_and_count_loads(self, dockerfile_text):
        """Builds `dockerfile_text`, and returns how many commands loaded the image into Docker."""
        with mock.patch(
            "normalbox.docker_client.pipe_checked", wraps=pipe_checked
        ) as recorded_pipe:
            self.build(dockerfile_text)
        sinks = [call.kwargs["sink"] for call in recorded_pipe.call_args_list]
        return sinks.count(["docker", "load"])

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
        self.builder_images = dataclasses.replace(self.builder_images, buildkit_image=exiting_image)
        output = self.base / "stderr"
        with capture_stderr_fd(output), self.assertRaises(CommandError):
            self.build(_BASE_DOCKERFILE)
        self.assertIn("output-of-the-builder\n", output.read_text())
        self.assert_only_the_state_of_the_builder_remains()

    def test_a_build_cannot_run_a_privileged_step(self):
        with self.assertRaises(CommandError):
            self.build("FROM busybox\nRUN --security=insecure true\n")
        self.assert_only_the_state_of_the_builder_remains()

    @contextlib.contextmanager
    def serve_on_the_loopback_interface_of_the_host(self):
        """Gives a server that records the path of each request in its list `paths`."""
        server = http.server.HTTPServer(("127.0.0.1", 0), _RecordingHandler)
        server.paths = []
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_a_build_cannot_read_the_loopback_interface_of_the_host(self):
        with (
            self.serve_on_the_loopback_interface_of_the_host() as server,
            self.assertRaises(CommandError),
        ):
            self.build(f"FROM busybox\nADD http://127.0.0.1:{server.server_port}/file /file\n")
        self.assertEqual(server.paths, [])

    def serve_in_namespace_of(self, container, *, port, status, headers=()):
        """Starts a server in the network namespace of `container`, and returns its container.

        The server answers each request with `status` and `headers`, and
        writes the first line of the request to its standard error.
        """
        response = "\\r\\n".join(
            [f"HTTP/1.1 {status}", *headers, "Content-Length: 0", "Connection: close", "", ""]
        )
        return start_container(
            self,
            *("ncat", "-lk", str(port)),
            *("--sh-exec", f"read -r request; echo \"$request\" >&2; printf '{response}'"),
            image=self.ncat_image_id,
            options=("--network", f"container:{container}"),
        )

    def test_a_registry_cannot_make_buildx_request_the_loopback_interface_of_the_host(self):
        # A registry names the URL of its token server in the challenge of
        # a response, and the client of BuildKit requests that URL
        # (FetchToken() in session/auth/authprovider/authprovider.go of
        # BuildKit v0.35.1).
        registry_port = 5000
        token_servers_of_the_builder = []

        def start_servers(*, builder_container, token_server_port):
            # The registry is at a loopback address of the builder. Without
            # a configuration, BuildKit uses HTTP without TLS only for a
            # registry at such an address (fillInsecureOpts() in
            # util/resolver/resolver.go of BuildKit v0.35.1).
            self.serve_in_namespace_of(
                builder_container,
                port=registry_port,
                status="401 Unauthorized",
                headers=[
                    f'WWW-Authenticate: Bearer realm="http://127.0.0.1:{token_server_port}/token"'
                ],
            )
            # This server has the address and the port of the server of
            # the host. So a request for the URL of the challenge arrives
            # at the server whose network namespace Buildx runs in.
            token_servers_of_the_builder.append(
                self.serve_in_namespace_of(
                    builder_container, port=token_server_port, status="404 Not Found"
                )
            )

        with self.serve_on_the_loopback_interface_of_the_host() as server:
            self.restrict_builder_egress = lambda container_name: start_servers(
                builder_container=container_name, token_server_port=server.server_port
            )
            with self.assertRaises(CommandError):
                self.build(f"FROM 127.0.0.1:{registry_port}/image\n")
        (token_server_of_the_builder,) = token_servers_of_the_builder
        self.assertIn("GET /token", run_docker("logs", token_server_of_the_builder).stderr)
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
        builder.remove_builder(self.ws, docker_client=self.prepare_docker_client())
        self.assertEqual(self.docker_names("ps", "-a"), [])

    def test_a_build_replaces_the_container_that_a_killed_run_left(self):
        run_docker("run", "-d", "--name", self.builder_container, "busybox", "sleep", "inf")
        self.build(_BASE_DOCKERFILE)
        self.assert_only_the_state_of_the_builder_remains()

    def test_the_removal_succeeds_without_a_container(self):
        builder.remove_builder(self.ws, docker_client=self.prepare_docker_client())
        self.assertEqual(self.docker_names("ps", "-a"), [])


if __name__ == "__main__":
    unittest.main()
