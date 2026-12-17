from collections.abc import Sequence

from .docker_client import DockerClient
from .joined_containers import build_joined_container_options
from .shared_images import NOBODY_USER

_PROJECT_LABEL = "world.flokart.normalbox.project"


def build_sidecar_options(*, box_id: str, project: str) -> list[str]:
    return [
        # Compose does not manage a sidecar, so the label lets find_sidecars
        # list the sidecars of a project.
        "--label",
        f"{_PROJECT_LABEL}={project}",
        *build_joined_container_options(box_id),
        # The output of the sidecar carries the data of the connections,
        # which can hold secrets.
        "--log-driver",
        "none",
        # The command is PID 1 without --init, and the kernel does not
        # deliver to it a signal that it does not handle. A sidecar is ended
        # with SIGTERM.
        "--init",
        "--user",
        NOBODY_USER,
    ]


def build_non_sidecar_labels() -> dict[str, str]:
    """Returns the labels that prevent `find_sidecars` from listing a container.

    Docker gives a container each label of its image that the container
    does not set (`merge` in daemon/commit.go of Moby 29.10.1). A program in
    a box can choose the labels of the image of the box. Without the labels
    that this function returns, the image of a box can make the box a
    sidecar of the project that the image names.
    """
    return {_PROJECT_LABEL: ""}


def find_sidecars(
    *, project: str, docker_client: DockerClient, timeout_in_seconds: float
) -> list[str]:
    output = docker_client.capture(
        ["ps", "-a", "-q", "--filter", f"label={_PROJECT_LABEL}={project}"],
        timeout_in_seconds=timeout_in_seconds,
    )
    return output.split()


def remove_sidecars(
    sidecar_ids: Sequence[str], *, docker_client: DockerClient, timeout_in_seconds: float
) -> None:
    if sidecar_ids:
        docker_client.run(["rm", "-f", "--", *sidecar_ids], timeout_in_seconds=timeout_in_seconds)
