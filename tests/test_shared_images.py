import unittest
from pathlib import Path
from unittest import mock

from normalbox import shared_images
from normalbox.docker_client import DockerClient

_CONTEXT = Path("/hosttools/image")
_TAG = "normalbox-test"


class BuildTest(unittest.TestCase):
    def build_arguments(self, *, no_cache):
        return shared_images.build_arguments(
            context=_CONTEXT, tag=_TAG, image_id_file=Path("/t/id"), no_cache=no_cache
        )

    def test_pulls_the_base_and_tags_the_image(self):
        self.assertEqual(
            self.build_arguments(no_cache=False),
            ["build", "--pull", "--iidfile", "/t/id", "-t", _TAG, str(_CONTEXT)],
        )

    def test_a_build_without_the_cache_does_not_use_the_cache(self):
        self.assertIn("--no-cache", self.build_arguments(no_cache=True))

    def test_returns_the_id_that_the_build_wrote(self):
        def run(arguments):
            Path(arguments[arguments.index("--iidfile") + 1]).write_text("sha256:" + "e" * 64)

        docker_client = mock.Mock(spec=DockerClient)
        docker_client.run.side_effect = run
        self.assertEqual(
            shared_images.build(
                context=_CONTEXT, tag=_TAG, no_cache=False, docker_client=docker_client
            ),
            "sha256:" + "e" * 64,
        )


if __name__ == "__main__":
    unittest.main()
