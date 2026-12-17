import unittest
from unittest import mock

from normalbox import HOSTTOOLS_ROOT, egress_image
from tests.docker_client_fixtures import TEST_DOCKER_CLIENT


class BuildTest(unittest.TestCase):
    def test_builds_the_image_of_the_egress_limits(self):
        with mock.patch.object(egress_image.shared_images, "build") as build:
            image_id = egress_image.build(no_cache=True, docker_client=TEST_DOCKER_CLIENT)
        self.assertIs(image_id, build.return_value)
        build.assert_called_once_with(
            context=HOSTTOOLS_ROOT / "normalbox" / "egress_image" / "image",
            tag="normalbox-egress",
            no_cache=True,
            docker_client=TEST_DOCKER_CLIENT,
        )


if __name__ == "__main__":
    unittest.main()
