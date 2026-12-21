import json
import os
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..features.base import ImageLayer
from ..guest_config import GuestConfig
from ..workspace import WORKSPACE_DIR_VAR, Workspace

LAYER_CONTEXT = Path(__file__).parent / "image"
BASE_TARGET = "base"
IMAGE_TARGET = "image"
_BAKE_FILE_NAME = "bake.json"
_IMAGE_TAG = "latest"
# A Dockerfile of a layer names the image below it by the build arg BASE.
# The bake file binds this name to the target of that image.
_IMAGE_BELOW_CONTEXT = "normalbox-image-below"


def image_name(ws: Workspace) -> str:
    return f"normalbox-workspace-{ws.name}"


def tagged_image_name(ws: Workspace) -> str:
    """Returns the name and the tag that the build gives the image of the container of `ws`."""
    return f"{image_name(ws)}:{_IMAGE_TAG}"


def feature_target(index: int) -> str:
    return f"feature-{index}"


@dataclass(frozen=True, kw_only=True)
class BakeFile:
    """A bake file, and the directories that its targets build.

    Each target names its build context by a path relative to the working
    directory of the build. `context_dirs` gives the directory of the host
    for each of these paths. So the build must run in a directory that has
    the files of each directory of `context_dirs` under the path of its key.
    """

    path: Path
    context_dirs: Mapping[str, Path]


def _layer_definition(*, build_args: dict[str, str], target_below: str) -> dict:
    return {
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

    The target BASE_TARGET builds `dockerfile` with `context_dir`, and
    `dockerfile` must be in `context_dir`. A target
    for each layer of `image_layers` follows in order, and each one builds on
    the target before it. The target IMAGE_TARGET is the last one. It builds
    the layer of the host tools, and it names the result as the image of
    the container. The file states no output, so the caller of the build
    states one. The build of that layer requires that the Unix
    user that `config` names has the uid of the current process.

    The build must run inside the `with` block, because it reads the files
    of the layers from a temporary directory that the block removes.
    """
    targets: dict[str, dict] = {}
    context_dirs: dict[str, Path] = {}

    def add_target(name: str, *, target_context_dir: Path, definition: dict) -> None:
        targets[name] = {"context": name, **definition}
        context_dirs[name] = target_context_dir

    add_target(
        BASE_TARGET,
        target_context_dir=context_dir,
        definition={
            # Bake joins a relative path of the Dockerfile to the path of
            # the build context (toBuildOpt() in bake/bake.go of Buildx
            # v0.39.1).
            "dockerfile": str(dockerfile.relative_to(context_dir)),
            "args": {
                "HOST_UID": str(os.getuid()),
                "HOST_GID": str(os.getgid()),
                WORKSPACE_DIR_VAR: ws.container_root,
            },
        },
    )
    target_below = BASE_TARGET
    with tempfile.TemporaryDirectory() as build_dir_name:
        build_dir = Path(build_dir_name)
        for index, layer in enumerate(image_layers):
            target_name = feature_target(index)
            layer_context_dir = build_dir / target_name
            layer_context_dir.mkdir()
            layer.write_context(directory=layer_context_dir)
            add_target(
                target_name,
                target_context_dir=layer_context_dir,
                definition=_layer_definition(
                    build_args={**layer.build_args(), "USER": config.user},
                    target_below=target_below,
                ),
            )
            target_below = target_name
        add_target(
            IMAGE_TARGET,
            target_context_dir=LAYER_CONTEXT,
            definition={
                **_layer_definition(
                    build_args={"USER": config.user, "HOST_UID": str(os.getuid())},
                    target_below=target_below,
                ),
                "tags": [tagged_image_name(ws)],
            },
        )
        path = build_dir / _BAKE_FILE_NAME
        path.write_text(json.dumps({"target": targets}))
        yield BakeFile(path=path, context_dirs=context_dirs)
