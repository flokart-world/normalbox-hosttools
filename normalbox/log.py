import contextlib
import sys
from typing import IO


def say(message: str, *, file: IO[str] | None = None) -> None:
    # A write to a closed terminal fails. The message is dropped, so that the
    # caller can continue.
    with contextlib.suppress(OSError):
        print(f"normalbox: {message}", file=file or sys.stdout, flush=True)


def warn(message: str) -> None:
    say(f"warning: {message}", file=sys.stderr)
