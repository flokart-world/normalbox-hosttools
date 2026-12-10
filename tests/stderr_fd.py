import contextlib
import os
from pathlib import Path


@contextlib.contextmanager
def capture_stderr_fd(path: Path):
    """Redirects the file descriptor 2 to the file `path` during the context.

    The file gets what the process and its children write to the descriptor.
    """
    saved = os.dup(2)
    try:
        with open(path, "w") as capture:
            os.dup2(capture.fileno(), 2)
        yield
    finally:
        os.dup2(saved, 2)
        os.close(saved)
