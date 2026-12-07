import unittest
from unittest import mock

from normalbox import nginx_release
from normalbox.errors import CommandError

DIGEST = "sha256:" + "1" * 64


class NginxImageTest(unittest.TestCase):
    def select(self, tag):
        with mock.patch("normalbox.nginx_release.fetch_json", return_value=tag) as fetch:
            image = nginx_release.select_nginx_image()
        fetch.assert_called_once_with(nginx_release.DOCKER_HUB_NGINX_TAG_URL)
        return image

    def test_selects_the_current_image_of_the_tag_by_its_digest(self):
        self.assertEqual(self.select({"digest": DIGEST}), f"nginx:alpine@{DIGEST}")

    def test_rejects_an_invalid_answer(self):
        for label, tag in {
            "not a mapping": [DIGEST],
            "no digest": {},
            "invalid digest": {"digest": "latest"},
        }.items():
            with (
                self.subTest(label),
                self.assertRaisesRegex(CommandError, "no valid digest"),
            ):
                self.select(tag)


if __name__ == "__main__":
    unittest.main()
