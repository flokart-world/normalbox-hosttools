import contextlib
import enum
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import unittest
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple
from unittest import mock

from normalbox import harness, image
from normalbox.config import Config
from normalbox.features.base import ImageLayer
from normalbox.features.vscode import VscodeConfiguration
from normalbox.flavors import Flavor
from normalbox.releases import EditorRelease
from normalbox.workspace import Workspace
from tests.docker_build_fixtures import (
    RELEASE,
    assert_declares_every_build_arg,
    build_args,
    option_values,
    with_check_call,
)
from tests.grant_fixtures import make_grant

DOCKERFILE = (image.LAYER_CONTEXT / "Dockerfile").read_text()
# VS Code 1.148.0, so that the build of the layer can download its CLI. The
# hash is sha256hash of
# https://update.code.visualstudio.com/api/versions/commit:661626d0e72f97806550790a98fb87116c9db825/cli-alpine-x64/stable
REAL_RELEASE = EditorRelease(
    commit="661626d0e72f97806550790a98fb87116c9db825",
    cli_sha256="2b31f4889230c5a70eeba92ff94c90a448c6c20f831c6aa542c89423b25496ae",
)
# The base image needs the commands that the layer runs.
BASE_DOCKERFILE = """\
FROM debian:trixie-slim
ARG BASE_UID
RUN apt-get update -qq && apt-get install -y -qq curl ca-certificates >/dev/null \\
    && useradd -m -u "$BASE_UID" dev
"""


def build_contexts(command):
    """Returns the directory of each named build context of `command`."""
    return {
        name: Path(directory)
        for name, directory in option_values(command, "--build-context").items()
    }


class LayerBuild(NamedTuple):
    ws: Workspace
    result: subprocess.CompletedProcess


class EntrypointRun(NamedTuple):
    result: subprocess.CompletedProcess
    # Reads a file of the stopped container.
    read: Callable[[str], str]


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
    """A layer whose context holds a Dockerfile with `text`, and the configurations it got."""

    def __init__(self, text):
        self.text = text

    def write_context(self, directory, configurations):
        (directory / "Dockerfile").write_text(self.text)
        (directory / "configurations").write_text(repr(dict(configurations)))


@contextlib.contextmanager
def layer_command(ws, *, user="dev", release=RELEASE, no_cache=False):
    """Gives the command that builds the layer of the host tools for `ws` without features."""
    with image.layer_build_commands(
        ws, Config(user=user), release, image_layers=(), no_cache=no_cache
    ) as commands:
        (command,) = commands
        yield command


