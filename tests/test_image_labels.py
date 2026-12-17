import json
import unittest
from unittest import mock

from normalbox import image_labels
from normalbox.docker_client import DockerClient
from normalbox.errors import CommandError
from tests.workspace_case import WorkspaceTestCase

_TIMEOUT_IN_SECONDS = 30
_OCI_LABELS = {
    "org.opencontainers.image.created": "2026-01-01T00:00:00Z",
    "org.opencontainers.image.authors": "a",
    "org.opencontainers.image.url": "u",
    "org.opencontainers.image.documentation": "d",
    "org.opencontainers.image.source": "s",
    "org.opencontainers.image.version": "24.04",
    "org.opencontainers.image.revision": "r",
    "org.opencontainers.image.vendor": "v",
    "org.opencontainers.image.licenses": "MIT",
    "org.opencontainers.image.ref.name": "ubuntu",
    "org.opencontainers.image.title": "t",
    "org.opencontainers.image.description": "d",
    "org.opencontainers.image.base.digest": "sha256:0",
    "org.opencontainers.image.base.name": "b",
}


class PermitOnlyOciLabelsTest(WorkspaceTestCase):
    def check_output(self, output):
        self.docker_client = mock.Mock(spec=DockerClient)
        self.docker_client.capture.return_value = output
        image_labels.permit_only_oci_labels(
            self.ws, docker_client=self.docker_client, timeout_in_seconds=_TIMEOUT_IN_SECONDS
        )

    def check_labels(self, labels):
        self.check_output(json.dumps(labels) + "\n")

    def test_reads_the_labels_of_the_image_that_the_build_names(self):
        self.check_output("null\n")
        self.docker_client.capture.assert_called_once_with(
            [
                "image",
                "inspect",
                "--format",
                "{{json .Config.Labels}}",
                "normalbox-workspace-my-ws:latest",
            ],
            timeout_in_seconds=_TIMEOUT_IN_SECONDS,
        )

    def test_permits_an_image_without_a_label(self):
        self.check_output("null\n")
        self.check_labels({})

    def test_permits_each_label_that_the_oci_image_specification_defines(self):
        self.check_labels(_OCI_LABELS)

    def test_refuses_a_label_of_a_program_of_the_host(self):
        with self.assertRaisesRegex(CommandError, r"does not permit: 'traefik\.enable'\."):
            self.check_labels({**_OCI_LABELS, "traefik.enable": "true"})

    def test_refuses_a_label_with_an_empty_value(self):
        with self.assertRaisesRegex(CommandError, "'maintainer'"):
            self.check_labels({"maintainer": ""})

    def test_refuses_a_label_that_only_starts_with_the_prefix_of_the_specification(self):
        with self.assertRaisesRegex(CommandError, r"'org\.opencontainers\.image\.other'"):
            self.check_labels({"org.opencontainers.image.other": "x"})

    def test_quotes_the_name_of_a_refused_label(self):
        with self.assertRaises(CommandError) as raised:
            self.check_labels({"a\x1b[2J": "x"})
        self.assertIn(r"'a\x1b[2J'", str(raised.exception))

    def test_names_each_refused_label_in_order(self):
        with self.assertRaisesRegex(CommandError, r"does not permit: 'a\.x', 'b\.y'\."):
            self.check_labels({"b.y": "", **_OCI_LABELS, "a.x": ""})


if __name__ == "__main__":
    unittest.main()
