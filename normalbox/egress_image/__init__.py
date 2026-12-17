"""The image of the network holder and of the containers that load the egress limits.

The image has nft in its path.
"""

from pathlib import Path

from .. import shared_images
from ..docker_client import DockerClient

_CONTEXT = Path(__file__).parent / "image"
_TAG = "normalbox-egress"


def build(*, no_cache: bool, docker_client: DockerClient) -> str:
    """Builds the image through `docker_client`, and returns its ID."""
    return shared_images.build(
        context=_CONTEXT, tag=_TAG, no_cache=no_cache, docker_client=docker_client
    )