class BuildLayerCommandTest(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))

    def command(self, *, ws=None, no_cache=False):
        return layer_command(ws or self.ws, no_cache=no_cache)

    def test_builds_the_layers_of_the_features_in_order_before_the_layer_of_the_host_tools(self):
        flavor = Flavor(app="vscode", configurations={"vscode": VscodeConfiguration()})
        ws = Workspace(make_grant(name="ws", path=Path("/w/ws"), flavor=flavor))
        layers = (FakeImageLayer("FROM first\n"), FakeImageLayer("FROM second\n"))
        with image.layer_build_commands(
            ws, Config(user="dev"), RELEASE, image_layers=layers, no_cache=True
        ) as commands:
            first, second, last = commands
            for command, name, base, text in (
                (first, "normalbox-ws-feature-0", "normalbox-ws-base", "FROM first\n"),
                (second, "normalbox-ws-feature-1", "normalbox-ws-feature-0", "FROM second\n"),
            ):
                with self.subTest(name):
                    self.assertEqual(command[command.index("-t") + 1], name)
                    self.assertIn("--no-cache", command)
                    self.assertEqual(build_args(command), {"BASE": base, "USER": "dev"})
                    context_dir = Path(command[-1])
                    self.assertEqual((context_dir / "Dockerfile").read_text(), text)
                    self.assertEqual(
                        (context_dir / "configurations").read_text(),
                        repr({"vscode": VscodeConfiguration()}),
                    )
            self.assertEqual(last[last.index("-t") + 1], "normalbox-ws")
            self.assertEqual(build_args(last)["BASE"], "normalbox-ws-feature-1")

    def test_passes_the_directory_of_the_harness(self):
        with self.command() as command:
            files = sorted(path.name for path in build_contexts(command)["harness"].iterdir())
        self.assertEqual(files, ["harness.vsix"])
        self.assertIn("COPY --from=harness harness.vsix ", DOCKERFILE)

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

    def test_passes_the_release_of_the_editor(self):
        with self.command() as command:
            args = build_args(command)
        self.assertEqual(args["VSCODE_COMMIT"], RELEASE.commit)
        self.assertEqual(args["VSCODE_CLI_URL"], RELEASE.cli_url)
        self.assertEqual(args["VSCODE_CLI_SHA256"], RELEASE.cli_sha256)

    def test_passes_the_id_of_the_harness(self):
        with self.command() as command:
            self.assertEqual(build_args(command)["HARNESS_ID"], "normalbox.harness")

    def configuration_defaults(self, ws):
        with self.command(ws=ws) as command:
            directory = build_contexts(command)["harness"]
            with zipfile.ZipFile(directory / harness.VSIX_FILE_NAME) as archive:
                package = json.loads(archive.read("extension/package.json"))
        return package["contributes"]["configurationDefaults"]

    def test_the_harness_gives_the_settings_of_vscode_in_the_flavor(self):
        flavor = Flavor(
            app="vscode",
            configurations={
                "vscode": VscodeConfiguration(settings={"claudeCode.useTerminal": True})
            },
        )
        ws = Workspace(make_grant(name="ws", path=Path("/w/ws"), flavor=flavor))
        self.assertEqual(
            self.configuration_defaults(ws),
            {
                "terminal.integrated.enableKittyKeyboardProtocol": False,
                "terminal.integrated.rightClickBehavior": "nothing",
                "claudeCode.useTerminal": True,
            },
        )

    def test_the_harness_gives_only_its_defaults_without_a_configuration_of_vscode(self):
        self.assertEqual(
            self.configuration_defaults(self.ws),
            {
                "terminal.integrated.enableKittyKeyboardProtocol": False,
                "terminal.integrated.rightClickBehavior": "nothing",
            },
        )


class DockerfileTest(unittest.TestCase):
    def test_declares_every_build_arg_of_the_command(self):
        ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))
        with layer_command(ws) as command:
            assert_declares_every_build_arg(self, DOCKERFILE, command)

    def test_sets_the_names_of_the_image(self):
        names = set(re.findall(r"^ENV (\w+)=", DOCKERFILE, re.MULTILINE))
        self.assertEqual(names, {"NORMALBOX_COMMIT", "NORMALBOX_HARNESS_ID"})
        self.assertEqual(image.IMAGE_ENV_NAMES, names)


