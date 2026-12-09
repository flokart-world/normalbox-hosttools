import unittest
from pathlib import Path
from unittest import mock

from normalbox import shared_images
from tests.process_results import completed

_CONTEXT = Path("/hosttools/image")
_TAG = "normalbox-test"


class BuildTest(unittest.TestCase):
    def build_command(self, *, no_cache):
        return shared_images.build_command(
            context=_CONTEXT, tag=_TAG, image_id_file=Path("/t/id"), no_cache=no_cache
        )

    def test_pulls_the_base_and_tags_the_image(self):
        self.assertEqual(
            self.build_command(no_cache=False),
            ["docker", "build", "--pull", "--iidfile", "/t/id", "-t", _TAG, str(_CONTEXT)],
        )

    def test_a_build_without_the_cache_does_not_use_the_cache(self):
        self.assertIn("--no-cache", self.build_command(no_cache=True))

    def test_returns_the_id_that_the_build_wrote(self):
        def run(command, **kwargs):
            Path(command[command.index("--iidfile") + 1]).write_text("sha256:" + "e" * 64)
            return completed()

        with mock.patch("subprocess.run", side_effect=run):
            self.assertEqual(
                shared_images.build(context=_CONTEXT, tag=_TAG, no_cache=False),
                "sha256:" + "e" * 64,
            )


if __name__ == "__main__":
    unittest.main()
