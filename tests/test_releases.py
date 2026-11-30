import io
import json
import tempfile
import unittest
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from normalbox import releases
from normalbox.errors import CommandError

NOW = datetime(2026, 11, 29, tzinfo=UTC)
COMMITS = ["a" * 40, "b" * 40, "c" * 40]
DIGEST_OLD = "sha256:" + "1" * 64
DIGEST_NEW = "sha256:" + "2" * 64
DIGEST_MID = "sha256:" + "3" * 64


def epoch_ms_days_before_now(days_ago):
    return int((NOW - timedelta(days=days_ago)).timestamp() * 1000)


def cli_sha256(commit):
    return commit[0] * 64


class EditorReleaseTest(unittest.TestCase):
    def select(self, cooldown, answers):
        def fetch(url):
            return answers[url.removeprefix(releases.VSCODE_API)]

        source = releases.EditorReleaseSource(cooldown=cooldown, now=NOW)
        with mock.patch("normalbox.releases._fetch_json", side_effect=fetch):
            return source.select()

    def answers(self, *days_ago):
        answers = {"/commits/stable/server-linux-x64-web": COMMITS}
        for commit, days in zip(COMMITS, days_ago, strict=True):
            answers[f"/versions/commit:{commit}/server-linux-x64-web/stable"] = {
                "timestamp": epoch_ms_days_before_now(days)
            }
            answers[f"/versions/commit:{commit}/cli-alpine-x64/stable"] = {
                "version": commit,
                "sha256hash": cli_sha256(commit),
            }
        return answers

    def release(self, commit):
        return releases.EditorRelease(commit=commit, cli_sha256=cli_sha256(commit))

    def test_selects_the_newest_commit_older_than_the_cooldown(self):
        self.assertEqual(
            self.select(timedelta(days=3), self.answers(1, 3, 10)), self.release("b" * 40)
        )

    def test_cooldown_of_0_selects_the_newest_commit(self):
        self.assertEqual(self.select(timedelta(), self.answers(0, 3, 10)), self.release("a" * 40))

    def test_cli_url_names_the_commit_of_the_release(self):
        self.assertEqual(
            self.release("b" * 40).cli_url,
            f"https://update.code.visualstudio.com/commit:{'b' * 40}/cli-alpine-x64/stable",
        )

    def test_rejects_when_no_commit_is_old_enough(self):
        with self.assertRaisesRegex(CommandError, "Set cooldown.vscode in trust.yaml to 0"):
            self.select(timedelta(days=30), self.answers(1, 3, 10))

    def test_rejects_commits_out_of_order(self):
        # The second commit is newer than the first, which is too new.
        answers = self.answers(5, 1, 10)
        with self.assertRaisesRegex(CommandError, "out of order"):
            self.select(timedelta(days=7), answers)

    def test_reads_at_most_10_commits(self):
        commits = [f"{index:040x}" for index in range(12)]
        requested = []

        def fetch(url):
            requested.append(url)
            if url.endswith("/commits/stable/server-linux-x64-web"):
                return commits
            return {"timestamp": epoch_ms_days_before_now(0)}

        source = releases.EditorReleaseSource(cooldown=timedelta(days=3), now=NOW)
        with (
            mock.patch("normalbox.releases._fetch_json", side_effect=fetch),
            self.assertRaisesRegex(CommandError, "none of the 10 newest releases"),
        ):
            source.select()
        self.assertEqual(len(requested), 1 + 10)

    def test_rejects_an_invalid_answer(self):
        cases = {
            "not a list": ({"/commits/stable/server-linux-x64-web": {"a": 1}}, "no list"),
            "invalid commit": (
                {"/commits/stable/server-linux-x64-web": ["$(x)"]},
                "an invalid commit",
            ),
            "no time": (
                {
                    "/commits/stable/server-linux-x64-web": COMMITS[:1],
                    f"/versions/commit:{COMMITS[0]}/server-linux-x64-web/stable": {},
                },
                "no time for commit",
            ),
        }
        for label, (answers, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                self.select(timedelta(days=3), answers)

    def test_rejects_an_invalid_answer_for_the_cli(self):
        cli_path = f"/versions/commit:{COMMITS[0]}/cli-alpine-x64/stable"
        cases = {
            "no answer": (None, "no CLI for commit"),
            "another commit": (
                {"version": COMMITS[1], "sha256hash": cli_sha256(COMMITS[0])},
                "no CLI for commit",
            ),
            "no hash": ({"version": COMMITS[0]}, "no valid hash of the CLI"),
            "invalid hash": (
                {"version": COMMITS[0], "sha256hash": "$(x)"},
                "no valid hash of the CLI",
            ),
        }
        for label, (answer, message) in cases.items():
            answers = self.answers(0, 3, 10)
            answers[cli_path] = answer
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                self.select(timedelta(), answers)


class NginxImageSourceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app_state_home = Path(self.tmp.name) / "state"
        self.app_state_home.mkdir()
        self.history_path = self.app_state_home / "nginx-images.json"

    def select(self, cooldown, digest, pushed_days_ago):
        """Selects with a current image of `digest` that was pushed `pushed_days_ago`."""
        tag = {
            "digest": digest,
            "tag_last_pushed": (NOW - timedelta(days=pushed_days_ago)).isoformat(),
        }
        with mock.patch("normalbox.releases._fetch_json", return_value=tag):
            return self.source(cooldown).record_and_select()

    def source(self, cooldown):
        return releases.NginxImageSource(
            cooldown=cooldown,
            history=releases.ImageHistory(self.history_path),
            now=NOW,
        )

    def seen(self, digest, pushed_days_ago):
        return releases.SeenImage(digest=digest, pushed_at=NOW - timedelta(days=pushed_days_ago))

    def stored(self):
        return [
            (item["digest"], datetime.fromisoformat(item["pushed_at"]))
            for item in json.loads(self.history_path.read_text())
        ]

    def test_uses_the_current_image_older_than_the_cooldown_and_records_it(self):
        self.assertEqual(
            self.select(timedelta(days=7), DIGEST_OLD, 7), f"nginx:alpine@{DIGEST_OLD}"
        )
        self.assertEqual(self.stored(), [(DIGEST_OLD, NOW - timedelta(days=7))])

    def test_uses_a_seen_image_while_the_current_one_is_too_new(self):
        self.select(timedelta(days=7), DIGEST_OLD, 8)
        self.assertEqual(
            self.select(timedelta(days=7), DIGEST_NEW, 1), f"nginx:alpine@{DIGEST_OLD}"
        )
        self.assertEqual([digest for digest, _ in self.stored()], [DIGEST_NEW, DIGEST_OLD])

    def test_a_run_that_stops_still_records_the_image_it_saw(self):
        with self.assertRaisesRegex(CommandError, "Set cooldown.nginx in trust.yaml to 0"):
            self.select(timedelta(days=7), DIGEST_NEW, 1)
        self.assertEqual([digest for digest, _ in self.stored()], [DIGEST_NEW])

    def test_a_run_with_a_cooldown_of_0_keeps_the_images_for_a_longer_cooldown(self):
        self.select(timedelta(days=7), DIGEST_OLD, 10)
        self.assertEqual(self.select(timedelta(), DIGEST_NEW, 0), f"nginx:alpine@{DIGEST_NEW}")
        self.assertEqual(
            self.select(timedelta(days=7), DIGEST_NEW, 0), f"nginx:alpine@{DIGEST_OLD}"
        )

    def test_keeps_1_entry_for_an_image_that_runs_see_again(self):
        self.select(timedelta(), DIGEST_OLD, 3)
        self.select(timedelta(), DIGEST_OLD, 3)
        self.assertEqual(self.stored(), [(DIGEST_OLD, NOW - timedelta(days=3))])

    def test_keeps_the_newest_10_images(self):
        for days_ago in range(12, 0, -1):
            self.select(timedelta(), f"sha256:{days_ago:064x}", days_ago)
        self.assertEqual(
            [digest for digest, _ in self.stored()],
            [f"sha256:{days_ago:064x}" for days_ago in range(1, 11)],
        )

    def test_chooses_the_newest_image_old_enough_in_any_order(self):
        images = (
            self.seen(DIGEST_OLD, 9),
            self.seen(DIGEST_NEW, 1),
            self.seen(DIGEST_MID, 8),
        )
        self.assertEqual(
            releases._newest_old_enough(images, timedelta(days=7), NOW), self.seen(DIGEST_MID, 8)
        )
        self.assertIsNone(releases._newest_old_enough(images, timedelta(days=30), NOW))

    def test_reports_a_history_that_cannot_be_written(self):
        self.app_state_home.rmdir()
        with self.assertRaisesRegex(CommandError, "cannot write"):
            self.select(timedelta(), DIGEST_OLD, 8)

    def test_rejects_an_invalid_history(self):
        for label, (content, message) in {
            "invalid digest": (
                '[{"digest": "latest", "pushed_at": "2026-11-01T00:00:00+00:00"}]',
                "holds no valid history",
            ),
            "no push time": (json.dumps([{"digest": DIGEST_OLD}]), "holds no valid history"),
            "not a list": (json.dumps({"digest": DIGEST_OLD}), "holds no valid history"),
            "not JSON": ("[", "cannot read"),
        }.items():
            with self.subTest(label):
                self.history_path.write_text(content)
                with self.assertRaisesRegex(CommandError, message):
                    self.select(timedelta(days=7), DIGEST_NEW, 1)

    def test_rejects_an_invalid_answer(self):
        for label, (tag, message) in {
            "invalid digest": (
                {"digest": "latest", "tag_last_pushed": "2026-11-01T00:00:00+00:00"},
                "no valid digest",
            ),
            "no push time": ({"digest": DIGEST_NEW}, "no valid push time"),
            "push time without zone": (
                {"digest": DIGEST_NEW, "tag_last_pushed": "2026-11-01T00:00:00"},
                "no valid push time",
            ),
        }.items():
            with (
                self.subTest(label),
                mock.patch("normalbox.releases._fetch_json", return_value=tag),
                self.assertRaisesRegex(CommandError, message),
            ):
                self.source(timedelta(days=7)).record_and_select()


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
