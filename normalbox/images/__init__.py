import json
import os
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..features.base import ImageLayer
from ..guest_config import GuestConfig
from ..workspace import Workspace

LAYER_CONTEXT = Path(__file__).parent / "image"
BASE_TARGET = "base"
IMAGE_TARGET = "image"
_BAKE_FILE_NAME = "bake.json"
# A Dockerfile of a layer names the image below it by the build arg BASE.
# The bake file binds this name to the target of that image.
_IMAGE_BELOW_CONTEXT = "normalbox-image-below"


def image_name(ws: Workspace) -> str:
    return f"normalbox-{ws.name}"


def feature_target(index: int) -> str:
    return f"feature-{index}"


@dataclass(frozen=True, kw_only=True)
class BakeFile:
    path: Path
    context_dirs: tuple[Path, ...]


def _layer_target(*, context_dir: Path, build_args: dict[str, str], target_below: str) -> dict:
    return {
        "context": str(context_dir),
        "args": {**build_args, "BASE": _IMAGE_BELOW_CONTEXT},
        "contexts": {_IMAGE_BELOW_CONTEXT: f"target:{target_below}"},
    }


@contextmanager
def write_bake_file(
    *,
    ws: Workspace,
    config: GuestConfig,
    image_layers: Sequence[ImageLayer],
    dockerfile: Path,
    context_dir: Path,
) -> Iterator[BakeFile]:
    """Writes and gives the bake file that builds the image of the container of `ws`.

    The target BASE_TARGET builds `dockerfile` with `context_dir`. A target
    for each layer of `image_layers` follows in order, and each one builds on
    the target before it. The target IMAGE_TARGET is the last one. It builds
    the layer of the host tools, and it loads the result into Docker as the
    image of the container. The build of that layer requires that the Unix
    user that `config` names has the uid of the current process.

    The build must run inside the `with` block, because it reads the files
    of the layers from a temporary directory that the block removes.
    """
    # Not UID, because bash sets UID itself and ignores a value from the
    # environment.
    targets: dict[str, dict] = {
        BASE_TARGET: {
            "context": str(context_dir),
            "dockerfile": str(dockerfile),
            "args": {"HOST_UID": str(os.getuid()), "HOST_GID": str(os.getgid())},
        }
    }
    target_below = BASE_TARGET
    with tempfile.TemporaryDirectory() as build_dir_name:
        build_dir = Path(build_dir_name)
        for index, layer in enumerate(image_layers):
            target_name = feature_target(index)
            layer_context_dir = build_dir / target_name
            layer_context_dir.mkdir()
            layer.write_context(directory=layer_context_dir)
            targets[target_name] = _layer_target(
                context_dir=layer_context_dir,
                build_args={**layer.build_args(), "USER": config.user},
                target_below=target_below,
            )
            target_below = target_name
        targets[IMAGE_TARGET] = {
            **_layer_target(
                context_dir=LAYER_CONTEXT,
                build_args={"USER": config.user, "HOST_UID": str(os.getuid())},
                target_below=target_below,
            ),
            "tags": [image_name(ws)],
            "output": ["type=docker"],
        }
        path = build_dir / _BAKE_FILE_NAME
        path.write_text(json.dumps({"target": targets}))
        context_dirs = tuple(Path(definition["context"]) for definition in targets.values())
        yield BakeFile(path=path, context_dirs=context_dirs)
