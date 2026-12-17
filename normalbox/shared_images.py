"""The build and the properties of the images of normalbox that every workspace shares.

Each of these images is based on the alpine:3 image, so the containers of
each image have the same Unix users and the same programs of BusyBox.
"""

import tempfile
from pathlib import Path

from .docker_client import DockerClient

# The user and the group nobody of Alpine Linux.
NOBODY_USER = "65534:65534"
# A container with this command stays until normalbox removes it. The manual
# of GNU coreutils states that `sleep inf` sleeps indefinitely:
# https://www.gnu.org/software/coreutils/manual/html_node/sleep-invocation.html
# The images run the sleep of BusyBox 1.37.0. Its usage text does not state
# `inf`, but sleep_main() handles `inf` for compatibility with GNU sleep:
# https://github.com/vda-linux/busybox_mirror/blob/be7d1b7b1701d225379bc1665487ed0871b592a5/coreutils/sleep.c#L86-L89
IDLE_COMMAND = ("sleep", "inf")
_IMAGE_ID_FILE_NAME = "image-id"


def build_arguments(*, context: Path, tag: str, image_id_file: Path, no_cache: bool) -> list[str]:
    return [
        "build",
        # The tag of the base image moves with each release of Alpine Linux.
        "--pull",
        *(["--no-cache"] if no_cache else []),
        "--iidfile",
        str(image_id_file),
        "-t",
        tag,
        str(context),
    ]


def build(*, context: Path, tag: str, no_cache: bool, docker_client: DockerClient) -> str:
    """Builds the image of `context` with `tag` through `docker_client`, and returns its ID.

    The ID names the image that this build made, even when another run
    builds the tag again later.
    """
    with tempfile.TemporaryDirectory() as id_dir:
        image_id_file = Path(id_dir) / _IMAGE_ID_FILE_NAME
        docker_client.run(
            build_arguments(
                context=context, tag=tag, image_id_file=image_id_file, no_cache=no_cache
            )
        )
        return image_id_file.read_text()
