"""Defines the sidecar containers of a box, and finds and removes them.

A sidecar runs in the network namespace of the box, without privileges, and
has the label of the Compose project of the box.
"""

from collections.abc import Sequence

from .commands import capture_checked, run_checked

# The user and the group nobody of Alpine Linux, on which the image is based.
SIDECAR_USER = "65534:65534"
_PROJECT_LABEL = "world.flokart.normalbox.project"


def build_sidecar_options(*, box_id: str, project: str) -> list[str]:
    """Returns the options of `docker run` that put a sidecar in the box without privileges.

    `box_id` is the ID of the container of the box, and `project` is the
    Compose project of the box.
    """
    return [
        # Compose does not manage a sidecar, so the label lets find_sidecars
        # list the sidecars of a project.
        "--label",
        f"{_PROJECT_LABEL}={project}",
        # The output of the sidecar carries the data of the connections,
        # which can hold secrets.
        "--log-driver",
        "none",
        # The command is PID 1 without --init, and the kernel does not
        # deliver to it a signal that it does not handle. A sidecar is ended
        # with SIGTERM.
        "--init",
        "--network",
        f"container:{box_id}",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--user",
        SIDECAR_USER,
    ]


def find_sidecars(*, project: str, timeout_in_seconds: float) -> list[str]:
    """Returns the IDs of the sidecars of `project`, which include the sidecars that have stopped.

    Raises CommandError when Docker fails.
    """
    output = capture_checked(
        ["docker", "ps", "-a", "-q", "--filter", f"label={_PROJECT_LABEL}={project}"],
        timeout_in_seconds=timeout_in_seconds,
    )
    return output.split()


def remove_sidecars(sidecar_ids: Sequence[str], *, timeout_in_seconds: float) -> None:
    """Removes the sidecars `sidecar_ids`, and ends those that run.

    Runs no command when `sidecar_ids` is empty. Raises CommandError when
    Docker fails.
    """
    if sidecar_ids:
        run_checked(
            ["docker", "rm", "-f", "--", *sidecar_ids], timeout_in_seconds=timeout_in_seconds
        )
