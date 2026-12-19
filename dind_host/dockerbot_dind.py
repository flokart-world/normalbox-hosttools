#!/usr/bin/python3 -I
# sudo runs the program for another user, so it must import only the
# modules of the system.
"""Runs the DinD of a workspace while the standard input of the program is open.

`run <name>` prints the line `READY` when the DinD has created its socket.
It returns after the DinD has stopped. The DinD stops when the standard
input reaches its end, also when this program has been killed.

`run-in-unit <name>` is the process of the unit `dind-<name>`. The program
refuses the action in any other process.

`stop <name>` stops the DinD. It returns the status 0 only when the DinD
has stopped, which is also the case when no DinD ran.
"""

import os
import pwd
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
_DOCKERD_ROOTLESS = "/usr/bin/dockerd-rootless.sh"
_DOCKERD_SECCOMP = "/usr/local/libexec/dockerd-seccomp"
_DIND_SUBORDINATE_IDS = "/usr/local/share/dockerbot-dind/dind-subordinate-ids"
_DAEMON_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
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


def build_dind_unit_name(name: WorkspaceName) -> str:
    return f"dind-{name}.service"


def _build_container_name(name: WorkspaceName) -> str:
    return f"dind-{name}"


def _build_journal_identifier(name: WorkspaceName) -> str:
    """Returns the identifier of the output of the DinD of `name` in the journal."""
    return f"dind-{name}"


def _build_network_name(name: WorkspaceName) -> str:
    return f"dind-{name}-net"


def build_daemon_unit_name(name: WorkspaceName) -> str:
    return f"dockerd-{name}.service"


def build_slice_name(name: WorkspaceName) -> str:
    """Returns the name of the slice that holds each process of the DinD of `name`."""
    # systemd puts the slice `a-b.slice` in the slice `a.slice`
    # (systemd.slice(5)). With `-` in the name, the stop of the slice of the
    # workspace `a` would also stop the DinD of the workspace `a-b`. The name
    # of a workspace has no `_`, so 2 workspaces do not get the same slice.
    return f"dind_{name.replace('-', '_')}.slice"


def _build_volume_name(name: WorkspaceName) -> str:
    return f"dind-{name}-data"


def _build_dind_dir(name: WorkspaceName) -> str:
    return f"{_DIND_ROOT}/{name}"


def _build_dind_socket_path(name: WorkspaceName) -> str:
    return f"{_build_dind_dir(name)}/{_DIND_SOCKET_NAME}"


def _build_runtime_dir() -> str:
    return f"/run/user/{os.getuid()}"


def _build_daemon_runtime_dir(name: WorkspaceName) -> str:
    """Returns the directory of the runtime files of the rootless daemon of `name`."""
    return f"{_build_runtime_dir()}/dockerbot-dind/{name}"


def _build_daemon_data_dir(name: WorkspaceName) -> str:
    """Returns the directory of the data of the rootless daemon of `name`."""
    home = pwd.getpwuid(os.getuid()).pw_dir
    return f"{home}/.local/share/dockerbot-dind/{name}"


def _build_docker_host(name: WorkspaceName) -> str:
    """Returns the address of the rootless daemon of `name`."""
    return f"unix://{_build_daemon_runtime_dir(name)}/docker.sock"


def _build_journaled_command(name: WorkspaceName, command: list[str]) -> list[str]:
    """Returns the command that runs `command` with its output in the journal.

    The standard output of the unit is that of the caller, which expects
    only the line `READY` there.
    """
    return [_SYSTEMD_CAT, f"--identifier={_build_journal_identifier(name)}", *command]


def build_dind_unit_command(name: WorkspaceName) -> list[str]:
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
    slice_stop_command = " ".join([*_SYSTEMCTL, "stop", build_slice_name(name)])
    return [
        _SYSTEMD_RUN,
        "--user",
        "--pipe",
        "--wait",
        "--collect",
        "--quiet",
        f"--unit={build_dind_unit_name(name)}",
        f"--setenv=DOCKER_HOST={_build_docker_host(name)}",
        # systemd runs ExecStop while the client that runs the container is
        # alive, and ends the client after the command (`ExecStop=` in
        # systemd.service(5)). So the DinD gets the timeout of the stop
        # command to stop its containers.
        f"--property=ExecStop={stop_setting}",
        # systemd 257 does not run ExecStop after the process of the unit
        # has failed or has been killed, and it runs ExecStopPost also
        # then.
        f"--property=ExecStopPost={stop_setting}",
        # The stop command needs the rootless daemon, so the slice stops
        # after that command.
        f"--property=ExecStopPost={slice_stop_command}",
        _SELF_PATH,
        "run-in-unit",
        name,
    ]


