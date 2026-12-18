#!/usr/bin/python3
"""Replaces the Docker CLI and dockerd-rootless.sh in the tests of dockerbot-dind.

The program is the rootless daemon when its name is that of
dockerd-rootless.sh. The daemon reports to systemd that it is ready after a
delay, and waits for a signal. It never reports when the file of the mode
holds `hang-daemon`. It fails when the file of the mode holds
`fail-daemon`, when it did not get the settings of dockerbot-dind, or when
it does not run in the slice that it got for its containers.

In any other case, the program is the Docker CLI. Each command fails
unless DOCKER_HOST names the socket of a daemon that runs.

`run` runs the container as a unit of its own in the slice of the daemon,
and waits until that unit stops. So the container is no process of the unit
of the caller, as with the daemon of Docker, and it stays when the process
of `run` is killed. The container creates the socket of the DinD after a
delay and waits for a signal, or fails when the file of the mode holds
`fail`. `stop` stops the container, or leaves it when the file of the mode
holds `ignore-stop`. Each other command succeeds.

Each command prints a line, as the commands of Docker print the ID or the
name of what they changed.
"""

import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import MappingProxyType

MODE_PATH = Path("/tmp/fake-docker-mode")
# The delays show whether the start of the unit waits for the daemon and for
# the socket.
_DELAY_IN_SECONDS = 2
_DAEMON_PROGRAM_NAME = "dockerd-rootless.sh"
_DAEMON_ENVIRONMENT = MappingProxyType(
    {
        "DOCKERD": "/usr/local/libexec/dockerd-seccomp",
        "DOCKERD_ROOTLESS_ROOTLESSKIT_NET": "slirp4netns",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    }
)
_HOST_PREFIX = "unix://"
_TARGET_SUFFIX = ":/run/dind"
_CONTAINER_COMMAND = "container"


def build_container_unit_name(workspace_name: str) -> str:
    return f"fake-dind-container-{workspace_name}.service"


def build_pid_path(workspace_name: str) -> Path:
    """Returns the path of the file that holds the PID of the container of `workspace_name`."""
    return Path(f"/tmp/fake-docker-{workspace_name}.pid")


def _mode() -> str:
    return MODE_PATH.read_text().strip() if MODE_PATH.exists() else ""


def _build_slice_path(daemon_runtime_dir: Path) -> Path:
    """Returns the path of the file that holds the slice of the daemon while the daemon runs."""
    return daemon_runtime_dir / "slice"


def _find_option(arguments: list[str], *, name: str) -> str:
    prefix = f"--{name}="
    (value,) = (
        argument.removeprefix(prefix) for argument in arguments if argument.startswith(prefix)
    )
    return value


def _run_daemon(arguments: list[str]) -> None:
    for variable_name, value in _DAEMON_ENVIRONMENT.items():
        if os.environ.get(variable_name) != value:
            sys.exit(f"the fake of the daemon got no {variable_name}={value}")
    daemon_runtime_dir = Path(
        _find_option(arguments, name="host").removeprefix(_HOST_PREFIX)
    ).parent
    for option_name in ("exec-root", "pidfile"):
        if Path(_find_option(arguments, name=option_name)).parent != daemon_runtime_dir:
            sys.exit(
                f"the fake of the daemon got the option {option_name} outside {daemon_runtime_dir}"
            )
    data_dir = Path(_find_option(arguments, name="data-root"))
    if data_dir.name != daemon_runtime_dir.name:
        sys.exit(f"the fake of the daemon got the data of another workspace: {data_dir}")
    slice_name = _find_option(arguments, name="cgroup-parent")
    if f"/{slice_name}/" not in Path("/proc/self/cgroup").read_text():
        sys.exit(f"the fake of the daemon does not run in {slice_name}")
    time.sleep(_DELAY_IN_SECONDS)
    if _mode() == "fail-daemon":
        sys.exit(1)
    if _mode() == "hang-daemon":
        signal.pause()
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    slice_path = _build_slice_path(daemon_runtime_dir)
    slice_path.write_text(slice_name)
    print("output of the daemon", flush=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notification:
        notification.connect(os.environ["NOTIFY_SOCKET"])
        notification.send(b"READY=1")
    signal.sigwait({signal.SIGTERM})
    slice_path.unlink()


def _run(arguments: list[str], *, workspace_name: str, slice_name: str) -> None:
    (mount,) = (argument for argument in arguments if argument.endswith(_TARGET_SUFFIX))
    os.execv(
        "/usr/bin/systemd-run",
        [
            "systemd-run",
            "--user",
            "--wait",
            "--collect",
            "--quiet",
            f"--unit={build_container_unit_name(workspace_name)}",
            f"--slice={slice_name}",
            __file__,
            _CONTAINER_COMMAND,
            mount.removesuffix(_TARGET_SUFFIX),
        ],
    )


def _run_container(dind_dir: Path) -> None:
    time.sleep(_DELAY_IN_SECONDS)
    if _mode() == "fail":
        sys.exit(1)
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(dind_dir / "docker.sock"))
    # dockerbot-dind names the directory of the DinD after the workspace.
    build_pid_path(dind_dir.name).write_text(str(os.getpid()))
    signal.pause()


def _run_client(command: str, arguments: list[str]) -> None:
    host = os.environ.get("DOCKER_HOST", "")
    host_match = re.fullmatch(
        rf"{_HOST_PREFIX}(?P<daemon_runtime_dir>/run/user/{os.getuid()}/dockerbot-dind/"
        r"(?P<workspace_name>[^/]+))/docker\.sock",
        host,
    )
    if not host_match:
        sys.exit(f"the fake of Docker got no address of a rootless daemon of a workspace: {host}")
    slice_path = _build_slice_path(Path(host_match["daemon_runtime_dir"]))
    if not slice_path.exists():
        sys.exit(f"the fake of Docker found no daemon at {host}")
    workspace_name = host_match["workspace_name"]
    print(f"output of {command}", flush=True)
    if command == "run":
        _run(arguments, workspace_name=workspace_name, slice_name=slice_path.read_text())
    elif command == "stop" and _mode() != "ignore-stop":
        # systemctl fails when the container does not exist, as `docker stop` does.
        sys.exit(
            subprocess.run(
                ["/usr/bin/systemctl", "--user", "stop", build_container_unit_name(workspace_name)],
                check=False,
            ).returncode
        )


def main() -> None:
    if Path(sys.argv[0]).name == _DAEMON_PROGRAM_NAME:
        _run_daemon(sys.argv[1:])
        return
    command, *arguments = sys.argv[1:]
    if command == _CONTAINER_COMMAND:
        (dind_dir,) = arguments
        _run_container(Path(dind_dir))
    else:
        _run_client(command, arguments)


if __name__ == "__main__":
    main()
