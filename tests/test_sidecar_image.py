import unittest
from pathlib import Path
from unittest import mock

from normalbox import HOSTTOOLS_ROOT, sidecar_image
from tests.process_results import completed


class BuildTest(unittest.TestCase):
    def test_pulls_the_base_and_tags_the_shared_image(self):
        command = sidecar_image.build_command(image_id_file=Path("/t/id"), no_cache=False)
        self.assertEqual(command[:3], ["docker", "build", "--pull"])
        self.assertNotIn("--no-cache", command)
        self.assertEqual(command[command.index("--iidfile") + 1], "/t/id")
        self.assertEqual(command[command.index("-t") + 1], "normalbox-sidecar")
        self.assertEqual(Path(command[-1]), HOSTTOOLS_ROOT / "sidecar")

    def test_rebuild_does_not_use_the_cache(self):
        command = sidecar_image.build_command(image_id_file=Path("/t/id"), no_cache=True)
        self.assertIn("--no-cache", command)

    def test_returns_the_id_that_the_build_wrote(self):
        def run(command, **kwargs):
            Path(command[command.index("--iidfile") + 1]).write_text("sha256:" + "e" * 64)
            return completed()

        with mock.patch("subprocess.run", side_effect=run):
            self.assertEqual(sidecar_image.build(no_cache=False), "sha256:" + "e" * 64)


if __name__ == "__main__":
    unittest.main()