def build_daemon_unit_command(name: WorkspaceName) -> list[str]:
    """Returns the command that starts the rootless daemon of `name` as the unit `dockerd-<name>`.

    The command returns after the daemon has reported that it is ready.
    """
    daemon_runtime_dir = _build_daemon_runtime_dir(name)
    slice_name = build_slice_name(name)
    return [
        _SYSTEMD_RUN,
        "--user",
        "--collect",
        "--quiet",
        f"--unit={build_daemon_unit_name(name)}",
        # The daemon and its containers run in 1 slice, so that the stop of
        # the slice ends the containers also when the daemon does not stop
        # them.
        f"--slice={slice_name}",
        "--property=Type=notify",
        # dockerd reports that it is ready, and it is not the main process
        # of the unit.
        "--property=NotifyAccess=all",
        # The issue https://github.com/moby/moby/issues/41944 reports that,
        # with the default mode, a rootless daemon that runs containers
        # "does not exit fine, but is killed by systemd after the 90s
        # timeout".
        "--property=KillMode=mixed",
        f"--property=SyslogIdentifier={_build_journal_identifier(name)}",
        # The PATH of the user manager comes from the settings of the host,
        # and it can name a directory that a user other than root can write.
        f"--setenv=PATH={_DAEMON_PATH}",
        # XXX: Docker does not document this variable. dockerd-rootless.sh
        # of Docker 29.10.1 runs the program of the variable in the place
        # of dockerd.
        f"--setenv=DOCKERD={_DOCKERD_SECCOMP}",
        # The authors have verified the setup only with this driver.
        "--setenv=DOCKERD_ROOTLESS_ROOTLESSKIT_NET=slirp4netns",
        f"--setenv=DOCKERD_ROOTLESS_ROOTLESSKIT_STATE_DIR={daemon_runtime_dir}/rootlesskit",
        _DOCKERD_ROOTLESS,
        f"--host={_build_docker_host(name)}",
        f"--exec-root={daemon_runtime_dir}/docker",
        f"--pidfile={daemon_runtime_dir}/docker.pid",
        f"--data-root={_build_daemon_data_dir(name)}",
        f"--cgroup-parent={slice_name}",
    ]


