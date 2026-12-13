import unittest
from pathlib import Path

from normalbox.terminal_text import OutputFilter, quote_untrusted_path, quote_untrusted_text

_OUTPUT_OF_A_BUILD = (
    "\x1b[?25l[+] Building 0.1s\r\n\x1b[34m => step\x1b[0m\x1b[2K\r\n\x1b[1A\x1b[2B\x1b[0G"
    "\x1b]0;title\x07\x1b]52;c;ZWNobw==\x1b\\text é 日本\x9b6n\x1b[6n\x1b[?25h\n"
).encode()


def _filter(output: bytes) -> bytes:
    return OutputFilter().pass_allowed(output)


class OutputFilterTest(unittest.TestCase):
    def test_passes_the_text_with_its_lines_and_tabs(self):
        output = "a\tb\r\nc é 日本 \U0001f600\n".encode()
        self.assertEqual(_filter(output), output)

    def test_removes_the_other_control_characters(self):
        self.assertEqual(_filter(b"a\x00\x07\x08\x0b\x0c\x0e\x18\x1a\x7fb"), b"ab")

    def test_removes_the_control_characters_of_2_bytes(self):
        output = "a\x80\x85\x90\x9b6n\x9d52;c;ZWNobw==\x9cb".encode()
        self.assertEqual(_filter(output), b"a6n52;c;ZWNobw==b")

    def test_passes_the_sequences_of_the_progress_displays(self):
        for sequence in (
            b"\x1b[0m",
            b"\x1b[m",
            b"\x1b[1;31m",
            b"\x1b[38;2;255;255;255;48;2;255;255;255m",
            b"\x1b[3A",
            b"\x1b[A",
            b"\x1b[12B",
            b"\x1b[0G",
            b"\x1b[2K",
            b"\x1b[K",
            b"\x1b[?25h",
            b"\x1b[?25l",
        ):
            with self.subTest(sequence=sequence):
                self.assertEqual(_filter(b"a" + sequence + b"b"), b"a" + sequence + b"b")

    def test_removes_the_other_control_sequences(self):
        for sequence in (
            # A report of the cursor position, which the terminal answers.
            b"\x1b[6n",
            b"\x1b[c",
            b"\x1b[2J",
            b"\x1b[3J",
            b"\x1b[1;1H",
            b"\x1b[?1049h",
            b"\x1b[?1000h",
            b"\x1b[?25$p",
            b"\x1b[21t",
            b"\x1b[1;2A",
            b"\x1b[?25m",
            b"\x1b[>0c",
            b"\x1b[0 q",
        ):
            with self.subTest(sequence=sequence):
                self.assertEqual(_filter(b"a" + sequence + b"b"), b"ab")

    def test_removes_a_control_string_that_a_bell_ends(self):
        self.assertEqual(_filter(b"a\x1b]0;title\x07b"), b"ab")

    def test_removes_a_control_string_that_a_string_terminator_ends(self):
        for introducer in (b"]", b"P", b"X", b"^", b"_"):
            with self.subTest(introducer=introducer):
                self.assertEqual(_filter(b"a\x1b" + introducer + b"52;c;ZWNobw==\x1b\\b"), b"ab")

    def test_an_escape_character_in_a_control_string_starts_a_sequence(self):
        self.assertEqual(_filter(b"a\x1b]0;title\x1b[31mb"), b"a\x1b[31mb")

    def test_removes_the_escape_sequences_without_a_control_sequence(self):
        for sequence in (b"\x1bc", b"\x1b7", b"\x1b(B", b"\x1b#8", b"\x1b%G", b"\x1b\x1bc"):
            with self.subTest(sequence=sequence):
                self.assertEqual(_filter(b"a" + sequence + b"b"), b"ab")

    def test_a_character_that_no_sequence_can_hold_ends_the_sequence_as_text(self):
        self.assertEqual(_filter("a\x1b[3\nb\x1b\ré\x1b[1é".encode()), "a\nb\réé".encode())

    def test_passes_a_control_sequence_of_the_longest_length(self):
        sequence = b"\x1b[" + b"1;" * 32 + b"m"
        self.assertEqual(_filter(b"a" + sequence + b"b"), b"a" + sequence + b"b")

    def test_ends_a_control_sequence_that_is_too_long(self):
        self.assertEqual(_filter(b"a\x1b[" + b"1;" * 32 + b"1mb"), b"amb")

    def test_a_sequence_without_an_end_passes_nothing(self):
        self.assertEqual(_filter(b"a\x1b]52;c;ZWNobw==\nb\nc"), b"a")
        self.assertEqual(_filter(b"a\x1b[31"), b"a")

    def test_writes_a_replacement_for_the_bytes_that_are_not_utf_8(self):
        self.assertEqual(_filter(b"a\x9b6n\xffb"), "a�6n�b".encode())

    def test_the_finish_writes_a_replacement_for_an_incomplete_character(self):
        output_filter = OutputFilter()
        self.assertEqual(output_filter.pass_allowed(b"a\xe6\x97"), b"a")
        self.assertEqual(output_filter.finish(), "\ufffd".encode())

    def test_the_finish_passes_nothing_of_a_sequence_without_an_end(self):
        output_filter = OutputFilter()
        self.assertEqual(output_filter.pass_allowed(b"a\x1b[31"), b"a")
        self.assertEqual(output_filter.finish(), b"")

    def test_gives_the_same_output_for_each_split_of_the_input(self):
        expected = (
            "\x1b[?25l[+] Building 0.1s\r\n\x1b[34m => step\x1b[0m\x1b[2K\r\n\x1b[1A\x1b[2B"
            "\x1b[0Gtext é 日本6n\x1b[?25h\n"
        ).encode()
        self.assertEqual(_filter(_OUTPUT_OF_A_BUILD), expected)
        for split in range(1, len(_OUTPUT_OF_A_BUILD)):
            with self.subTest(split=split):
                output_filter = OutputFilter()
                self.assertEqual(
                    output_filter.pass_allowed(_OUTPUT_OF_A_BUILD[:split])
                    + output_filter.pass_allowed(_OUTPUT_OF_A_BUILD[split:]),
                    expected,
                )

    def test_gives_the_same_output_for_an_input_of_single_bytes(self):
        output_filter = OutputFilter()
        passed = b"".join(
            output_filter.pass_allowed(bytes([byte])) for byte in b"a\x1b[31m\x1b]0;t\x07\xc3\xa9\n"
        )
        self.assertEqual(passed, "a\x1b[31mé\n".encode())

    def test_the_text_after_a_removed_sequence_passes_as_text(self):
        self.assertEqual(_filter(b"a\x1b[6n[1mb"), b"a[1mb")

    def test_an_escape_character_in_a_control_sequence_starts_a_sequence(self):
        self.assertEqual(_filter(b"a\x1b[\x1b[6nb"), b"ab")
        self.assertEqual(_filter(b"a\x1b[\x1b[1mb"), b"a\x1b[1mb")


class QuoteUntrustedTextTest(unittest.TestCase):
    def test_quotes_the_text(self):
        self.assertEqual(quote_untrusted_text("a é 日本"), "'a é 日本'")

    def test_quotes_a_path_as_its_text(self):
        self.assertEqual(quote_untrusted_path(Path("/a b/\x1b")), "'/a b/\\x1b'")
        self.assertEqual(quote_untrusted_path("/a b"), "'/a b'")

    def test_shows_each_control_character_in_the_escaped_form(self):
        self.assertEqual(
            quote_untrusted_text("a\x1b[31m\r\n\t\x00\x07\x7f\x9bb"),
            "'a\\x1b[31m\\r\\n\\t\\x00\\x07\\x7f\\x9bb'",
        )

    def test_holds_the_whole_text_of_the_longest_length(self):
        self.assertEqual(quote_untrusted_text("a" * 1000), "'" + "a" * 1000 + "'")

    def test_tells_how_many_characters_it_leaves_out(self):
        self.assertEqual(
            quote_untrusted_text("a" * 1000 + "bcd"), "'" + "a" * 1000 + "' and 3 more character(s)"
        )


if __name__ == "__main__":
    unittest.main()
