"""Names the images of a box, and gives the commands that build them.

The layer of the host tools is `image/` of this repository. It is built on
top of the layers of the features, which are built on top of the image that
the workspace defines.
"""

import os
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

from . import HOSTTOOLS_ROOT
from .features.base import ImageLayer, LayerSpec
from .guest_config import GuestConfig
from .workspace import Workspace

LAYER_CONTEXT = HOSTTOOLS_ROOT / "image"


def base_image_name(ws: Workspace) -> str:
    """Returns the name of the image that the workspace defines."""
    return f"normalbox-{ws.name}-base"


def image_name(ws: Workspace) -> str:
    """Returns the name of the image that the box runs."""
    return f"normalbox-{ws.name}"


def _build_command_prefix(*, name: str, build_args: dict[str, str], no_cache: bool) -> list[str]:
    command = ["docker", "build", *(["--no-cache"] if no_cache else []), "-t", name]
    for arg_name, value in build_args.items():
        command += ["--build-arg", f"{arg_name}={value}"]
    return command


def base_build_command(
    *, ws: Workspace, dockerfile: Path, context_dir: Path, no_cache: bool
) -> list[str]:
    """Returns the command that builds the base image of `ws` from `dockerfile`.

    The build gets the uid and the gid of the current process as the build
    args HOST_UID and HOST_GID, so that the Dockerfile can give its user the
    ids of the host user.
    """
    # Not UID, because bash sets UID itself and ignores a value from the
    # environment.
    build_args = {"HOST_UID": str(os.getuid()), "HOST_GID": str(os.getgid())}
    command = _build_command_prefix(
        name=base_image_name(ws), build_args=build_args, no_cache=no_cache
    )
    return [*command, "-f", str(dockerfile), str(context_dir)]


def feature_image_name(*, ws: Workspace, index: int) -> str:
    """Returns the name of the image of the layer at `index` among the layers of the features."""
    return f"normalbox-{ws.name}-feature-{index}"


@contextmanager
def layer_build_commands(
    *,
    ws: Workspace,
    config: GuestConfig,
    global_configurations: Mapping[str, object],
    image_layers: Sequence[ImageLayer],
    no_cache: bool,
) -> Iterator[list[list[str]]]:
    """Gives the commands that build the image of the container of `ws`, in order.

    The commands build each of `image_layers` in order, on the base image or
    on the layer before it, and then the layer of the host tools on the last
    one. The layers get the configurations in the flavor of `ws` and
    `global_configurations`, the configurations in the global scope. The layer
    of the host tools requires that the user of `config` has the uid of the
    current process.

    The commands must run inside the `with` block, because they read the
    files of the builds from a temporary directory that the block removes.

    Raises CommandError when a layer cannot write its build context, or when
    the build args of a layer cannot be determined.
    """
    spec = LayerSpec(
        flavor_configurations=ws.grant.flavor.configurations,
        global_configurations=global_configurations,
    )
    commands = []
    image_below = base_image_name(ws)
    with tempfile.TemporaryDirectory() as build_dir_name:
        build_dir = Path(build_dir_name)
        for index, layer in enumerate(image_layers):
            context_dir = build_dir / f"feature-{index}"
            context_dir.mkdir()
            layer.write_context(directory=context_dir, spec=spec)
            build_args = {
                **layer.build_args(spec),
                "BASE": image_below,
                "USER": config.user,
            }
            layer_image = feature_image_name(ws=ws, index=index)
            commands.append(
                [
                    *_build_command_prefix(
                        name=layer_image, build_args=build_args, no_cache=no_cache
                    ),
                    str(context_dir),
                ]
            )
            image_below = layer_image
        hosttools_build_args = {
            "BASE": image_below,
            "USER": config.user,
            "HOST_UID": str(os.getuid()),
        }
        commands.append(
            [
                *_build_command_prefix(
                    name=image_name(ws), build_args=hosttools_build_args, no_cache=no_cache
                ),
                str(LAYER_CONTEXT),
            ]
        )
        yield commands
