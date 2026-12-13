"""Limits how the text that normalbox prints can control the terminal.

A program in the box chooses parts of that text, and a terminal obeys the
control characters and the control sequences in what it shows.
"""

import codecs
import enum
import os
import re

_ESCAPE = "\x1b"
_BELL = "\x07"
_CONTROL_SEQUENCE_INTRODUCER = "["
# The characters that follow the escape character in OSC, DCS, SOS, PM
# and APC (section 8.3 of ECMA-48, 5th edition).
_CONTROL_STRING_INTRODUCERS = frozenset("]PX^_")
# The limit of the characters that the filter keeps of a control sequence
# before the final character. It bounds the memory that a sequence without
# a final character uses. A sequence that sets 2 colors of 24 bits has 33
# such characters.
_MAX_CONTROL_SEQUENCE_LENGTH = 64
# A progress display needs these sequences. None of them makes a terminal
# answer, and none of them changes the clipboard or the title of the
# terminal.
_PASSED_CONTROL_SEQUENCE = re.compile(r"[0-9;]*m|[0-9]*[ABGK]|\?25[hl]")
_PASSED_CONTROL_CHARACTERS = frozenset("\n\r\t")
# The sets C0 and C1 (sections 5.2 and 5.3 of ECMA-48, 5th edition), and
# DEL.
_CONTROL_CHARACTERS = frozenset(map(chr, (*range(0x20), *range(0x7F, 0xA0))))
# The limit prevents 1 untrusted text from filling the terminal and the
# log. The number has no other basis.
_MAX_QUOTED_LENGTH = 1000


def quote_untrusted_text(text: str) -> str:
    r"""Returns `text` as a quoted string that a message of normalbox can hold.

    The string shows each control character in the escaped form of Python,
    such as `\x1b`. Of a long `text`, the string holds only the first
    characters, and then tells how many characters it leaves out.
    """
    if len(text) <= _MAX_QUOTED_LENGTH:
        return repr(text)
    omitted = len(text) - _MAX_QUOTED_LENGTH
    return f"{text[:_MAX_QUOTED_LENGTH]!r} and {omitted} more character(s)"


def quote_untrusted_path(path: os.PathLike[str] | str) -> str:
    """Returns `path` as a quoted string, in the form that `quote_untrusted_text` gives."""
    return quote_untrusted_text(os.fspath(path))


# Section 5.4 of ECMA-48, 5th edition, defines the ranges of the
# intermediate characters, the parameter characters and the final
# character of a control sequence.


def _is_intermediate(character: str) -> bool:
    return " " <= character <= "/"


def _is_parameter(character: str) -> bool:
    return "0" <= character <= "?"


def _is_final_of_control_sequence(character: str) -> bool:
    return "@" <= character <= "~"


# The characters from `@` to `~` end the escape sequences of sections 5.3
# and 5.5 of ECMA-48, 5th edition. The characters from `0` to `?` end the
# sequences of terminals that the standard does not define, such as
# `ESC 7`, so the filter removes those characters with the sequence.
def _is_final_of_escape_sequence(character: str) -> bool:
    return "0" <= character <= "~"


class _State(enum.Enum):
    TEXT = enum.auto()
    ESCAPE = enum.auto()
    ESCAPE_INTERMEDIATE = enum.auto()
    CONTROL_SEQUENCE = enum.auto()
    CONTROL_STRING = enum.auto()


class OutputFilter:
    """Limits how the output of a command can control a terminal.

    The printable characters, the line feed, the carriage return and the
    tab pass. Of the control sequences, the ones that a progress display
    needs pass, and each passes whole. No other control character and no
    other sequence passes.

    The filter reads the output as UTF-8, and writes U+FFFD in place of
    the bytes that are not UTF-8.

    Call `pass_allowed` for each part of the output in its order, and
    `finish` after the last part.
    """

    def __init__(self) -> None:
        # A terminal that reads UTF-8 obeys the control characters from
        # U+0080 to U+009F, which are 2 bytes each. So the filter works on
        # the characters and not on the bytes.
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._state = _State.TEXT
        self._control_sequence = ""

    def _pass_text(self, character: str) -> str:
        self._state = _State.TEXT
        if character in _CONTROL_CHARACTERS and character not in _PASSED_CONTROL_CHARACTERS:
            return ""
        return character

    def _advance_in_escape_sequence(self, character: str) -> str:
        if _is_intermediate(character):
            self._state = _State.ESCAPE_INTERMEDIATE
            return ""
        if _is_final_of_escape_sequence(character):
            self._state = _State.TEXT
            return ""
        return self._pass_text(character)

    def _advance_after_escape(self, character: str) -> str:
        if character == _CONTROL_SEQUENCE_INTRODUCER:
            self._state = _State.CONTROL_SEQUENCE
            self._control_sequence = ""
            return ""
        if character in _CONTROL_STRING_INTRODUCERS:
            self._state = _State.CONTROL_STRING
            return ""
        return self._advance_in_escape_sequence(character)

    def _advance_in_control_sequence(self, character: str) -> str:
        if _is_final_of_control_sequence(character):
            self._state = _State.TEXT
            sequence = self._control_sequence + character
            if _PASSED_CONTROL_SEQUENCE.fullmatch(sequence):
                return _ESCAPE + _CONTROL_SEQUENCE_INTRODUCER + sequence
            return ""
        if not (_is_parameter(character) or _is_intermediate(character)):
            return self._pass_text(character)
        if len(self._control_sequence) == _MAX_CONTROL_SEQUENCE_LENGTH:
            self._state = _State.TEXT
            return ""
        self._control_sequence += character
        return ""

    def _advance(self, character: str) -> str:
        # An escape character ends a control string too, so a string
        # without an end removes the output only up to the next escape
        # character. The `\` of the string terminator then ends the escape
        # sequence.
        if character == _ESCAPE:
            self._state = _State.ESCAPE
            return ""
        match self._state:
            case _State.TEXT:
                return self._pass_text(character)
            case _State.ESCAPE:
                return self._advance_after_escape(character)
            case _State.ESCAPE_INTERMEDIATE:
                return self._advance_in_escape_sequence(character)
            case _State.CONTROL_SEQUENCE:
                return self._advance_in_control_sequence(character)
            case _State.CONTROL_STRING:
                if character == _BELL:
                    self._state = _State.TEXT
                return ""

    def pass_allowed(self, output: bytes) -> bytes:
        """Returns what passes of `output`, which continues the output of the earlier calls."""
        return "".join(map(self._advance, self._decoder.decode(output))).encode()

    def finish(self) -> bytes:
        """Returns what passes of an incomplete character at the end of the output.

        A sequence that the output did not end passes nothing.
        """
        return "".join(map(self._advance, self._decoder.decode(b"", final=True))).encode()
