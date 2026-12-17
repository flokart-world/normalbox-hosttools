"""Refuses an image of a workspace that has a label that a program of the host can act on.

Docker gives a container each label of its image that the container does
not set (`merge` in daemon/commit.go of Moby 29.10.1), and a program in the
box chooses the labels of the image through the Dockerfile of the
workspace. A program of the host that acts on the labels of each container
of the daemon would then obey the box.

A base image often has the labels that the OCI Image Specification defines,
which only describe the image. So the tools permit these labels.
"""

import json

from .docker_client import DockerClient
from .errors import CommandError
from .images import tagged_image_name
from .terminal_text import quote_untrusted_text
from .workspace import Workspace

# "Pre-Defined Annotation Keys" in annotations.md of the OCI Image
# Specification v1.1.1:
# https://github.com/opencontainers/image-spec/blob/v1.1.1/annotations.md
_OCI_LABEL_NAMES = frozenset(
    f"org.opencontainers.image.{name}"
    for name in (
        "created",
        "authors",
        "url",
        "documentation",
        "source",
        "version",
        "revision",
        "vendor",
        "licenses",
        "ref.name",
        "title",
        "description",
        "base.digest",
        "base.name",
    )
)


def _read_label_names(
    ws: Workspace, *, docker_client: DockerClient, timeout_in_seconds: float
) -> set[str]:
    output = docker_client.capture(
        [
            "image",
            "inspect",
            "--format",
            "{{json .Config.Labels}}",
            tagged_image_name(ws),
        ],
        timeout_in_seconds=timeout_in_seconds,
    )
    # Docker Engine 29.10.1 reported null for an image without a label.
    return set(json.loads(output) or ())


def permit_only_oci_labels(
    ws: Workspace, *, docker_client: DockerClient, timeout_in_seconds: float
) -> None:
    """Raises CommandError when the image has a label that the OCI Image Specification lacks.

    The image is the one that Docker has under the name that the build of
    `ws` gives.
    """
    label_names = _read_label_names(
        ws, docker_client=docker_client, timeout_in_seconds=timeout_in_seconds
    )
    refused_names = sorted(label_names - _OCI_LABEL_NAMES)
    if not refused_names:
        return
    quoted_names = ", ".join(quote_untrusted_text(name) for name in refused_names)
    raise CommandError(
        f"the image of {ws.name} has labels that normalbox does not permit: {quoted_names}."
        " The image can have only the labels that the OCI Image Specification defines. The"
        " labels come from the Dockerfile of the workspace or from an image that it builds on."
    )
