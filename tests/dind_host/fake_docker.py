#!/usr/bin/python3
"""Replaces the Docker CLI in the tests of dockerbot-dind.

`run` runs the container as a unit of its own, and waits until that unit
stops. So the container is no process of the unit of the caller, as with
the daemon of Docker, and it stays when the process of `run` is killed.
The container creates the socket of the DinD after a delay and waits for a
signal, or fails when the file of the mode holds `fail`. `stop` stops the
container. `ps` prints an ID when the file of the mode holds `remain`, and
nothing in any other case. `rm` ends that mode. Each other command
succeeds.

Each command other than `ps` prints a line, as the commands of Docker
print the ID or the name of what they changed. Each command fails without
the address of the rootless daemon in DOCKER_HOST.
"""

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

MODE_PATH = Path("/tmp/fake-docker-mode")
PID_PATH = Path("/tmp/fake-docker.pid")
CONTAINER_UNIT = "fake-dind-container.service"
# The user of the fake cannot remove the file of the mode, which another
# user wrote, so `rm` records the removal in a file of its own.
_REMOVED_PATH = Path("/tmp/fake-docker-removed")
# The delay shows whether the start of the unit waits for the socket.
_DELAY_IN_SECONDS = 2
_TARGET_SUFFIX = ":/run/dind"
_CONTAINER_COMMAND = "container"


def _mode() -> str:
    return MODE_PATH.read_text().strip() if MODE_PATH.exists() else ""


def _run(arguments: list[str]) -> None:
    (mount,) = (argument for argument in arguments if argument.endswith(_TARGET_SUFFIX))
    os.execv(
        "/usr/bin/systemd-run",
        [
            "systemd-run",
            "--user",
            "--wait",
            "--collect",
            "--quiet",
            f"--unit={CONTAINER_UNIT}",
            __file__,
            _CONTAINER_COMMAND,
            mount.removesuffix(_TARGET_SUFFIX),
        ],
    )


def _run_container(dind_dir: str) -> None:
    time.sleep(_DELAY_IN_SECONDS)
    if _mode() == "fail":
        sys.exit(1)
    server = socket.socket(socket.AF_UNIX)
    server.bind(f"{dind_dir}/docker.sock")
    PID_PATH.write_text(str(os.getpid()))
    signal.pause()


def main() -> None:
    command, *arguments = sys.argv[1:]
    if command == _CONTAINER_COMMAND:
        _run_container(*arguments)
        return
    if os.environ.get("DOCKER_HOST") != f"unix:///run/user/{os.getuid()}/docker.sock":
        sys.exit("the fake of Docker got no address of the rootless daemon")
    if command != "ps":
        print(f"output of {command}", flush=True)
    if command == "run":
        _run(arguments)
    elif command == "stop":
        # systemctl fails when the container does not exist, as `docker stop` does.
        sys.exit(
            subprocess.run(
                ["/usr/bin/systemctl", "--user", "stop", CONTAINER_UNIT], check=False
            ).returncode
        )
    elif command == "ps" and _mode() == "remain" and not _REMOVED_PATH.exists():
        print("0123456789ab")
    elif command == "rm" and _mode() == "remain":
        _REMOVED_PATH.touch()


if __name__ == "__main__":
    main()
