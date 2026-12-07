"""Builds the images of the tests, whose Unix user dev has the uid of the Unix user of the host."""

import os
import subprocess
from pathlib import Path


def dev_user_dockerfile(*instructions: str) -> str:
    """Returns a Dockerfile of an image whose user dev has the uid of the build arg BASE_UID.

    The lines of `instructions` follow the creation of the Unix user.
    """
    lines = ("FROM debian:trixie-slim", "ARG BASE_UID", 'RUN useradd -m -u "$BASE_UID" dev')
    return "\n".join((*lines, *instructions)) + "\n"


def build_dev_user_image(
    name: str, *, dockerfile: str, base_uid: int | None = None, context: Path | None = None
) -> None:
    """Builds the image `name` from `dockerfile`.

    BASE_UID is `base_uid`, or the uid of the Unix user of the host when
    `base_uid` is None. The build has the files of the directory `context`,
    or no file when `context` is None.
    """
    uid = os.getuid() if base_uid is None else base_uid
    source = ["-"] if context is None else ["-f", "-", str(context)]
    subprocess.run(
        ["docker", "build", "-q", "-t", name, "--build-arg", f"BASE_UID={uid}", *source],
        input=dockerfile,
        text=True,
        capture_output=True,
        check=True,
    )