def build_container_command(name: WorkspaceName) -> list[str]:
    """Returns the command that runs the DinD container of `name` until the container ends."""
    return [
        _DOCKER,
        "run",
        "--rm",
        "--name",
        _build_container_name(name),
        # With `CAP_SYS_ADMIN` in the user namespace of the rootless daemon
        # of the workspace, a program can change state that the daemon
        # uses.
        "--cap-drop=ALL",
        # newuidmap and newgidmap of the DinD write the ID maps of its user
        # namespace, which needs these capabilities (`user_namespaces(7)`).
        "--cap-add=SETUID",
        "--cap-add=SETGID",
        # A rootless daemon in a container needs a container without the
        # seccomp profile of Docker and without its masks on /proc
        # ("Rootless Docker in Docker" in
        # https://docs.docker.com/engine/security/rootless/tips/). The
        # filter of dockerd-seccomp stays in effect.
        "--security-opt=seccomp=unconfined",
        "--security-opt=systempaths=unconfined",
        # slirp4netns of the DinD needs the device.
        "--device=/dev/net/tun",
        # The entrypoint of the image runs dockerd under docker-init, which
        # is tini, and the process 1 of the container is RootlessKit
        # (dockerd-entrypoint.sh of docker:dind-rootless 29.10.2). The
        # shim of each container on the DinD loses its parent. With the
        # variable, tini reaps the shims. Without it, each shim stays as
        # a zombie.
        "--env=TINI_SUBREAPER=1",
        # Docker forwards the DNS queries of a container on a network that
        # a user created to the name servers of the host
        # (https://docs.docker.com/engine/network/#dns-services), which the
        # egress limits of `dockerbot` accept. A container on the default
        # network sends its queries itself, and the egress limits can
        # reject them.
        "--network",
        _build_network_name(name),
        # The container has the IDs 0 to 65536, and the ID 0 is `dockerbot`
        # on the host. The file gives each other ID to the user of the
        # DinD, which has the UID 1000 ("Rootless Docker in Docker"). So the
        # DinD has 65536 IDs for its containers, and none of them is
        # `dockerbot`.
        "-v",
        f"{_DIND_SUBORDINATE_IDS}:/etc/subuid:ro",
        "-v",
        f"{_DIND_SUBORDINATE_IDS}:/etc/subgid:ro",
        "-v",
        # XXX: The image does not document the directory of its data. The
        # path is that of docker:dind-rootless 29.10.2, in which the user
        # of the DinD owns the directory.
        f"{_build_volume_name(name)}:/home/rootless/.local/share/docker",
        "-v",
        f"{_build_dind_dir(name)}:{_CONTAINER_DIND_DIR}",
        "docker:dind-rootless",
        # The entrypoint of the image adds its default arguments and
        # creates TLS certificates unless the command starts with dockerd.
        # The default arguments make the DinD listen on TCP port 2375 or
        # 2376 of every address (dockerd-entrypoint.sh of
        # docker:dind-rootless 29.10.2).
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


def _read_unit_property(unit: str, *, unit_property: str) -> str:
    return subprocess.run(
        [*_SYSTEMCTL, "show", f"--property={unit_property}", "--value", unit],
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


def _wait_while_input_is_open(client: subprocess.Popen) -> int | None:
    """Returns the status of `client`, or None when the standard input ends before `client` does."""
    while True:
        if _input_ends_in(_POLL_INTERVAL_IN_SECONDS):
            return None
        status = client.poll()
        if status is not None:
            return status


def _run_in_unit(name: WorkspaceName) -> None:
    # Only the unit stops the container, so a container that another
    # process started would run after the end of the input.
    unit = build_dind_unit_name(name)
    if _read_unit_property(unit, unit_property="MainPID") != str(os.getpid()):
        sys.exit(f"dockerbot-dind: the action run-in-unit must be the process of {unit}")
    dind_dir = _build_dind_dir(name)
    os.makedirs(dind_dir, exist_ok=True)
    # The DinD creates its socket as a subordinate UID of this user, and the
    # directory gives that UID only the permissions of the other users.
    os.chmod(dind_dir, stat.S_IMODE(os.stat(dind_dir).st_mode) | stat.S_IRWXO)
    os.makedirs(_build_daemon_runtime_dir(name), exist_ok=True)
    daemon_start_client = subprocess.Popen(
        _build_journaled_command(name, build_daemon_unit_command(name)), stdin=subprocess.DEVNULL
    )
    status = _wait_while_input_is_open(daemon_start_client)
    if status is None:
        # systemd ends the processes of this unit before it runs
        # ExecStopPost (systemd.service(5)). These processes include the
        # command that starts the daemon. So that command sends no request
        # to systemd after ExecStopPost has stopped the slice.
        # FIXME: The command can have sent its request before systemd ended
        # it. When systemd handles that request after the stop of the
        # slice, the daemon starts, and it runs until the next run or stop
        # of the workspace.
        return
    if status != 0:
        sys.exit(f"dockerbot-dind: the start of {build_daemon_unit_name(name)} returned {status}")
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


def _stop_unit(unit: str) -> None:
    """Stops `unit`, and exits when it does not stop."""
    stop_result = subprocess.run(
        [*_SYSTEMCTL, "stop", unit],
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    # systemctl also fails for a unit that systemd does not have, such as
    # the unit of a run that has ended. That failure is no error.
    if (
        stop_result.returncode != 0
        and _read_unit_property(unit, unit_property="LoadState") != _LOAD_STATE_NOT_FOUND
    ):
        sys.exit(f"dockerbot-dind: {unit} did not stop: {stop_result.stderr.strip()}")


def _stop_dind(name: WorkspaceName) -> None:
    """Stops the unit and the slice of `name`, and exits when either does not stop."""
    _stop_unit(build_dind_unit_name(name))
    # The slice can run after the unit has ended, for example when
    # ExecStopPost of the unit did not stop it.
    _stop_unit(build_slice_name(name))


def _run(name: WorkspaceName) -> None:
    _stop_dind(name)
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
        status = subprocess.run(build_dind_unit_command(name), check=False).returncode
    except KeyboardInterrupt:
        # The program must also stop the DinD after Ctrl+C on a terminal.
        status = _INTERRUPTED_STATUS
    _stop_dind(name)
    if status not in (0, _INTERRUPTED_STATUS):
        sys.exit(
            f"dockerbot-dind: systemd-run returned {status} for {build_dind_unit_name(name)}."
            " The journal has the output of the DinD container."
        )
    sys.exit(status)


_ACTIONS = MappingProxyType({"run": _run, "run-in-unit": _run_in_unit, "stop": _stop_dind})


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
    # docker must reach the rootless daemon of the workspace, because that
    # daemon runs the DinD container.
    os.environ["DOCKER_HOST"] = _build_docker_host(arguments.workspace_name)
    try:
        _ACTIONS[arguments.action](arguments.workspace_name)
    except (subprocess.CalledProcessError, OSError) as error:
        sys.exit(f"dockerbot-dind: {error}")


if __name__ == "__main__":
    main()
