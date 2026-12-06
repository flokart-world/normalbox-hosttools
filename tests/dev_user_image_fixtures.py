"""Builds the images of the tests, whose user dev has the uid of the host user."""

import os
import subprocess


def dev_user_dockerfile(*instructions: str) -> str:
    """Returns a Dockerfile of an image whose user dev has the uid of the build arg BASE_UID.

    The lines of `instructions` follow the creation of the user.
    """
    lines = ("FROM debian:trixie-slim", "ARG BASE_UID", 'RUN useradd -m -u "$BASE_UID" dev')
    return "\n".join((*lines, *instructions)) + "\n"


def build_dev_user_image(name: str, *, dockerfile: str, base_uid: int | None = None) -> None:
    """Builds the image `name` from `dockerfile`.

    BASE_UID is `base_uid`, or the uid of the host user when `base_uid` is
    None.
    """
    uid = os.getuid() if base_uid is None else base_uid
    subprocess.run(
        ["docker", "build", "-q", "-t", name, "--build-arg", f"BASE_UID={uid}", "-"],
        input=dockerfile,
        text=True,
        capture_output=True,
        check=True,
    )
