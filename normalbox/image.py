"""Names the images of a box, and gives the commands that build them.

The layer is `image/` of this repository. It is built on top of the image
that the workspace defines.
"""

import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import HOSTTOOLS_ROOT, status_extension
from .config import Config
from .releases import EditorRelease
from .workspace import Workspace

LAYER_CONTEXT = HOSTTOOLS_ROOT / "image"
COMMIT_VAR = "NORMALBOX_COMMIT"
STATUS_EXTENSION_CONTEXT = "status-extension"


def base_image_name(ws: Workspace) -> str:
    """Returns the name of the image that the workspace defines."""
    return f"normalbox-{ws.name}-base"


def image_name(ws: Workspace) -> str:
    """Returns the name of the image that the box runs."""
    return f"normalbox-{ws.name}"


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
    command = ["docker", "build", *(["--no-cache"] if no_cache else []), "-t", base_image_name(ws)]
    for name, value in build_args.items():
        command += ["--build-arg", f"{name}={value}"]
    return [*command, "-f", str(dockerfile), str(context_dir)]


@contextmanager
def layer_build_command(
    ws: Workspace, config: Config, release: EditorRelease, *, no_cache: bool
) -> Iterator[list[str]]:
    """Gives the command that builds the image of the box from the base image of `ws`.

    The image contains the CLI of `release`, and requires that the user of
    `config` has the uid of the current process. The command must run inside
    the `with` block, because it reads the VSIX file from a temporary
    directory that the block removes.
    """
    build_args = {
        "BASE": base_image_name(ws),
        "USER": config.user,
        "HOST_UID": str(os.getuid()),
        "VSCODE_COMMIT": release.commit,
        "VSCODE_CLI_URL": release.cli_url,
        "VSCODE_CLI_SHA256": release.cli_sha256,
    }
    command = ["docker", "build", *(["--no-cache"] if no_cache else []), "-t", image_name(ws)]
    for name, value in build_args.items():
        command += ["--build-arg", f"{name}={value}"]
    with tempfile.TemporaryDirectory() as status_extension_dir:
        status_extension.write_vsix(Path(status_extension_dir))
        command += ["--build-context", f"{STATUS_EXTENSION_CONTEXT}={status_extension_dir}"]
        yield [*command, str(LAYER_CONTEXT)]
