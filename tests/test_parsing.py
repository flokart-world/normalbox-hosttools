import unittest

from normalbox.errors import CommandError
from normalbox.parsing import MappingReader, MissingKey, parse_unique_strings, require


def _parse_text(value, *, context):
    if not isinstance(value, str):
        raise CommandError(f"{context} must be a string")
    return value


class MappingReaderTest(unittest.TestCase):
    def test_reads_required_and_optional_entries(self):
        with MappingReader(context="m", value={"a": "x", "b": None}) as reader:
            self.assertEqual(reader.required(key="a", parse=_parse_text), "x")
            self.assertEqual(reader.optional(key="b", parse=_parse_text, default="d"), "d")
            self.assertEqual(reader.optional(key="c", parse=_parse_text, default="d"), "d")

    def test_rejects_the_entries_that_the_block_does_not_read(self):
        with (
            self.assertRaisesRegex(CommandError, "m has unknown keys: 'b', 'c'"),
            MappingReader(context="m", value={"a": "x", "b": "y", "c": "z"}) as reader,
        ):
            reader.required(key="a", parse=_parse_text)

    def test_reports_the_error_of_a_parser_first(self):
        with (
            self.assertRaisesRegex(CommandError, r"m\.a must be a string"),
            MappingReader(context="m", value={"a": 1, "b": "y"}) as reader,
        ):
            reader.required(key="a", parse=_parse_text)

    def test_rejects_a_missing_required_entry_and_a_value_that_is_not_a_mapping(self):
        with (
            self.assertRaisesRegex(CommandError, "m must have the keys: a"),
            MappingReader(context="m", value={}) as reader,
        ):
            reader.required(key="a", parse=_parse_text)
        with self.assertRaisesRegex(CommandError, "m must be a mapping"):
            MappingReader(context="m", value=["a"])

    def test_records_a_missing_entry_that_is_required_on_use(self):
        with MappingReader(context="m", value={"a": "x"}) as reader:
            self.assertEqual(reader.required_on_use(key="a", parse=_parse_text), "x")
            self.assertEqual(
                reader.required_on_use(key="b", parse=_parse_text),
                MissingKey(context="m", key="b"),
            )

    def test_parses_an_entry_that_is_required_on_use_when_the_block_reads_it(self):
        with (
            self.assertRaisesRegex(CommandError, r"^m\.a must be a string$"),
            MappingReader(context="m", value={"a": 1}) as reader,
        ):
            reader.required_on_use(key="a", parse=_parse_text)


class RequireTest(unittest.TestCase):
    def test_returns_a_value(self):
        self.assertEqual(require("x"), "x")

    def test_rejects_a_missing_key(self):
        with self.assertRaisesRegex(CommandError, "^m must have the keys: a$"):
            require(MissingKey(context="m", key="a"))


class ParseUniqueStringsTest(unittest.TestCase):
    def test_the_message_does_not_expand_an_item_of_nested_shared_lists(self):
        # Each level doubles the size of the repr, so 40 levels would be
        # about 2**40 items if the message expanded the item.
        item = ["x", "x"]
        for _ in range(39):
            item = [item, item]
        with self.assertRaisesRegex(CommandError, "^features has an item of type list$"):
            parse_unique_strings([item], context="features")


if __name__ == "__main__":
    unittest.main()
