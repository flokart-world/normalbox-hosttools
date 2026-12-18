import json
import os
import unittest
import uuid
from unittest import mock

from normalbox import sidecar_containers
from normalbox.docker_client import DockerClient, prepare_docker_client
from tests.docker_fixtures import DOCKER_TIMEOUT_IN_SECONDS, run_docker


class BuildSidecarOptionsTest(unittest.TestCase):
    def test_runs_in_the_network_of_the_box_without_privileges(self):
        options = sidecar_containers.build_sidecar_options(box_id="c0ffee", project="normalbox-ws")
        for option in (
            ["--label", "world.flokart.normalbox.project=normalbox-ws"],
            ["--network", "container:c0ffee"],
            ["--runtime", "runc"],
            ["--cap-drop", "ALL"],
            ["--security-opt", "no-new-privileges"],
            ["--read-only"],
            ["--user", "65534:65534"],
            ["--log-driver", "none"],
            ["--init"],
        ):
            with self.subTest(option=option):
                start = options.index(option[0])
                self.assertEqual(options[start : start + len(option)], option)


class SidecarsTest(unittest.TestCase):
    def test_finds_the_sidecars_by_the_label_of_the_project(self):
        docker_client = mock.Mock(spec=DockerClient)
        docker_client.capture.return_value = "aaa\nbbb\n"
        ids = sidecar_containers.find_sidecars(
            project="normalbox-ws", docker_client=docker_client, timeout_in_seconds=5
        )
        self.assertEqual(ids, ["aaa", "bbb"])
        docker_client.capture.assert_called_once_with(
            [
                "ps",
                "-a",
                "-q",
                "--filter",
                "label=world.flokart.normalbox.project=normalbox-ws",
            ],
            timeout_in_seconds=5,
        )

    def test_removes_the_sidecars_by_force(self):
        docker_client = mock.Mock(spec=DockerClient)
        sidecar_containers.remove_sidecars(
            ["aaa", "bbb"], docker_client=docker_client, timeout_in_seconds=5
        )
        docker_client.run.assert_called_once_with(
            ["rm", "-f", "--", "aaa", "bbb"], timeout_in_seconds=5
        )

    def test_runs_no_command_without_a_sidecar(self):
        docker_client = mock.Mock(spec=DockerClient)
        sidecar_containers.remove_sidecars([], docker_client=docker_client, timeout_in_seconds=5)
        docker_client.run.assert_not_called()


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to build an image and create containers with Docker",
)
class ImageLabelTest(unittest.TestCase):
    """Creates containers of an image that has the label of a sidecar of a project."""

    def setUp(self):
        suffix = uuid.uuid4().hex
        self.project = f"normalbox-test-{suffix}"
        self.image = f"normalbox-test-labeled-{suffix}"
        dockerfile = (
            f'FROM scratch\nLABEL world.flokart.normalbox.project={self.project}\nCMD ["/none"]\n'
        )
        run_docker("build", "-q", "-t", self.image, "-", input_text=dockerfile)
        self.addCleanup(run_docker, "rmi", "-f", self.image, check=False)

    def find_sidecars(self):
        return sidecar_containers.find_sidecars(
            project=self.project,
            docker_client=prepare_docker_client(),
            timeout_in_seconds=DOCKER_TIMEOUT_IN_SECONDS,
        )

    def test_a_container_without_the_labels_is_listed_as_a_sidecar(self):
        container_id = run_docker("create", self.image).stdout.strip()
        self.addCleanup(run_docker, "rm", "-f", container_id, check=False)
        sidecar_ids = self.find_sidecars()
        self.assertEqual(len(sidecar_ids), 1)
        # `docker ps -q` prints the start of the ID of each container.
        self.assertTrue(container_id.startswith(sidecar_ids[0]))

    def test_a_service_of_compose_with_the_labels_is_not_listed(self):
        compose_project = f"{self.project}-other"
        document = {
            "name": compose_project,
            "services": {
                "box": {
                    "image": self.image,
                    "labels": sidecar_containers.build_non_sidecar_labels(),
                }
            },
        }
        compose = ("compose", "-p", compose_project, "-f", "-")
        self.addCleanup(run_docker, *compose, "down", input_text=json.dumps(document), check=False)
        run_docker(*compose, "create", input_text=json.dumps(document))
        created = run_docker("ps", "-a", "-q", "--filter", f"ancestor={self.image}").stdout.split()
        self.assertEqual(len(created), 1)
        self.assertEqual(self.find_sidecars(), [])


if __name__ == "__main__":
    unittest.main()
