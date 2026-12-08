import unittest
from unittest import mock

from normalbox.errors import CommandError
from normalbox.features.vscode import release

COMMIT = "a" * 40
CLI_SHA256 = "b" * 64
LATEST_PATH = "/update/server-linux-x64-web/stable/latest"
CLI_PATH = f"/versions/commit:{COMMIT}/cli-alpine-x64/stable"


class VscodeReleaseTest(unittest.TestCase):
    def answers(self):
        return {
            LATEST_PATH: {"version": COMMIT},
            CLI_PATH: {"version": COMMIT, "sha256hash": CLI_SHA256},
        }

    def select(self, answers):
        def fetch(url):
            return answers[url.removeprefix(release.VSCODE_API)]

        with mock.patch("normalbox.features.vscode.release.fetch_json", side_effect=fetch):
            return release.select_vscode_release()

    def test_selects_the_newest_commit_of_the_server_with_its_cli(self):
        self.assertEqual(
            self.select(self.answers()),
            release.VscodeRelease(commit=COMMIT, cli_sha256=CLI_SHA256),
        )

    def test_cli_url_names_the_commit_of_the_release(self):
        self.assertEqual(
            release.VscodeRelease(commit=COMMIT, cli_sha256=CLI_SHA256).cli_url,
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


if __name__ == "__main__":
    unittest.main()
