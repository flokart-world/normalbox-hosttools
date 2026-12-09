import contextlib
import sys
from typing import IO


def say(message: str, *, file: IO[str] | None = None) -> None:
    # A write to a closed terminal fails, and the failure must not stop the
    # caller.
    with contextlib.suppress(OSError):
        print(f"normalbox: {message}", file=file or sys.stdout, flush=True)


def warn(message: str) -> None:
    say(f"warning: {message}", file=sys.stderr)
