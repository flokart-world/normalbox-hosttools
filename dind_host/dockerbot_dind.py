#!/usr/bin/python3 -I
# sudo runs the program for another user, so it must import only the
# modules of the system.
"""Runs the DinD of a workspace while the standard input of the program is open.

`run <name>` starts the unit `dind-<name>` in the user manager of the user
who runs the program. The process of the unit holds the standard input of
the program, and runs the DinD container. It prints the line `READY` when
the DinD has created its socket. It ends when the standard input reaches
its end, also when this program has been killed. systemd stops the DinD
container when the process has ended. The program returns after the unit
has stopped.

systemd creates the unit from the arguments of `systemd-run`. So the unit
has no file, and nothing starts the DinD at the boot of the host.

`run-in-unit <name>` is the process of the unit `dind-<name>`. The program
refuses the action in any other process.

`stop <name>` stops the unit `dind-<name>` and removes the DinD container.
It returns the status 0 only when the container does not exist after that,
which is also the case when no DinD ran.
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
_SYSTEMD_CAT = "/usr/bin/systemd-cat"
_DOCKER = "/usr/bin/docker"
_POLL_INTERVAL_IN_SECONDS = 0.2
_CONTAINER_STOP_TIMEOUT_IN_SECONDS = 20
_LOAD_STATE_NOT_FOUND = "not-found"
_CONTAINER_DIND_DIR = "/run/dind"
_DIND_SOCKET_NAME = "docker.sock"
_READ_SIZE = 4096


class WorkspaceName(str):
    """The name of a workspace of normalbox.

    Raises ValueError when the text does not have the form of such a name.
    """

    __slots__ = ()

    def __new__(cls, text: str) -> "WorkspaceName":
        # The program builds paths from the name, so it rejects a text such
        # as `..`.
        if not re.fullmatch(NAME_PATTERN, text):
            raise ValueError(f"{text!r} is not the name of a workspace")
        return super().__new__(cls, text)


def build_unit_name(name: WorkspaceName) -> str:
    return f"dind-{name}.service"


def _build_container_name(name: WorkspaceName) -> str:
    return f"dind-{name}"


def _build_network_name(name: WorkspaceName) -> str:
    return f"dind-{name}-net"


def _build_volume_name(name: WorkspaceName) -> str:
    return f"dind-{name}-data"


def _build_dind_dir(name: WorkspaceName) -> str:
    return f"{_DIND_ROOT}/{name}"


def _build_dind_socket_path(name: WorkspaceName) -> str:
    return f"{_build_dind_dir(name)}/{_DIND_SOCKET_NAME}"


def _build_runtime_dir() -> str:
    return f"/run/user/{os.getuid()}"


def _build_docker_host() -> str:
    """Returns the address of the rootless daemon of the user who runs the program."""
    return f"unix://{_build_runtime_dir()}/docker.sock"


def _build_journaled_command(name: WorkspaceName, command: list[str]) -> list[str]:
    """Returns the command that runs `command` with its output in the journal.

    The standard output of the unit is that of the caller, which expects
    only the line `READY` there.
    """
    return [_SYSTEMD_CAT, f"--identifier={_build_container_name(name)}", *command]


def build_unit_command(name: WorkspaceName) -> list[str]:
    """Returns the command that runs `run-in-unit <name>` as the unit `dind-<name>`.

    The unit gets the streams of the caller.
    """
    stop_arguments = _build_journaled_command(
        name,
        [
            # The rootless daemon stops the DinD container. The kernel then
            # ends each process in the PID namespace of the container
            # (pid_namespaces(7)), which includes the containers on the
            # DinD. So the stop does not depend on the dockerd of the DinD.
            _DOCKER,
            "stop",
            "-t",
            str(_CONTAINER_STOP_TIMEOUT_IN_SECONDS),
            _build_container_name(name),
        ],
    )
    # systemd reads the command with its own syntax. The name of a
    # workspace has no character of that syntax, so the words are joined
    # as they are.
    stop_command = " ".join(stop_arguments)
    # The stop command fails when the container does not exist, so the
    # unit ignores its status.
    stop_setting = f"-{stop_command}"
    return [
        _SYSTEMD_RUN,
        "--user",
        "--pipe",
        "--wait",
        "--collect",
        "--quiet",
        f"--unit={build_unit_name(name)}",
        "--property=Requires=docker.service",
        "--property=After=docker.service",
        f"--setenv=DOCKER_HOST={_build_docker_host()}",
        # systemd runs ExecStop while the client that runs the container is
        # alive, and ends the client after the command (`ExecStop=` in
        # systemd.service(5)). So the DinD gets the timeout of the stop
        # command to stop its containers.
        f"--property=ExecStop={stop_setting}",
        # systemd 257 does not run ExecStop after the process of the unit
        # has failed or has been killed, and it runs ExecStopPost also
        # then.
        f"--property=ExecStopPost={stop_setting}",
        _SELF_PATH,
        "run-in-unit",
        name,
    ]


def build_container_command(name: WorkspaceName) -> list[str]:
    """Returns the command that runs the DinD container of `name` until the container ends."""
    return [
        _DOCKER,
        "run",
        "--rm",
        "--name",
        _build_container_name(name),
        "--privileged",
        # Each DinD container has its own network, so the DinD containers
        # of 2 workspaces cannot reach each other.
        "--network",
        _build_network_name(name),
        "-v",
        f"{_build_volume_name(name)}:/var/lib/docker",
        "-v",
        f"{_build_dind_dir(name)}:{_CONTAINER_DIND_DIR}",
        "docker:dind",
        # The entrypoint of the image adds its default arguments and
        # creates TLS certificates unless the command starts with dockerd.
        # The default arguments make the DinD listen on TCP port 2375 or
        # 2376 of every address (dockerd-entrypoint.sh of docker:dind
        # 29.10.1).
        "dockerd",
        f"--host=unix://{_CONTAINER_DIND_DIR}/{_DIND_SOCKET_NAME}",
    ]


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


def _read_unit_property(name: WorkspaceName, *, unit_property: str) -> str:
    return subprocess.run(
        [*_SYSTEMCTL, "show", f"--property={unit_property}", "--value", build_unit_name(name)],
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout.strip()


def _remove_container(name: WorkspaceName) -> None:
    """Removes the DinD container of `name`, also when it runs."""
    subprocess.run(
        _build_journaled_command(name, [_DOCKER, "rm", "-f", _build_container_name(name)]),
        stdin=subprocess.DEVNULL,
        check=True,
    )


def _run_in_unit(name: WorkspaceName) -> None:
    # Only the unit stops the container, so a container that another
    # process started would run after the end of the input.
    if _read_unit_property(name, unit_property="MainPID") != str(os.getpid()):
        sys.exit(
            f"dockerbot-dind: the action run-in-unit must be the process of {build_unit_name(name)}"
        )
    os.makedirs(_build_dind_dir(name), exist_ok=True)
    # An earlier run that failed can leave its container.
    _remove_container(name)
    # The command fails when the network exists, which is the case after
    # the first run, so its status is not checked.
    subprocess.run(
        _build_journaled_command(name, [_DOCKER, "network", "create", _build_network_name(name)]),
        stdin=subprocess.DEVNULL,
        check=False,
    )
    container_client = subprocess.Popen(
        _build_journaled_command(name, build_container_command(name)), stdin=subprocess.DEVNULL
    )
    socket_path = _build_dind_socket_path(name)
    is_ready = False
    while True:
        if _input_ends_in(_POLL_INTERVAL_IN_SECONDS):
            # The unit stops the container and ends the client after this
            # process has ended, so the function leaves both as they are.
            return
        status = container_client.poll()
        if status is not None:
            sys.exit(f"dockerbot-dind: the command of the DinD container returned {status}")
        if not is_ready and _is_socket(socket_path):
            print(READY_LINE, flush=True)
            is_ready = True


def _stop_unit(name: WorkspaceName) -> None:
    stop_result = subprocess.run(
        [*_SYSTEMCTL, "stop", build_unit_name(name)],
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    # systemctl also fails for a unit that systemd does not have, such as
    # the unit of a run that has ended. That failure is no error.
    if (
        stop_result.returncode != 0
        and _read_unit_property(name, unit_property="LoadState") != _LOAD_STATE_NOT_FOUND
    ):
        sys.exit(
            f"dockerbot-dind: {build_unit_name(name)} did not stop: {stop_result.stderr.strip()}"
        )


def _stop_dind(name: WorkspaceName) -> None:
    """Stops the unit of `name`, and exits when the DinD container remains."""
    _stop_unit(name)
    # The container is a process of the rootless daemon and not of the
    # unit, so a stopped unit does not show that the container has stopped.
    remaining_container_ids = subprocess.run(
        [_DOCKER, "ps", "--all", "--quiet", "--filter", f"name=^{_build_container_name(name)}$"],
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout
    if remaining_container_ids.strip():
        sys.exit(
            f"dockerbot-dind: the container {_build_container_name(name)} remains after the stop"
        )


def _run(name: WorkspaceName) -> None:
    # The process of the unit removes a container that an earlier run left,
    # so the program accepts such a container here.
    _stop_unit(name)
    socket_path = _build_dind_socket_path(name)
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
        status = subprocess.run(build_unit_command(name), check=False).returncode
    except KeyboardInterrupt:
        # The program must also stop the DinD after Ctrl+C on a terminal.
        status = _INTERRUPTED_STATUS
    _stop_dind(name)
    if status not in (0, _INTERRUPTED_STATUS):
        sys.exit(
            f"dockerbot-dind: systemd-run returned {status} for {build_unit_name(name)}."
            " The journal has the output of the DinD container."
        )
    sys.exit(status)


def _stop(name: WorkspaceName) -> None:
    _stop_unit(name)
    # A run whose stop failed can leave its container, and the unit that
    # stops the container does not exist after that run.
    _remove_container(name)


_ACTIONS = MappingProxyType({"run": _run, "run-in-unit": _run_in_unit, "stop": _stop})


class Invocation(NamedTuple):
    """An action of the program and the workspace that the action is for."""

    action: str
    workspace_name: WorkspaceName


def parse_arguments(arguments: list[str]) -> Invocation:
    """Returns the action and the name of the workspace that `arguments` give.

    Raises ValueError when the arguments are not an action and a name.
    """
    if len(arguments) != 2:
        raise ValueError(f"usage: dockerbot-dind ({'|'.join(_ACTIONS)}) <workspace>")
    action, name = arguments
    if action not in _ACTIONS:
        raise ValueError(f"the action must be one of {', '.join(_ACTIONS)}, and not {action!r}")
    return Invocation(action=action, workspace_name=WorkspaceName(name))


def main() -> None:
    try:
        arguments = parse_arguments(sys.argv[1:])
    except ValueError as error:
        sys.exit(f"dockerbot-dind: {error}")
    # systemctl finds the user manager through XDG_RUNTIME_DIR, and sudo
    # does not set it.
    os.environ["XDG_RUNTIME_DIR"] = _build_runtime_dir()
    # docker must reach the rootless daemon of the user who runs the
    # program, because that daemon runs the DinD container.
    os.environ["DOCKER_HOST"] = _build_docker_host()
    try:
        _ACTIONS[arguments.action](arguments.workspace_name)
    except (subprocess.CalledProcessError, OSError) as error:
        sys.exit(f"dockerbot-dind: {error}")


if __name__ == "__main__":
    main()
