import os
import subprocess
from pathlib import Path


def dev_user_dockerfile(*instructions: str) -> str:
    lines = ("FROM debian:trixie-slim", "ARG BASE_UID", 'RUN useradd -m -u "$BASE_UID" dev')
    return "\n".join((*lines, *instructions)) + "\n"


def build_dev_user_image(
    name: str, *, dockerfile: str, base_uid: int | None = None, context: Path | None = None
) -> None:
    uid = os.getuid() if base_uid is None else base_uid
    source = ["-"] if context is None else ["-f", "-", str(context)]
    subprocess.run(
        ["docker", "build", "-q", "-t", name, "--build-arg", f"BASE_UID={uid}", *source],
        input=dockerfile,
        text=True,
        capture_output=True,
        check=True,
    )
