import io
import unittest
import urllib.error
from unittest import mock

from normalbox import releases
from normalbox.errors import CommandError

COMMIT = "a" * 40
CLI_SHA256 = "b" * 64
DIGEST = "sha256:" + "1" * 64
LATEST_PATH = "/update/server-linux-x64-web/stable/latest"
CLI_PATH = f"/versions/commit:{COMMIT}/cli-alpine-x64/stable"


class EditorReleaseTest(unittest.TestCase):
    def select(self, answers):
        def fetch(url):
            return answers[url.removeprefix(releases.VSCODE_API)]

        with mock.patch("normalbox.releases._fetch_json", side_effect=fetch):
            return releases.select_editor_release()

    def answers(self):
        return {
            LATEST_PATH: {"version": COMMIT},
            CLI_PATH: {"version": COMMIT, "sha256hash": CLI_SHA256},
        }

    def test_selects_the_newest_commit_of_the_server_with_its_cli(self):
        self.assertEqual(
            self.select(self.answers()),
            releases.EditorRelease(commit=COMMIT, cli_sha256=CLI_SHA256),
        )

    def test_cli_url_names_the_commit_of_the_release(self):
        self.assertEqual(
            releases.EditorRelease(commit=COMMIT, cli_sha256=CLI_SHA256).cli_url,
            f"https://update.code.visualstudio.com/commit:{COMMIT}/cli-alpine-x64/stable",
        )

    def test_rejects_an_invalid_answer_for_the_newest_release(self):
        for label, answer in {
            "not a mapping": [COMMIT],
            "no commit": {},
            "invalid commit": {"version": "$(x)"},
        }.items():
            answers = self.answers()
            answers[LATEST_PATH] = answer
            with (
                self.subTest(label),
                self.assertRaisesRegex(CommandError, "no valid commit of the newest release"),
            ):
                self.select(answers)

    def test_rejects_an_invalid_answer_for_the_cli(self):
        cases = {
            "no answer": (None, "no CLI for commit"),
            "another commit": (
                {"version": "c" * 40, "sha256hash": CLI_SHA256},
                "no CLI for commit",
            ),
            "no hash": ({"version": COMMIT}, "no valid hash of the CLI"),
            "invalid hash": ({"version": COMMIT, "sha256hash": "$(x)"}, "no valid hash of the CLI"),
        }
        for label, (answer, message) in cases.items():
            answers = self.answers()
            answers[CLI_PATH] = answer
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                self.select(answers)


class NginxImageTest(unittest.TestCase):
    def select(self, tag):
        with mock.patch("normalbox.releases._fetch_json", return_value=tag) as fetch:
            image = releases.select_nginx_image()
        fetch.assert_called_once_with(releases.DOCKER_HUB_NGINX_TAG_URL)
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


class FetchJsonTest(unittest.TestCase):
    def test_reports_a_failed_request(self):
        for label, error in {
            "network": urllib.error.URLError("unreachable"),
            "timeout": TimeoutError("timed out"),
        }.items():
            with (
                self.subTest(label),
                mock.patch("normalbox.releases.urllib.request.urlopen", side_effect=error),
                self.assertRaisesRegex(CommandError, "cannot read https://example.com"),
            ):
                releases._fetch_json("https://example.com")

    def test_reports_an_answer_that_is_not_json(self):
        response = mock.MagicMock()
        response.__enter__.return_value = io.BytesIO(b"<html>")
        with (
            mock.patch("normalbox.releases.urllib.request.urlopen", return_value=response),
            self.assertRaisesRegex(CommandError, "cannot read https://example.com"),
        ):
            releases._fetch_json("https://example.com")


if __name__ == "__main__":
    unittest.main()
