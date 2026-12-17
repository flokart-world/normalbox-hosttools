import threading
from pathlib import Path

from .. import shared_images
from ..docker_client import DockerClient

CONTEXT = Path(__file__).parent / "image"
TAG = "normalbox-sidecar"


def build(*, no_cache: bool, docker_client: DockerClient) -> str:
    """Builds the image through `docker_client`, and returns its ID."""
    return shared_images.build(
        context=CONTEXT, tag=TAG, no_cache=no_cache, docker_client=docker_client
    )


class LazySidecarImage:
    def __init__(self, *, no_cache: bool, docker_client: DockerClient) -> None:
        self._no_cache = no_cache
        self._docker_client = docker_client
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
                self._image_id = build(no_cache=self._no_cache, docker_client=self._docker_client)
            return self._image_id
