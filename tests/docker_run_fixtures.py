import io
import subprocess
import tarfile
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

# The time for the start of a container and for the steps that do not wait
# for an event, which take a few seconds.
STARTUP_MARGIN_IN_SEC = 30


class ContainerRun(NamedTuple):
    result: subprocess.CompletedProcess
    read: Callable[[str], str]


def run_container(
    *,
    test,
    image_name: str,
    env: Mapping[str, str],
    files: Mapping[str, Mapping[str, str]],
    timeout_in_seconds: float,
    command: Sequence[str] = (),
) -> ContainerRun:
    container = f"normalbox-test-{uuid.uuid4().hex[:12]}"
    test.addCleanup(subprocess.run, ["docker", "rm", "-f", container], capture_output=True)
    options = [item for name, value in env.items() for item in ("-e", f"{name}={value}")]
    subprocess.run(
        ["docker", "create", "--name", container, *options, image_name, *command],
        capture_output=True,
        check=True,
    )
    # The files are copied, because the source of a bind mount can be on
    # another machine than the Docker daemon.
    with tempfile.TemporaryDirectory() as tmp:
        for index, (target_dir, texts) in enumerate(files.items()):
            source_dir = Path(tmp) / str(index)
            for relative_path, text in texts.items():
                source = source_dir / relative_path
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text(text)
                source.chmod(0o755)
            # The content of the directory is copied, because docker cp
            # cannot create the parents of a target.
            subprocess.run(
                ["docker", "cp", f"{source_dir}/.", f"{container}:{target_dir}"],
                capture_output=True,
                check=True,
            )
    result = subprocess.run(
        ["docker", "start", "-a", container],
        text=True,
        capture_output=True,
        timeout=timeout_in_seconds,
    )

    def read(path: str) -> str:
        archive = subprocess.run(
            ["docker", "cp", f"{container}:{path}", "-"], capture_output=True, check=True
        ).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            return tar.extractfile(Path(path).name).read().decode()

    return ContainerRun(result, read)
