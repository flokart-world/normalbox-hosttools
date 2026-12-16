"""Runs the builds of a workspace on a builder that only this workspace uses.

A program in the box can write the Dockerfile of the workspace. The
builder is a rootless BuildKit that runs in a container without privileges.
So a build is isolated from the network namespace and the images of the
daemon of Docker, and from the cache mounts of the builds of the other
workspaces. The network namespace of the container gets the egress limits
before the build.
"""

import json
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from . import seccomp
from .commands import UNWRITABLE_CWD, capture_checked, run_checked
from .container_runtime import CONTAINER_RUNTIME
from .errors import CommandError
from .images import IMAGE_TARGET, BakeFile, tagged_image_name
from .log import warn
from .workspace import Workspace

# The tag moves with each release of BuildKit.
_IMAGE = "moby/buildkit:rootless"
# docs/rootless.md of BuildKit v0.35.1 states that the image declares a
# volume at this path.
_STATE_DIR = "/home/user/.local/share/buildkit"
_SECCOMP_PROFILE_FILE_NAME = "seccomp.json"
_METADATA_FILE_NAME = "metadata.json"
# `ExporterImageDigestKey` in exporter/containerimage/exptypes/types.go of
# BuildKit v0.35.1
_DIGEST_KEY = "containerimage.digest"
_OUTPUT_TO_BUILDER = "type=image"
_OUTPUT_TO_DOCKER = "type=docker"
# The limit of each command that neither pulls nor builds.
_COMMAND_TIMEOUT_IN_SECONDS = 300


def _builder_name(ws: Workspace) -> str:
    return ws.project


def _container_name(ws: Workspace) -> str:
    return f"{ws.project}-builder"


def _state_volume_name(ws: Workspace) -> str:
    return ws.docker_volume_name("builder-state")


def pull_builder_image(*, environment: Mapping[str, str]) -> str:
    """Pulls the image of rootless BuildKit, and returns the ID of the pulled image."""
    run_checked(["docker", "pull", _IMAGE], env=environment)
    return capture_checked(
        ["docker", "image", "inspect", "--format", "{{.Id}}", _IMAGE],
        env=environment,
        timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
    ).strip()


def _build_run_command(
    ws: Workspace, *, builder_image: str, seccomp_profile: Path, apparmor_profile_name: str | None
) -> list[str]:
    return [
        "docker",
        "run",
        "--detach",
        "--name",
        _container_name(ws),
        "--runtime",
        CONTAINER_RUNTIME,
        "--security-opt",
        f"seccomp={seccomp_profile}",
        # "Containerized deployment" in docs/rootless.md of BuildKit v0.35.1
        # requires `apparmor=unconfined` for the mounts of the snapshots and
        # `systempaths=unconfined` for the /proc of each build step.
        "--security-opt",
        f"apparmor={'unconfined' if apparmor_profile_name is None else apparmor_profile_name}",
        "--security-opt",
        "systempaths=unconfined",
        "--cap-drop",
        "ALL",
        # newuidmap and newgidmap of the image write the ID maps of the user
        # namespace of BuildKit. A process that maps an ID other than its own
        # needs SETUID for the map of user IDs and SETGID for the map of group
        # IDs in the parent user namespace (user_namespaces(7)).
        "--cap-add",
        "SETUID",
        "--cap-add",
        "SETGID",
        "--volume",
        f"{_state_volume_name(ws)}:{_STATE_DIR}",
        builder_image,
    ]


def _start(
    ws: Workspace,
    *,
    builder_image: str,
    apparmor_profile_name: str | None,
    environment: Mapping[str, str],
) -> None:
    # The Docker client reads the profile during the command.
    with tempfile.TemporaryDirectory() as profile_dir:
        seccomp_profile = Path(profile_dir) / _SECCOMP_PROFILE_FILE_NAME
        seccomp_profile.write_text(json.dumps(seccomp.build_builder_profile()))
        capture_checked(
            _build_run_command(
                ws,
                builder_image=builder_image,
                seccomp_profile=seccomp_profile,
                apparmor_profile_name=apparmor_profile_name,
            ),
            env=environment,
            timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
        )


