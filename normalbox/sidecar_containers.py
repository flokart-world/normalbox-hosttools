from collections.abc import Sequence

from .commands import capture_checked, run_checked

# The user and the group nobody of Alpine Linux, on which the image is based.
SIDECAR_USER = "65534:65534"
_PROJECT_LABEL = "world.flokart.normalbox.project"


def build_sidecar_options(*, box_id: str, project: str) -> list[str]:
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
    output = capture_checked(
        ["docker", "ps", "-a", "-q", "--filter", f"label={_PROJECT_LABEL}={project}"],
        timeout_in_seconds=timeout_in_seconds,
    )
    return output.split()


def remove_sidecars(sidecar_ids: Sequence[str], *, timeout_in_seconds: float) -> None:
    if sidecar_ids:
        run_checked(
            ["docker", "rm", "-f", "--", *sidecar_ids], timeout_in_seconds=timeout_in_seconds
        )
