#!/usr/bin/python3
"""Replaces the Docker CLI in the tests of dind@.service.

`run` creates the socket of the DinD after a delay and waits for a signal,
or fails when the file of the mode holds `fail`. `stop` ends the process of
`run`. `ps` prints an ID when the file of the mode holds `remain`, and
nothing in any other case. `rm` ends that mode. Each other command
succeeds.
"""

import os
import signal
import socket
import sys
import time
from pathlib import Path

MODE_PATH = Path("/tmp/fake-docker-mode")
PID_PATH = Path("/tmp/fake-docker.pid")
# The user of the fake cannot remove the file of the mode, which another
# user wrote, so `rm` records the removal in a file of its own.
_REMOVED_PATH = Path("/tmp/fake-docker-removed")
# The delay shows whether the start of the unit waits for the socket.
_DELAY_IN_SECONDS = 2
_TARGET_SUFFIX = ":/run/dind"


def _mode() -> str:
    return MODE_PATH.read_text().strip() if MODE_PATH.exists() else ""


def _run(arguments: list[str]) -> None:
    time.sleep(_DELAY_IN_SECONDS)
    if _mode() == "fail":
        sys.exit(1)
    (mount,) = (argument for argument in arguments if argument.endswith(_TARGET_SUFFIX))
    server = socket.socket(socket.AF_UNIX)
    server.bind(f"{mount.removesuffix(_TARGET_SUFFIX)}/docker.sock")
    PID_PATH.write_text(str(os.getpid()))
    signal.pause()


def main() -> None:
    command, *arguments = sys.argv[1:]
    if command == "run":
        _run(arguments)
    elif command == "stop":
        os.kill(int(PID_PATH.read_text()), signal.SIGTERM)
    elif command == "ps" and _mode() == "remain" and not _REMOVED_PATH.exists():
        print("0123456789ab")
    elif command == "rm" and _mode() == "remain":
        _REMOVED_PATH.touch()


if __name__ == "__main__":
    main()
