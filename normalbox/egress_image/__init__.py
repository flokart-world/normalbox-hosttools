"""The image of the network holder and of the containers that load the egress limits.

The image has nft in its path.
"""

from pathlib import Path

from .. import shared_images

_CONTEXT = Path(__file__).parent / "image"
_TAG = "normalbox-egress"


def build(*, no_cache: bool) -> str:
    """Builds the image, and returns its ID."""
    return shared_images.build(context=_CONTEXT, tag=_TAG, no_cache=no_cache)
