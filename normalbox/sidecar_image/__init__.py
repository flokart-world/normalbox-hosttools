import threading
from pathlib import Path

from .. import shared_images

CONTEXT = Path(__file__).parent / "image"
TAG = "normalbox-sidecar"


def build(*, no_cache: bool) -> str:
    """Builds the image, and returns its ID."""
    return shared_images.build(context=CONTEXT, tag=TAG, no_cache=no_cache)


class LazySidecarImage:
    def __init__(self, *, no_cache: bool) -> None:
        self._no_cache = no_cache
        self._lock = threading.Lock()
        self._image_id: str | None = None

    def get_id(self) -> str:
        """Returns the ID of the image.

        Builds the image when no build has succeeded in the run, so a call
        after a failed build builds again. A call waits until the build of
        another thread ends.
        """
        with self._lock:
            if self._image_id is None:
                self._image_id = build(no_cache=self._no_cache)
            return self._image_id
