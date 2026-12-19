import unittest

from normalbox.host_name import HostName


class HostNameTest(unittest.TestCase):
    def test_accepts_lowercase_labels(self):
        for text in ("internal", "api.example.com", "a-b.example", "1.example"):
            with self.subTest(text):
                self.assertEqual(str(HostName(text)), text)

    def test_a_host_name_rejects_a_character_that_needs_quoting(self):
        for text in ("a b", "a;b", "a\nb", "a,b", "A.example", ""):
            with self.subTest(text), self.assertRaises(ValueError):
                HostName(text)


if __name__ == "__main__":
    unittest.main()
