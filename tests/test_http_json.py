import io
import unittest
import urllib.error
from unittest import mock

from normalbox import http_json
from normalbox.errors import CommandError


class FetchJsonTest(unittest.TestCase):
    def test_reports_a_failed_request(self):
        for label, error in {
            "network": urllib.error.URLError("unreachable"),
            "timeout": TimeoutError("timed out"),
        }.items():
            with (
                self.subTest(label),
                mock.patch("normalbox.http_json.urllib.request.urlopen", side_effect=error),
                self.assertRaisesRegex(CommandError, "cannot read https://example.com"),
            ):
                http_json.fetch_json("https://example.com")

    def test_reports_an_answer_that_is_not_json(self):
        response = mock.MagicMock()
        response.__enter__.return_value = io.BytesIO(b"<html>")
        with (
            mock.patch("normalbox.http_json.urllib.request.urlopen", return_value=response),
            self.assertRaisesRegex(CommandError, "cannot read https://example.com"),
        ):
            http_json.fetch_json("https://example.com")


if __name__ == "__main__":
    unittest.main()
