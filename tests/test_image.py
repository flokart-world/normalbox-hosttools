import io
import os
import re
import subprocess
import tarfile
import tempfile
import unittest
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple
from unittest import mock

from normalbox import image
from normalbox.compose import RESERVED_ENV_NAMES
from normalbox.config import Config
from normalbox.releases import EditorRelease
from normalbox.trust import WorkspaceGrant
from normalbox.workspace import Workspace

RELEASE = EditorRelease(commit="a" * 40, cli_sha256="b" * 64)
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


def build_args(command):
    values = [command[index + 1] for index, item in enumerate(command) if item == "--build-arg"]
    return dict(value.split("=", 1) for value in values)


class LayerBuild(NamedTuple):
    ws: Workspace
    result: subprocess.CompletedProcess


class EntrypointRun(NamedTuple):
    result: subprocess.CompletedProcess
    # Reads a file of the stopped container.
    read: Callable[[str], str]


class BaseBuildCommandTest(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(WorkspaceGrant(name="ws", path=Path("/w/ws")))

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


class BuildLayerCommandTest(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(WorkspaceGrant(name="ws", path=Path("/w/ws")))

    def command(self, *, no_cache=False):
        return image.layer_build_command(self.ws, Config(user="dev"), RELEASE, no_cache=no_cache)

    def test_passes_the_directory_of_the_status_extension(self):
        with self.command() as command:
            name, directory = command[command.index("--build-context") + 1].split("=", 1)
            files = sorted(path.name for path in Path(directory).iterdir())
        self.assertEqual((name, files), ("status-extension", ["normalbox-status.vsix"]))
        self.assertIn("COPY --from=status-extension normalbox-status.vsix ", DOCKERFILE)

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


class DockerfileTest(unittest.TestCase):
    def test_declares_every_build_arg_of_the_command(self):
        # Docker ignores an undeclared build arg with only a warning.
        ws = Workspace(WorkspaceGrant(name="ws", path=Path("/w/ws")))
        declared = set(re.findall(r"^ARG (\w+)$", DOCKERFILE, re.MULTILINE))
        with image.layer_build_command(ws, Config(), RELEASE, no_cache=False) as command:
            self.assertEqual(declared, set(build_args(command)))

    def test_sets_the_commit_and_only_reserved_names(self):
        names = set(re.findall(r"^ENV (\w+)=", DOCKERFILE, re.MULTILINE))
        self.assertIn(image.COMMIT_VAR, names)
        self.assertLessEqual(names, RESERVED_ENV_NAMES)


# The stub editor waits at most this long for each of its 2 events.
STUB_WAIT_IN_SEC = 60
# The time for the start of the container and for the steps of the
# entrypoint, which take a few seconds.
STARTUP_MARGIN_IN_SEC = 30
ENTRYPOINT_RUN_TIMEOUT_IN_SEC = 2 * STUB_WAIT_IN_SEC + STARTUP_MARGIN_IN_SEC
# Replaces `code serve-web`. The stub has the following modes:
# - It records NORMALBOX_STATUS_DIR of its environment.
# - By default, it makes a server CLI after the first request, and runs until
#   the start script has run. The CLI records its arguments, and fails for
#   bad.extension.
# - STUB_FAIL_STATUS_EXTENSION makes the CLI fail for the status extension.
# - STUB_NO_SERVER makes no CLI.
# - STUB_EDITOR_STATUS makes the stub exit at once with that status.
STUB_EDITOR = """\
#!/bin/sh
echo "${NORMALBOX_STATUS_DIR:-}" >/tmp/editor-status-dir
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
case "$2" in
    bad.extension) exit 1 ;;
    *.vsix) [ -z "${STUB_FAIL_STATUS_EXTENSION:-}" ] ;;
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
    ".claude": "755",
    ".claude/projects": "755",
    ".vscode": "755",
    ".vscode/cli": "755",
    ".vscode-server": "755",
    ".ssh": "700",
}
ENTRYPOINT_ENV = {
    "NORMALBOX_WORKSPACE": "/home/dev/ws",
    "NORMALBOX_EDITOR_PORT": "8000",
    "NORMALBOX_EXTENSIONS": "bad.extension good.extension",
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
    def build(self, *, base_uid=None, user="dev", release=REAL_RELEASE):
        """Builds the layer on a base image whose user dev has `base_uid`.

        Returns the workspace and the result of the build of the layer.
        """
        ws = Workspace(WorkspaceGrant(name=f"test-{uuid.uuid4().hex[:12]}", path=Path("/w")))
        for name in (image.image_name(ws), image.base_image_name(ws)):
            self.addCleanup(subprocess.run, ["docker", "rmi", "-f", name], capture_output=True)
        subprocess.run(
            ["docker", "build", "-q", "-t", image.base_image_name(ws)]
            + ["--build-arg", f"BASE_UID={base_uid or os.getuid()}", "-"],
            input=BASE_DOCKERFILE,
            text=True,
            capture_output=True,
            check=True,
        )
        with image.layer_build_command(ws, Config(user=user), release, no_cache=False) as command:
            result = subprocess.run(command, text=True, capture_output=True)
        return LayerBuild(ws, result)

    def run_entrypoint(self, ws, *, env, server_download_timeout_in_sec=None):
        """Runs the entrypoint of the image of `ws` with the stub editor.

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

    def test_gives_the_user_the_mount_points_of_the_volumes(self):
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        script = 'cd "$HOME" && stat -c "%U %a %n" ' + " ".join(VOLUME_DIRS)
        output = subprocess.run(
            ["docker", "run", "--rm", "--entrypoint", "sh", image.image_name(ws), "-c", script],
            text=True,
            capture_output=True,
            check=True,
        ).stdout.splitlines()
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

    def run_built_entrypoint(self, env=ENTRYPOINT_ENV):
        ws, result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        run = self.run_entrypoint(ws, env=env)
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

    def test_entrypoint_installs_the_status_extension_first(self):
        _, read = self.run_built_entrypoint()
        self.assertEqual(
            read("/tmp/stub-calls").splitlines(),
            [
                "--install-extension /usr/local/lib/normalbox/normalbox-status.vsix",
                "--install-extension bad.extension",
                "--install-extension good.extension",
            ],
        )

    def test_entrypoint_gives_the_token_to_curl_only_through_stdin(self):
        _, read = self.run_built_entrypoint()
        self.assertNotIn("token", read("/tmp/curl-argv"))
        self.assertIn('url = "http://127.0.0.1:8000/?tkn=token"', read("/tmp/curl-config"))

    def test_entrypoint_gives_the_editor_the_status_dir(self):
        _, read = self.run_built_entrypoint()
        self.assertEqual(read("/tmp/editor-status-dir"), "/tmp/normalbox\n")

    def test_entrypoint_reports_a_status_extension_that_cannot_be_installed(self):
        _, read = self.run_built_entrypoint({**ENTRYPOINT_ENV, "STUB_FAIL_STATUS_EXTENSION": "1"})
        self.assertEqual(
            read("/tmp/normalbox/problems").splitlines()[0],
            "cannot install the status extension of normalbox",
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
