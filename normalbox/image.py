"""Names the images of a box, and gives the commands that build them.

The layer of the host tools is `image/` of this repository. It is built on
top of the layers of the features, which are built on top of the image that
the workspace defines.
"""

import os
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from . import HOSTTOOLS_ROOT, harness
from .config import Config
from .features.base import ImageLayer
from .features.vscode import find_vscode_configuration
from .releases import EditorRelease
from .workspace import Workspace

LAYER_CONTEXT = HOSTTOOLS_ROOT / "image"
COMMIT_VAR = "NORMALBOX_COMMIT"
HARNESS_ID_VAR = "NORMALBOX_HARNESS_ID"
IMAGE_ENV_NAMES = frozenset({COMMIT_VAR, HARNESS_ID_VAR})
HARNESS_CONTEXT = "harness"


def base_image_name(ws: Workspace) -> str:
    """Returns the name of the image that the workspace defines."""
    return f"normalbox-{ws.name}-base"


def image_name(ws: Workspace) -> str:
    """Returns the name of the image that the box runs."""
    return f"normalbox-{ws.name}"


def _build_command_prefix(name: str, build_args: dict[str, str], *, no_cache: bool) -> list[str]:
    command = ["docker", "build", *(["--no-cache"] if no_cache else []), "-t", name]
    for arg_name, value in build_args.items():
        command += ["--build-arg", f"{arg_name}={value}"]
    return command


def base_build_command(
    ws: Workspace, *, dockerfile: Path, context_dir: Path, no_cache: bool
) -> list[str]:
    """Returns the command that builds the base image of `ws` from `dockerfile`.

    The build gets the uid and the gid of the current process as the build
    args HOST_UID and HOST_GID, so that the Dockerfile can give its user the
    ids of the host user.
    """
    # Not UID, because bash sets UID itself and ignores a value from the
    # environment.
    build_args = {"HOST_UID": str(os.getuid()), "HOST_GID": str(os.getgid())}
    command = _build_command_prefix(base_image_name(ws), build_args, no_cache=no_cache)
    return [*command, "-f", str(dockerfile), str(context_dir)]


def feature_image_name(ws: Workspace, index: int) -> str:
    """Returns the name of the image of the layer at `index` among the layers of the features."""
    return f"normalbox-{ws.name}-feature-{index}"


@contextmanager
def layer_build_commands(
    ws: Workspace,
    config: Config,
    release: EditorRelease,
    *,
    image_layers: Sequence[ImageLayer],
    no_cache: bool,
) -> Iterator[list[list[str]]]:
    """Gives the commands that build the image of the container of `ws`, in order.

    The commands build each of `image_layers` in order, on the base image or
    on the layer before it, and then the layer of the host tools on the last
    one. The layer of the host tools contains the CLI of `release`, and
    requires that the user of `config` has the uid of the current process.
    The harness in that layer gives the settings of the configuration of
    vscode in the flavor of `ws` as defaults.

    The commands must run inside the `with` block, because they read the
    files of the builds from a temporary directory that the block removes.
    """
    configurations = ws.grant.flavor.configurations
    commands = []
    image_below = base_image_name(ws)
    with tempfile.TemporaryDirectory() as build_dir_name:
        build_dir = Path(build_dir_name)
        for index, layer in enumerate(image_layers):
            context_dir = build_dir / f"feature-{index}"
            context_dir.mkdir()
            layer.write_context(context_dir, configurations)
            layer_image = feature_image_name(ws, index)
            feature_build_args = {"BASE": image_below, "USER": config.user}
            commands.append(
                [
                    *_build_command_prefix(layer_image, feature_build_args, no_cache=no_cache),
                    str(context_dir),
                ]
            )
            image_below = layer_image
        hosttools_build_args = {
            "BASE": image_below,
            "USER": config.user,
            "HOST_UID": str(os.getuid()),
            "VSCODE_COMMIT": release.commit,
            "VSCODE_CLI_URL": release.cli_url,
            "VSCODE_CLI_SHA256": release.cli_sha256,
            "HARNESS_ID": harness.extension_id(),
        }
        harness_dir = build_dir / HARNESS_CONTEXT
        harness_dir.mkdir()
        harness.write_vsix(harness_dir, settings=find_vscode_configuration(configurations).settings)
        commands.append(
            [
                *_build_command_prefix(image_name(ws), hosttools_build_args, no_cache=no_cache),
                "--build-context",
                f"{HARNESS_CONTEXT}={harness_dir}",
                str(LAYER_CONTEXT),
            ]
        )
        yield commands