# The stub editor waits at most this long for each of its 2 events.
STUB_WAIT_IN_SEC = 60
# The time for the start of the container and for the steps of the
# entrypoint, which take a few seconds.
STARTUP_MARGIN_IN_SEC = 30
ENTRYPOINT_RUN_TIMEOUT_IN_SEC = 2 * STUB_WAIT_IN_SEC + STARTUP_MARGIN_IN_SEC
# Replaces `code serve-web`. The stub has the following modes:
# - It records NORMALBOX_STATUS_DIR of its environment, and the mode of
#   XDG_RUNTIME_DIR when the variable is set.
# - By default, it makes a server CLI after the first request, and runs until
#   the start script has run. The CLI records its arguments, and fails for
#   bad.extension. Its list of the installed extensions has the following
#   ids, and an uninstalled id leaves the list. Like the real CLI, it
#   ignores the case of an id.
#   - normalbox.harness, the harness.
#   - normalbox.status, a dropped extension of normalbox.
#   - normalbox.configured, which the configuration names in another case.
#   - Other.Extension, of another publisher, which the configuration does
#     not name.
#   - Removed.Extension, which a test can put in the record.
# - STUB_FAIL_HARNESS makes the CLI fail for the harness.
# - STUB_FAIL_LIST makes the CLI fail to list the installed extensions.
# - STUB_FAIL_UNINSTALL makes the CLI fail to uninstall an extension.
# - STUB_NO_SERVER makes no CLI.
# - STUB_EDITOR_STATUS makes the stub exit at once with that status.
STUB_EDITOR = """\
#!/bin/sh
echo "${NORMALBOX_STATUS_DIR:-}" >/tmp/editor-status-dir
if [ -n "${XDG_RUNTIME_DIR:-}" ]; then
    stat -c %a "$XDG_RUNTIME_DIR" >/tmp/editor-runtime-dir-mode
fi
if [ -n "${STUB_EDITOR_STATUS:-}" ]; then
    exit "$STUB_EDITOR_STATUS"
fi
if [ -z "${STUB_NO_SERVER:-}" ]; then
    # serve-web downloads the server on the first request.
    for _ in $(seq @STUB_WAIT_IN_SEC@); do
        [ -e /tmp/curl-config ] && break
        sleep 1
    done
    cli="$HOME/.vscode/cli/serve-web/$NORMALBOX_COMMIT/bin/code-server"
    mkdir -p "${cli%/*}"
    cat >"$cli" <<'CLI'
#!/bin/sh
echo "$*" >>/tmp/stub-calls
: >>/tmp/stub-uninstalled
case "$1" in
    --list-extensions)
        [ -z "${STUB_FAIL_LIST:-}" ] || exit 1
        printf '%s\\n' normalbox.harness normalbox.status normalbox.configured \\
            Other.Extension Removed.Extension \\
            | grep -vixF -f /tmp/stub-uninstalled
        exit 0 ;;
    --uninstall-extension)
        [ -z "${STUB_FAIL_UNINSTALL:-}" ] || exit 1
        echo "$2" >>/tmp/stub-uninstalled
        exit 0 ;;
esac
case "$2" in
    bad.extension) exit 1 ;;
    *.vsix) [ -z "${STUB_FAIL_HARNESS:-}" ] ;;
esac
CLI
    chmod 755 "$cli"
fi
for _ in $(seq @STUB_WAIT_IN_SEC@); do
    [ -e /tmp/start-script-ran ] && exit 0
    sleep 1
done
exit 9
""".replace("@STUB_WAIT_IN_SEC@", str(STUB_WAIT_IN_SEC))
VOLUME_DIRS = {
    ".vscode": "755",
    ".vscode/cli": "755",
    ".vscode-server": "755",
    ".ssh": "700",
}
RECORD_NAME = "configured-extensions"
RECORD_PATH = f"/home/dev/.vscode-server/normalbox/{RECORD_NAME}"
RECORD_SENTINEL = "sentinel"


class BrokenRecord(enum.Enum):
    # The record is a directory with the file RECORD_SENTINEL, so cat cannot
    # read it.
    UNREADABLE = enum.auto()
    # The directory of the record is a file, so the record can be neither
    # read nor written.
    UNWRITABLE = enum.auto()


# The record that the configuration of ENTRYPOINT_ENV makes. The record keeps
# the ids in lower case.
CONFIGURED_RECORD = "bad.extension\ngood.extension\nnormalbox.configured\n"


def uninstall_calls(read):
    """Returns the calls of the stub CLI that uninstalled an extension."""
    return [call for call in read("/tmp/stub-calls").splitlines() if "--uninstall" in call]


ENTRYPOINT_ENV = {
    "NORMALBOX_WORKSPACE": "/home/dev/ws",
    "NORMALBOX_EDITOR_PORT": "8000",
    "NORMALBOX_EXTENSIONS": "bad.extension good.extension NormalBox.Configured@1.0.0",
}


