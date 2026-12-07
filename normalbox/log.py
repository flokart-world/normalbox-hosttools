"""Prints the messages of normalbox to the standard output and the standard error."""

import contextlib
import sys
from typing import IO


def say(message: str, *, file: IO[str] | None = None) -> None:
    """Prints `message` to `file`, or to the standard output when `file` is None."""
    # A write to a closed terminal fails. The message is dropped, so that the
    # caller can continue.
    with contextlib.suppress(OSError):
        print(f"normalbox: {message}", file=file or sys.stdout, flush=True)


def warn(message: str) -> None:
    """Prints the warning `message` to the standard error."""
    say(f"warning: {message}", file=sys.stderr)