def _register(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    capture_checked(
        [
            "docker",
            "buildx",
            "create",
            "--name",
            _builder_name(ws),
            "--driver",
            "remote",
            f"docker-container://{_container_name(ws)}",
        ],
        env=environment,
        timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
    )


def remove_builder(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    """Removes the container of the builder of `ws`, and keeps the state of the builder.

    The state holds the cache of the builds. Succeeds when no container
    exists.
    """
    capture_checked(
        ["docker", "rm", "--force", _container_name(ws)],
        env=environment,
        timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
    )


def _discard_state(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    capture_checked(
        ["docker", "volume", "rm", "--force", _state_volume_name(ws)],
        env=environment,
        timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
    )


def _remove_after_failure(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    try:
        remove_builder(ws, environment=environment)
    except CommandError as removal_error:
        # The error of the build is the one that the user must see.
        warn(f"cannot remove the builder: {removal_error}")


def _show_output_of_exited_builder(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    """Shows the output of the container of the builder of `ws` when the container exited.

    Does nothing when the container runs or does not exist.
    """
    try:
        exited_container_id = capture_checked(
            [
                "docker",
                "ps",
                "--all",
                "--quiet",
                "--filter",
                # Without the anchors, the filter also finds each container
                # whose name contains this name.
                f"name=^{_container_name(ws)}$",
                "--filter",
                "status=exited",
            ],
            env=environment,
            timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
        )
        if not exited_container_id:
            return
        warn("the builder exited. Its output follows.")
        run_checked(
            ["docker", "logs", _container_name(ws)],
            env=environment,
            timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
        )
    except CommandError as output_error:
        # The error of the build is the one that the user must see.
        warn(f"cannot show the output of the builder: {output_error}")


def _build_bake_command(ws: Workspace, *, bake_file: BakeFile, options: list[str]) -> list[str]:
    return [
        "docker",
        "buildx",
        "bake",
        "--builder",
        _builder_name(ws),
        # Bake reads a file outside the working directory only with this
        # permission ("Allow extra privileged entitlement" in
        # docs/reference/buildx_bake.md of Buildx v0.39.1).
        *(f"--allow=fs.read={directory}" for directory in bake_file.context_dirs),
        "-f",
        str(bake_file.path),
        # Buildx adds a provenance attestation to an image by default
        # ("Creating attestations" in "Build attestations" of the Docker
        # documentation), and BuildKit stores an attestation as a manifest
        # of an image index (docs/attestations/attestation-storage.md of
        # BuildKit v0.35.1). The digest of the build must be the digest of
        # the manifest of the image, and not of an index.
        "--provenance=false",
        *options,
        IMAGE_TARGET,
    ]


def _build_digest_command(ws: Workspace, *, bake_file: BakeFile, metadata_file: Path) -> list[str]:
    return _build_bake_command(
        ws,
        bake_file=bake_file,
        options=[
            f"--set={IMAGE_TARGET}.output={_OUTPUT_TO_BUILDER}",
            f"--metadata-file={metadata_file}",
        ],
    )


def _build_load_command(ws: Workspace, *, bake_file: BakeFile) -> list[str]:
    return _build_bake_command(
        ws, bake_file=bake_file, options=[f"--set={IMAGE_TARGET}.output={_OUTPUT_TO_DOCKER}"]
    )


def _build_and_read_digest(
    ws: Workspace, *, bake_file: BakeFile, environment: Mapping[str, str]
) -> str:
    """Builds the image of `ws` without loading it, and returns the digest of its manifest."""
    with tempfile.TemporaryDirectory() as metadata_dir:
        metadata_file = Path(metadata_dir) / _METADATA_FILE_NAME
        run_checked(
            _build_digest_command(ws, bake_file=bake_file, metadata_file=metadata_file),
            cwd=UNWRITABLE_CWD,
            env=environment,
        )
        try:
            digest = json.loads(metadata_file.read_text())[IMAGE_TARGET][_DIGEST_KEY]
        except (OSError, ValueError, LookupError, TypeError) as metadata_error:
            raise CommandError(
                f"cannot read the digest of the built image: {metadata_error!r}"
            ) from None
    if not isinstance(digest, str) or not digest:
        raise CommandError(f"cannot read the digest of the built image: {digest!r} is no digest")
    return digest


def _read_loaded_image_id(ws: Workspace, *, environment: Mapping[str, str]) -> str:
    """Returns the ID of the image of `ws` in Docker, or an empty text when Docker has none."""
    return capture_checked(
        ["docker", "image", "ls", "--quiet", "--no-trunc", tagged_image_name(ws)],
        env=environment,
        timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
    ).strip()


def _build_and_load(ws: Workspace, *, bake_file: BakeFile, environment: Mapping[str, str]) -> None:
    # The output to Docker is a tarball of the whole image, which Buildx
    # loads into Docker (`docker` under `--output` in
    # docs/reference/buildx_build.md of Buildx v0.39.1). So the build that
    # has this output runs only for an image that Docker does not have.
    digest = _build_and_read_digest(ws, bake_file=bake_file, environment=environment)
    if _read_loaded_image_id(ws, environment=environment) == digest:
        return
    run_checked(
        _build_load_command(ws, bake_file=bake_file),
        cwd=UNWRITABLE_CWD,
        env=environment,
    )


def build_image(
    ws: Workspace,
    *,
    builder_image: str,
    apparmor_profile_name: str | None,
    bake_file: BakeFile,
    discard_state: bool,
    environment: Mapping[str, str],
    restrict_egress: Callable[[str], None],
) -> None:
    """Builds the image of the container of `ws` on the builder of `ws`.

    The builder is a container of `builder_image`, which must be an image
    of rootless BuildKit. The call tries to remove the container before it
    returns or raises. When the removal fails, the container can stay. The
    call then raises the error of the removal, or warns when it already
    raises another error. When a command fails and the container has
    exited, the call shows the output of the container before
    the removal. The state of the builder holds the layer cache
    and the cache mounts of the earlier builds. With `discard_state`, the
    build starts without that state.

    The container runs under the AppArmor profile of the host that
    `apparmor_profile_name` names. The profile must allow the mounts of
    BuildKit. With None, the container runs under no AppArmor profile.

    The call gives `restrict_egress` the name of the container of the
    builder before the build. `restrict_egress` must limit the destinations
    of the network namespace of that container, or raise CommandError.

    `environment` must have a configuration directory that records no
    builder.
    """
    # A run that was killed during a build leaves the container, and the
    # container uses the state.
    remove_builder(ws, environment=environment)
    if discard_state:
        _discard_state(ws, environment=environment)
    try:
        _start(
            ws,
            builder_image=builder_image,
            apparmor_profile_name=apparmor_profile_name,
            environment=environment,
        )
        restrict_egress(_container_name(ws))
        _register(ws, environment=environment)
        _build_and_load(ws, bake_file=bake_file, environment=environment)
    except BaseException as build_error:
        try:
            if isinstance(build_error, CommandError):
                # `docker rm` removes the output of the container. When the
                # container has exited, only that output states the reason.
                _show_output_of_exited_builder(ws, environment=environment)
        finally:
            _remove_after_failure(ws, environment=environment)
        raise
    remove_builder(ws, environment=environment)