# Replaces curl, and records its arguments and its config from stdin.
STUB_CURL = """\
#!/bin/sh
echo "$*" >>/tmp/curl-argv
cat >>/tmp/curl-config
"""
FAILING_START_SCRIPT = "touch /tmp/start-script-ran\necho 'the start script ran'\nexit 1\n"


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
        subprocess.run(
            ["docker", "build", "-q", "-t", image.base_image_name(ws)]
            + ["--build-arg", f"BASE_UID={base_uid or os.getuid()}", "-"],
            input=BASE_DOCKERFILE,
            text=True,
            capture_output=True,
            check=True,
        )
        return ws

    @classmethod
    def build(cls, *, base_uid=None, user="dev", release=REAL_RELEASE):
        """Builds the layer on a base image whose user dev has `base_uid`.

        Returns the workspace and the result of the build of the layer. A
        call with the arguments of an earlier call returns the earlier build.
        """
        key = (base_uid, user, release)
        if key not in cls._builds:
            ws = cls.build_base(base_uid=base_uid)
            with layer_command(ws, user=user, release=release) as command:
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

    def run_entrypoint(self, ws, *, env, server_download_timeout_in_sec=None, record=None):
        """Runs the entrypoint of the image of `ws` with the stub editor.

        When `record` is a string, the record of the configured extensions
        holds it. A BrokenRecord makes a record that the entrypoint cannot
        use.
        When `server_download_timeout_in_sec` is given, the entrypoint of the
        image is replaced with a copy that has only that value changed.
        The files are copied, because the source of a bind mount
        can be on another machine than the Docker daemon.
        """
        container = f"normalbox-{ws.name}-{uuid.uuid4().hex[:8]}"
        self.addCleanup(subprocess.run, ["docker", "rm", "-f", container], capture_output=True)
        options = [item for name, value in env.items() for item in ("-e", f"{name}={value}")]
        subprocess.run(
            ["docker", "create", "--name", container, *options, image.image_name(ws)],
            capture_output=True,
            check=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            files = Path(tmp)
            (files / "normalbox").mkdir()
            (files / "normalbox" / "token").write_text("token\n")
            (files / "ws" / ".normalbox").mkdir(parents=True)
            (files / "ws" / ".normalbox" / "start.sh").write_text(FAILING_START_SCRIPT)
            (files / "code").write_text(STUB_EDITOR)
            (files / "code").chmod(0o755)
            (files / "curl").write_text(STUB_CURL)
            (files / "curl").chmod(0o755)
            copies = [
                ("curl", "/usr/local/bin/curl"),
                ("normalbox", "/run/"),
                ("ws", "/home/dev/"),
                ("code", "/usr/local/bin/code"),
            ]
            if record is not None:
                record_dir = files / "record" / "normalbox"
                record_dir.parent.mkdir()
                if record is BrokenRecord.UNWRITABLE:
                    record_dir.write_text("")
                elif record is BrokenRecord.UNREADABLE:
                    (record_dir / RECORD_NAME).mkdir(parents=True)
                    (record_dir / RECORD_NAME / RECORD_SENTINEL).write_text("")
                else:
                    record_dir.mkdir()
                    (record_dir / RECORD_NAME).write_text(record)
                copies.append(("record/normalbox", "/home/dev/.vscode-server/"))
            if server_download_timeout_in_sec is not None:
                setting = "server_download_timeout_in_sec="
                original_entrypoint = (image.LAYER_CONTEXT / "entrypoint.sh").read_text()
                self.assertEqual(original_entrypoint.count(f"\n{setting}"), 1)
                short_timeout_entrypoint = re.sub(
                    rf"^{setting}\d+$",
                    f"{setting}{server_download_timeout_in_sec}",
                    original_entrypoint,
                    flags=re.MULTILINE,
                )
                (files / "entrypoint.sh").write_text(short_timeout_entrypoint)
                (files / "entrypoint.sh").chmod(0o755)
                copies.append(("entrypoint.sh", "/usr/local/lib/normalbox/entrypoint.sh"))
            for source, target in copies:
                subprocess.run(
                    ["docker", "cp", str(files / source), f"{container}:{target}"],
                    capture_output=True,
                    check=True,
                )
        run = subprocess.run(
            ["docker", "start", "-a", container],
            text=True,
            capture_output=True,
            timeout=ENTRYPOINT_RUN_TIMEOUT_IN_SEC,
        )

        def read(path):
            archive = subprocess.run(
                ["docker", "cp", f"{container}:{path}", "-"], capture_output=True, check=True
            ).stdout
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                return tar.extractfile(Path(path).name).read().decode()

        return EntrypointRun(run, read)

    def test_installs_the_cli_of_the_release(self):
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        script = 'id -u; echo "$NORMALBOX_COMMIT"; code --version'
        output = subprocess.run(
            ["docker", "run", "--rm", "--entrypoint", "sh", image.image_name(ws), "-c", script],
            text=True,
            capture_output=True,
            check=True,
        ).stdout.splitlines()
        self.assertEqual(output[:2], [str(os.getuid()), REAL_RELEASE.commit])
        self.assertIn(f"(commit {REAL_RELEASE.commit})", output[2])

    def test_passes_the_build_checks(self):
        ws = self.build_base()
        with layer_command(ws, release=REAL_RELEASE) as command:
            result = subprocess.run(with_check_call(command), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_gives_the_user_the_mount_points_of_the_volumes(self):
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        script = 'cd "$HOME" && stat -c "%U %a %n" ' + " ".join(VOLUME_DIRS)
        output = self.run_shell(ws, script).splitlines()
        self.assertEqual(output, [f"dev {VOLUME_DIRS[name]} {name}" for name in VOLUME_DIRS])

    def test_stops_when_the_user_has_another_uid(self):
        _, result = self.build(base_uid=os.getuid() + 1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"but the host user has uid {os.getuid()}", result.stderr)

    def test_stops_when_the_image_has_no_user(self):
        _, result = self.build(user="absent")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("the image has no user absent", result.stderr)

    def test_stops_when_the_cli_has_another_hash(self):
        release = EditorRelease(commit=REAL_RELEASE.commit, cli_sha256="0" * 64)
        _, result = self.build(release=release)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"the CLI of VS Code {REAL_RELEASE.commit} does not have", result.stderr)

    def run_built_entrypoint(self, env=ENTRYPOINT_ENV, *, record=None):
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        run = self.run_entrypoint(ws, env=env, record=record)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        return run

    def test_entrypoint_keeps_the_editor_after_failures(self):
        result, read = self.run_built_entrypoint()
        problems = ["cannot install bad.extension", "/home/dev/ws/.normalbox/start.sh failed"]
        self.assertEqual(read("/tmp/normalbox/problems").splitlines(), problems)
        log = read("/tmp/normalbox/start.log")
        self.assertIn("the start script ran", log)
        for problem in problems:
            self.assertIn(f"normalbox: {problem}", result.stderr)
            self.assertIn(f"normalbox: {problem}", log)

    def test_entrypoint_installs_the_harness_first_and_removes_dropped_extensions(self):
        _, read = self.run_built_entrypoint()
        self.assertEqual(
            read("/tmp/stub-calls").splitlines(),
            [
                "--install-extension /usr/local/lib/normalbox/harness.vsix",
                "--list-extensions",
                "--uninstall-extension normalbox.status",
                "--list-extensions",
                "--install-extension bad.extension",
                "--install-extension good.extension",
                "--install-extension NormalBox.Configured@1.0.0",
            ],
        )

    def test_entrypoint_records_the_configured_extensions(self):
        _, read = self.run_built_entrypoint()
        self.assertEqual(read(RECORD_PATH), CONFIGURED_RECORD)

    def test_entrypoint_removes_extensions_that_the_configuration_no_longer_names(self):
        _, read = self.run_built_entrypoint(
            record="removed.extension\ngood.extension\nnormalbox.status\n"
        )
        self.assertEqual(
            uninstall_calls(read),
            [
                "--uninstall-extension normalbox.status",
                "--uninstall-extension removed.extension",
            ],
        )
        self.assertEqual(read(RECORD_PATH), CONFIGURED_RECORD)

    def test_entrypoint_keeps_a_harness_whose_id_has_another_case(self):
        _, read = self.run_built_entrypoint(
            {**ENTRYPOINT_ENV, "NORMALBOX_HARNESS_ID": "NormalBox.Harness"}
        )
        self.assertEqual(uninstall_calls(read), ["--uninstall-extension normalbox.status"])

    def test_entrypoint_keeps_a_record_that_cannot_be_read(self):
        _, read = self.run_built_entrypoint(record=BrokenRecord.UNREADABLE)
        self.assertIn(
            f"cannot read {RECORD_PATH}, so the extensions that the record lists were not removed",
            read("/tmp/normalbox/problems").splitlines(),
        )
        self.assertEqual(uninstall_calls(read), ["--uninstall-extension normalbox.status"])
        self.assertEqual(read(f"{RECORD_PATH}/{RECORD_SENTINEL}"), "")
        for new_record in (f"{RECORD_PATH}.new", f"{RECORD_PATH}/{RECORD_NAME}.new"):
            with self.assertRaises(subprocess.CalledProcessError):
                read(new_record)

    def test_entrypoint_reports_a_record_that_cannot_be_written(self):
        _, read = self.run_built_entrypoint(record=BrokenRecord.UNWRITABLE)
        self.assertIn(
            f"cannot write {RECORD_PATH}, so an extension that is later removed from"
            " the configuration can remain installed",
            read("/tmp/normalbox/problems").splitlines(),
        )
        self.assertIn("--install-extension good.extension", read("/tmp/stub-calls").splitlines())

    def test_entrypoint_gives_the_token_to_curl_only_through_stdin(self):
        _, read = self.run_built_entrypoint()
        self.assertNotIn("token", read("/tmp/curl-argv"))
        self.assertIn('url = "http://127.0.0.1:8000/?tkn=token"', read("/tmp/curl-config"))

    def test_entrypoint_gives_the_editor_the_status_dir(self):
        _, read = self.run_built_entrypoint()
        self.assertEqual(read("/tmp/editor-status-dir"), "/tmp/normalbox\n")

    def test_entrypoint_creates_the_runtime_dir_before_the_editor_starts(self):
        _, read = self.run_built_entrypoint(
            {**ENTRYPOINT_ENV, "XDG_RUNTIME_DIR": "/tmp/user/runtime"}
        )
        self.assertEqual(read("/tmp/editor-runtime-dir-mode"), "700\n")

    def test_entrypoint_reports_a_runtime_dir_that_cannot_be_created(self):
        result, read = self.run_built_entrypoint(
            {**ENTRYPOINT_ENV, "XDG_RUNTIME_DIR": "/proc/runtime"}
        )
        problem = "cannot create the directory /proc/runtime of XDG_RUNTIME_DIR"
        self.assertIn(problem, read("/tmp/normalbox/problems").splitlines())
        self.assertIn(f"normalbox: {problem}", result.stderr)

    def test_entrypoint_reports_a_list_that_cannot_be_read(self):
        _, read = self.run_built_entrypoint(
            {**ENTRYPOINT_ENV, "STUB_FAIL_LIST": "1"}, record="removed.extension\ngood.extension\n"
        )
        problems = read("/tmp/normalbox/problems").splitlines()
        self.assertIn(
            "cannot list the installed extensions, so no dropped extension was removed", problems
        )
        self.assertIn(
            "cannot list the installed extensions, so the record keeps every recorded extension",
            problems,
        )
        self.assertIn("--install-extension good.extension", read("/tmp/stub-calls").splitlines())
        self.assertEqual(
            read(RECORD_PATH),
            CONFIGURED_RECORD + "removed.extension\n",
        )

    def test_entrypoint_reports_an_extension_that_cannot_be_uninstalled(self):
        _, read = self.run_built_entrypoint(
            {**ENTRYPOINT_ENV, "STUB_FAIL_UNINSTALL": "1"}, record="removed.extension\n"
        )
        problems = read("/tmp/normalbox/problems").splitlines()
        self.assertIn("cannot uninstall normalbox.status", problems)
        self.assertIn("cannot uninstall removed.extension", problems)
        self.assertIn("--install-extension good.extension", read("/tmp/stub-calls").splitlines())
        self.assertEqual(read(RECORD_PATH), CONFIGURED_RECORD + "removed.extension\n")

    def test_entrypoint_reports_a_harness_that_cannot_be_installed(self):
        _, read = self.run_built_entrypoint({**ENTRYPOINT_ENV, "STUB_FAIL_HARNESS": "1"})
        self.assertEqual(
            read("/tmp/normalbox/problems").splitlines()[0],
            "cannot install the harness of normalbox",
        )

    def test_entrypoint_reports_a_server_that_is_not_downloaded(self):
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        run, read = self.run_entrypoint(
            ws, env={**ENTRYPOINT_ENV, "STUB_NO_SERVER": "1"}, server_download_timeout_in_sec=2
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            read("/tmp/normalbox/problems").splitlines(),
            [
                "the server of the editor was not downloaded, so no extension was installed",
                "/home/dev/ws/.normalbox/start.sh failed",
            ],
        )

    def test_entrypoint_exits_with_an_editor_that_exits(self):
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        for editor_status, expected_entrypoint_status in ((3, 3), (0, 1)):
            with self.subTest(editor_status=editor_status):
                env = {**ENTRYPOINT_ENV, "STUB_EDITOR_STATUS": str(editor_status)}
                run, _ = self.run_entrypoint(ws, env=env)
                self.assertEqual(run.returncode, expected_entrypoint_status)
                self.assertIn("the editor exited before its server was downloaded", run.stderr)


if __name__ == "__main__":
    unittest.main()
