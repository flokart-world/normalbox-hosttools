import unittest

from normalbox.errors import CommandError
from normalbox.parsing import MappingReader


def _parse_text(context, value):
    if not isinstance(value, str):
        raise CommandError(f"{context} must be a string")
    return value


class MappingReaderTest(unittest.TestCase):
    def test_reads_required_and_optional_entries(self):
        with MappingReader("m", {"a": "x", "b": None}) as reader:
            self.assertEqual(reader.required("a", parse=_parse_text), "x")
            self.assertEqual(reader.optional("b", parse=_parse_text, default="d"), "d")
            self.assertEqual(reader.optional("c", parse=_parse_text, default="d"), "d")

    def test_rejects_the_entries_that_the_block_does_not_read(self):
        with (
            self.assertRaisesRegex(CommandError, "m has unknown keys: 'b', 'c'"),
            MappingReader("m", {"a": "x", "b": "y", "c": "z"}) as reader,
        ):
            reader.required("a", parse=_parse_text)

    def test_reports_the_error_of_a_parser_first(self):
        with (
            self.assertRaisesRegex(CommandError, r"m\.a must be a string"),
            MappingReader("m", {"a": 1, "b": "y"}) as reader,
        ):
            reader.required("a", parse=_parse_text)

    def test_rejects_a_missing_required_entry_and_a_value_that_is_not_a_mapping(self):
        with (
            self.assertRaisesRegex(CommandError, "m must have the keys: a"),
            MappingReader("m", {}) as reader,
        ):
            reader.required("a", parse=_parse_text)
        with self.assertRaisesRegex(CommandError, "m must be a mapping"):
            MappingReader("m", ["a"])


if __name__ == "__main__":
    unittest.main()
