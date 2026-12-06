"""Stops the containers on the per-workspace Docker daemon (dind) from the host."""

import os
import stat
from pathlib import Path

from .commands import capture_checked, run_checked
from .errors import CommandError

DIND_SOCKET_NAME = "docker.sock"


def stop_dind_containers(name: str, dind_root: Path, *, timeout_in_seconds: float) -> None:
    """Stops every container on the dind of the workspace `name`, whose directory is in `dind_root`.

    Raises CommandError in the following cases:
    - The socket of the dind cannot be opened, or is not a socket.
    - Docker fails, or does not finish in `timeout_in_seconds` seconds.
    """
    dind_socket = dind_root / name / DIND_SOCKET_NAME
    # The AI can remove the socket from the box, where the directory is
    # mounted, or through its own dind. A missing socket therefore does not
    # show that dind has stopped, so the hint also names a restart, which
    # creates the socket again.
    hint = f"Start the dind of workspace {name}, or restart it if it runs."
    # The AI can also replace the socket with a link to another daemon, such
    # as the daemon of the host, so the open does not follow a link.
    try:
        socket_fd = os.open(dind_socket, os.O_PATH | os.O_NOFOLLOW)
    except OSError as open_error:
        raise CommandError(f"cannot open {dind_socket}: {open_error}. {hint}") from None
    try:
        # A link is opened as the link itself, and the type of the opened
        # file tells it apart.
        if not stat.S_ISSOCK(os.fstat(socket_fd).st_mode):
            raise CommandError(f"{dind_socket} is not a socket. {hint}")
        # Docker reaches the socket through the descriptor and not through
        # the path, so a swap after the open does not change the daemon.
        dind = ["docker", "-H", f"unix:///proc/self/fd/{socket_fd}"]
        ids = capture_checked(
            [*dind, "ps", "-q"],
            timeout_in_seconds=timeout_in_seconds,
            pass_fds=(socket_fd,),
        ).split()
        if ids:
            # The ids come from a daemon that the AI controls, so each id
            # must come after `--`, where Docker does not read options.
            run_checked(
                [*dind, "stop", "--", *ids],
                timeout_in_seconds=timeout_in_seconds,
                pass_fds=(socket_fd,),
            )
    finally:
        os.close(socket_fd)
