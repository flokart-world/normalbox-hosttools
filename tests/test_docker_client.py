import tempfile
import unittest
from unittest import mock

from normalbox import docker_client
from normalbox.docker_client import DockerClient
from tests.process_results import completed

_ENVIRONMENT = {"DOCKER_CONFIG": "/config"}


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
            output = client.capture(["ps", "-q"], cwd="/", timeout_in_seconds=5)
        self.assertEqual(output, "id\n")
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

    def test_without_an_environment_docker_gets_the_environment_of_the_process(self):
        client = DockerClient(environment=None)
        with mock.patch("subprocess.run", return_value=completed()) as run:
            client.run(["pull", "image"])
        self.assertIsNone(run.call_args.kwargs["env"])


if __name__ == "__main__":
    unittest.main()
