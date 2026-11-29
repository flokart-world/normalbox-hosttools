import os
import tempfile
import unittest
from pathlib import Path

from normalbox.tokens import generate_token, issue_token, remove_token, token_path


class TokenTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime_dir = Path(self.tmp.name).resolve() / "run"

    def test_generated_token_is_new_hexadecimal(self):
        first = generate_token()
        self.assertRegex(first, r"\A[0-9a-f]{64}\Z")
        self.assertNotEqual(first, generate_token())

    def test_token_is_new_each_time(self):
        first = issue_token(self.runtime_dir)
        second = issue_token(self.runtime_dir)
        self.assertNotEqual(first, second)
        self.assertEqual((self.runtime_dir / "token").read_text(), second)

    def test_token_is_private_to_the_owner(self):
        issue_token(self.runtime_dir)
        self.assertEqual(os.stat(self.runtime_dir).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(token_path(self.runtime_dir)).st_mode & 0o777, 0o600)

    def test_remove_token_deletes_the_file(self):
        issue_token(self.runtime_dir)
        remove_token(self.runtime_dir)
        self.assertFalse(token_path(self.runtime_dir).exists())

    def test_remove_token_accepts_a_missing_token(self):
        remove_token(self.runtime_dir)


if __name__ == "__main__":
    unittest.main()
