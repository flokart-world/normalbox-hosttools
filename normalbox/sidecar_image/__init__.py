import tempfile
import threading
from pathlib import Path

from ..commands import run_checked

CONTEXT = Path(__file__).parent / "image"
TAG = "normalbox-sidecar"
_IMAGE_ID_FILE_NAME = "image-id"


def build_command(*, image_id_file: Path, no_cache: bool) -> list[str]:
    return [
        "docker",
        "build",
        # The tag of the base image moves with each release of Alpine Linux.
        "--pull",
        *(["--no-cache"] if no_cache else []),
        "--iidfile",
        str(image_id_file),
        "-t",
        TAG,
        str(CONTEXT),
    ]


def build(*, no_cache: bool) -> str:
    """Builds the image, and returns its ID.

    The ID names the image that this build made, even when another run
    builds the tag again later.
    """
    with tempfile.TemporaryDirectory() as id_dir:
        image_id_file = Path(id_dir) / _IMAGE_ID_FILE_NAME
        run_checked(build_command(image_id_file=image_id_file, no_cache=no_cache))
        return image_id_file.read_text()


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
