#!/usr/bin/python3 -I
# sudo runs the program for another user, so it must import only the
# modules of the system.
"""Runs the DinD of a workspace while the standard input of the program is open.

`run <name>` starts the unit `dind-input-<name>` in the user manager of
the user who runs the program. The process of the unit holds the standard
input of the program. The unit is bound to the unit `dind@<name>`, so
systemd starts the DinD with the unit, and stops the DinD when the unit
stops. The program prints the line `READY` when the DinD has created its
socket. The unit stops when the standard input reaches its end, also when
this program has been killed. The program returns after the DinD has
stopped.

`hold-input <name>` is the process of the unit `dind-input-<name>`.
"""

import os
import re
import select
import shutil
import stat
import subprocess
import sys
import time
from types import MappingProxyType
from typing import NamedTuple

# The form of the name of a workspace of normalbox. The program has its own
# copy, because it must read only the files that only root can write.
NAME_PATTERN = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
READY_LINE = "READY"
# The status that a shell gives for a command that SIGINT ended.
_INTERRUPTED_STATUS = 130
_DIND_ROOT = "/run/dockerbot"
_SELF_PATH = "/usr/local/libexec/dockerbot-dind"
_SYSTEMCTL = ("/usr/bin/systemctl", "--user")
_SYSTEMD_RUN = "/usr/bin/systemd-run"
_DOCKER = "/usr/bin/docker"
_POLL_INTERVAL_IN_SECONDS = 0.2
_READ_SIZE = 4096


def build_dind_unit_name(name: str) -> str:
    return f"dind@{name}.service"


def build_input_unit_name(name: str) -> str:
    return f"dind-input-{name}.service"


def build_hold_input_command(name: str) -> list[str]:
    """Returns the command that runs `hold-input <name>` as the unit `dind-input-<name>`.

    The unit gets the streams of the caller.
    """
    return [
        _SYSTEMD_RUN,
        "--user",
        "--pipe",
        "--wait",
        "--collect",
        "--quiet",
        f"--unit={build_input_unit_name(name)}",
        f"--property=BindsTo={build_dind_unit_name(name)}",
        _SELF_PATH,
        "hold-input",
        name,
    ]


def _build_socket_path(name: str) -> str:
    return f"{_DIND_ROOT}/{name}/docker.sock"


def _is_socket(path: str) -> bool:
    try:
        return stat.S_ISSOCK(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def _input_ends_in(timeout_in_seconds: float) -> bool:
    """Returns whether the standard input reaches its end in `timeout_in_seconds`.

    The function drops what it reads.
    """
    deadline = time.monotonic() + timeout_in_seconds
    while True:
        remaining_in_seconds = max(0, deadline - time.monotonic())
        if not select.select([sys.stdin.fileno()], [], [], remaining_in_seconds)[0]:
            return False
        if not os.read(sys.stdin.fileno(), _READ_SIZE):
            return True


def _wait_for_end_of_input() -> None:
    """Waits until the standard input reaches its end. Drops what it reads."""
    while os.read(sys.stdin.fileno(), _READ_SIZE):
        pass


def _hold_input(name: str) -> None:
    socket_path = _build_socket_path(name)
    while not _is_socket(socket_path):
        if _input_ends_in(_POLL_INTERVAL_IN_SECONDS):
            return
    print(READY_LINE, flush=True)
    _wait_for_end_of_input()


def _stop_units(name: str) -> None:
    # systemctl fails for the unit of an earlier run that systemd has
    # removed, so the status is not checked.
    subprocess.run(
        [*_SYSTEMCTL, "stop", build_input_unit_name(name)], stderr=subprocess.DEVNULL, check=False
    )
    subprocess.run([*_SYSTEMCTL, "stop", build_dind_unit_name(name)], check=True)


def _stop_dind(name: str) -> None:
    """Stops the units of `name`, and exits when the DinD container remains."""
    _stop_units(name)
    # The container is a process of the rootless daemon and not of the
    # unit, so a stopped unit does not show that the container has stopped.
    remaining_container_ids = subprocess.run(
        [_DOCKER, "ps", "--all", "--quiet", "--filter", f"name=^dind-{name}$"],
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout
    if remaining_container_ids.strip():
        sys.exit(f"dockerbot-dind: the container dind-{name} remains after the stop")


def _run(name: str) -> None:
    # The unit of the DinD removes a container that an earlier run left, so
    # the program accepts such a container here.
    _stop_units(name)
    socket_path = _build_socket_path(name)
    # Only the socket of this run shows that the DinD is ready, so the
    # program removes what an earlier run left. A program in the box can
    # also put another file or a directory at the path.
    try:
        os.unlink(socket_path)
    except FileNotFoundError:
        pass
    except IsADirectoryError:
        shutil.rmtree(socket_path)
    try:
        status = subprocess.run(build_hold_input_command(name), check=False).returncode
    except KeyboardInterrupt:
        # The program must also stop the DinD after Ctrl+C on a terminal.
        status = _INTERRUPTED_STATUS
    dind_failed = (
        subprocess.run(
            [*_SYSTEMCTL, "is-failed", "--quiet", build_dind_unit_name(name)], check=False
        ).returncode
        == 0
    )
    _stop_dind(name)
    if dind_failed:
        sys.exit(
            f"dockerbot-dind: {build_dind_unit_name(name)} failed. See the journal of the user"
            " manager for the unit."
        )
    sys.exit(status)


_ACTIONS = MappingProxyType({"run": _run, "hold-input": _hold_input})


class Invocation(NamedTuple):
    """An action of the program and the workspace that the action is for."""

    action: str
    workspace_name: str


def parse_arguments(arguments: list[str]) -> Invocation:
    """Returns the action and the name of the workspace that `arguments` give.

    Raises ValueError when the arguments are not an action and a name.
    """
    if len(arguments) != 2:
        raise ValueError(f"usage: dockerbot-dind ({'|'.join(_ACTIONS)}) <workspace>")
    action, name = arguments
    if action not in _ACTIONS:
        raise ValueError(f"the action must be one of {', '.join(_ACTIONS)}, and not {action!r}")
    # The units build paths from the name, so the program rejects a name
    # such as `..`.
    if not re.fullmatch(NAME_PATTERN, name):
        raise ValueError(f"{name!r} is not the name of a workspace")
    return Invocation(action=action, workspace_name=name)


def main() -> None:
    try:
        arguments = parse_arguments(sys.argv[1:])
    except ValueError as error:
        sys.exit(f"dockerbot-dind: {error}")
    runtime_dir = f"/run/user/{os.getuid()}"
    # systemctl finds the user manager through XDG_RUNTIME_DIR, and sudo
    # does not set it.
    os.environ["XDG_RUNTIME_DIR"] = runtime_dir
    # docker must reach the rootless daemon of the user who runs the
    # program, because that daemon runs the DinD container.
    os.environ["DOCKER_HOST"] = f"unix://{runtime_dir}/docker.sock"
    try:
        _ACTIONS[arguments.action](arguments.workspace_name)
    except (subprocess.CalledProcessError, OSError) as error:
        sys.exit(f"dockerbot-dind: {error}")


if __name__ == "__main__":
    main()
