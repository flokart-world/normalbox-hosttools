import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox import docker_client
from normalbox.docker_client import DockerClient
from normalbox.errors import CommandError
from tests.docker_fixtures import run_docker
from tests.fake_docker import RUN_ARGUMENTS_SCRIPT, create_fake_docker_client
from tests.process_results import completed

_ENVIRONMENT = {"DOCKER_CONFIG": "/config"}
_HOST = "unix:///run/user/1000/docker.sock"
_INSPECT = ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
_PROXY_URL = "http://user:password@proxy.invalid:3128"


class DockerClientTest(unittest.TestCase):
    def test_runs_docker_with_the_arguments_and_the_environment(self):
        client = DockerClient(environment=_ENVIRONMENT)
        with mock.patch("subprocess.run", return_value=completed()) as run:
            client.run(["pull", "image"], cwd="/", timeout_in_seconds=5)
        self.assertEqual(run.call_args.args[0], ["docker", "pull", "image"])
        self.assertEqual(run.call_args.kwargs["env"], _ENVIRONMENT)
        self.assertEqual(run.call_args.kwargs["cwd"], "/")
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_captures_the_output_of_docker(self):
        client = DockerClient(environment=_ENVIRONMENT)
        with mock.patch("subprocess.run", return_value=completed(stdout="id\n")) as run:
            output = client.capture(["ps", "-q"], cwd="/", timeout_in_seconds=5, input_text="input")
        self.assertEqual(output, "id\n")
        self.assertEqual(run.call_args.kwargs["input"], "input")
        self.assertEqual(run.call_args.args[0], ["docker", "ps", "-q"])
        self.assertEqual(run.call_args.kwargs["env"], _ENVIRONMENT)
        self.assertEqual(run.call_args.kwargs["cwd"], "/")
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_feeds_docker_the_given_file(self):
        client = DockerClient(environment=_ENVIRONMENT)
        with (
            tempfile.TemporaryFile() as input_file,
            mock.patch("subprocess.run", return_value=completed()) as run,
        ):
            client.feed(["cp", "-", "container:/"], input_file=input_file)
            self.assertIs(run.call_args.kwargs["stdin"], input_file)
        self.assertEqual(run.call_args.args[0], ["docker", "cp", "-", "container:/"])
        self.assertEqual(run.call_args.kwargs["env"], _ENVIRONMENT)

    def test_pipes_the_output_of_docker_to_docker(self):
        client = DockerClient(environment=_ENVIRONMENT)
        with mock.patch.object(docker_client, "pipe_checked") as pipe_checked:
            client.pipe(source=["save", "image"], sink=["load"], cwd="/")
        pipe_checked.assert_called_once_with(
            source=["docker", "save", "image"], sink=["docker", "load"], cwd="/", env=_ENVIRONMENT
        )

    def start_with_pipes(self, arguments):
        client = create_fake_docker_client(self, script=RUN_ARGUMENTS_SCRIPT)
        process = client.start_with_pipes(arguments)
        self.enterContext(process)
        self.addCleanup(process.kill)
        return process

    def test_a_started_docker_has_a_pipe_at_each_standard_stream(self):
        process = self.start_with_pipes(["sh", "-c", "cat; echo error >&2"])
        process.stdin.write(b"input")
        process.stdin.close()
        self.assertEqual(process.stdout.read(), b"input")
        self.assertEqual(process.stderr.read(), b"error\n")
        self.assertEqual(process.wait(), 0)

    def test_the_pipes_of_a_started_docker_have_no_buffer(self):
        process = self.start_with_pipes(["cat"])
        for pipe in (process.stdin, process.stdout, process.stderr):
            self.assertIsInstance(pipe, io.FileIO)

    def test_a_started_docker_runs_in_a_session_of_its_own(self):
        process = self.start_with_pipes(["cat"])
        self.assertEqual(os.getsid(process.pid), process.pid)

    def test_a_start_reports_a_docker_that_cannot_start(self):
        empty_dir = self.enterContext(tempfile.TemporaryDirectory())
        client = DockerClient(environment={"PATH": empty_dir})
        with self.assertRaisesRegex(CommandError, "^cannot run 'docker': "):
            client.start_with_pipes(["ps"])


class PrepareDockerClientTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config_dir = self.base / "normalbox" / ".docker"
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {
                    "XDG_RUNTIME_DIR": str(self.base),
                    "DOCKER_CONFIG": "/config-of-the-user",
                    "DOCKER_CONTEXT": "rootless",
                },
            )
        )

    def prepare(self, inspection):
        """Prepares a client with `inspection` as the result of the inspection of the context."""
        with mock.patch("subprocess.run", return_value=inspection) as run:
            client = docker_client.prepare_docker_client()
        return client, run

    def test_the_daemon_of_the_current_context_is_read_with_the_configuration_of_the_user(self):
        _, run = self.prepare(completed(stdout=f"{_HOST}\n"))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], _INSPECT)
        # Without a given environment, a command gets the environment of
        # the process, which has the variables of the user.
        self.assertIsNone(run.call_args.kwargs["env"])
        self.assertEqual(os.environ["DOCKER_CONFIG"], "/config-of-the-user")
        self.assertEqual(os.environ["DOCKER_CONTEXT"], "rootless")

    def test_the_client_uses_the_configuration_of_normalbox_on_the_daemon_of_the_context(self):
        client, _ = self.prepare(completed(stdout=f"{_HOST}\n"))
        expected = {**os.environ, "DOCKER_CONFIG": str(self.config_dir), "DOCKER_HOST": _HOST}
        del expected["DOCKER_CONTEXT"]
        self.assertEqual(client.environment, expected)

    def test_the_configuration_holds_no_setting_of_the_user(self):
        self.prepare(completed(stdout=f"{_HOST}\n"))
        self.assertEqual(os.listdir(self.config_dir), ["config.json"])
        config = json.loads((self.config_dir / "config.json").read_text())
        self.assertEqual(config, {"auths": {"normalbox.invalid": {}}})
        self.assertEqual(stat.S_IMODE(self.config_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.config_dir / "config.json").stat().st_mode), 0o600)

    def test_a_client_can_be_prepared_when_the_configuration_exists(self):
        self.prepare(completed(stdout=f"{_HOST}\n"))
        client, _ = self.prepare(completed(stdout=f"{_HOST}\n"))
        self.assertEqual(client.environment["DOCKER_CONFIG"], str(self.config_dir))

    def test_no_client_is_prepared_when_the_context_cannot_be_read(self):
        cases = {
            "no endpoint": (completed(stdout="\n"), "the current context of Docker names no"),
            "failed command": (completed(returncode=1, stderr="context not found"), "not found"),
        }
        for label, (inspection, error_pattern) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, error_pattern):
                self.prepare(inspection)
            self.assertFalse(self.config_dir.exists())

    def test_no_client_is_prepared_without_a_runtime_directory(self):
        del os.environ["XDG_RUNTIME_DIR"]
        with self.assertRaisesRegex(CommandError, "^XDG_RUNTIME_DIR must hold an absolute path"):
            self.prepare(completed(stdout=f"{_HOST}\n"))

    def test_no_client_is_prepared_when_the_configuration_cannot_be_written(self):
        self.config_dir.parent.mkdir()
        self.config_dir.write_text("not a directory")
        with self.assertRaisesRegex(
            CommandError, "^cannot write the configuration of the Docker client in "
        ):
            self.prepare(completed(stdout=f"{_HOST}\n"))


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to create containers with Docker",
)
class ContainerTest(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        user_config_dir = base / "config-of-the-user"
        user_config_dir.mkdir()
        user_config = {"proxies": {"default": {"httpProxy": _PROXY_URL}}}
        (user_config_dir / "config.json").write_text(json.dumps(user_config))
        # The configuration of the test names no context, so the daemon of
        # the tests is given as the host.
        host = run_docker(*_INSPECT[1:]).stdout.strip()
        environment = {
            "XDG_RUNTIME_DIR": str(base),
            "DOCKER_CONFIG": str(user_config_dir),
            "DOCKER_HOST": host,
        }
        self.enterContext(mock.patch.dict(os.environ, environment))
        os.environ.pop("DOCKER_CONTEXT", None)

    def read_environment(self, container_id):
        self.addCleanup(run_docker, "rm", "-f", container_id, check=False)
        inspection = run_docker("inspect", "--format", "{{json .Config.Env}}", container_id)
        return json.loads(inspection.stdout)

    def test_a_container_does_not_get_the_proxy_settings_of_the_user(self):
        # Without this check, the test would also pass with a `docker` that
        # gives the setting of no configuration to a container.
        with_user_configuration = run_docker("create", "busybox").stdout.strip()
        self.assertIn(f"HTTP_PROXY={_PROXY_URL}", self.read_environment(with_user_configuration))
        client = docker_client.prepare_docker_client()
        with_own_configuration = client.capture(["create", "busybox"]).strip()
        for variable in self.read_environment(with_own_configuration):
            self.assertNotIn(_PROXY_URL, variable)


if __name__ == "__main__":
    unittest.main()
