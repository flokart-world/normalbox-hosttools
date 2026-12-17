"""Runs the builds of a workspace on a builder that only this workspace uses.

A program in the box can write the Dockerfile of the workspace. The
builder is a rootless BuildKit that runs in a container without privileges.
So a build is isolated from the network namespace and the images of the
daemon of Docker, and from the cache mounts of the builds of the other
workspaces. The network namespace of the container gets the egress limits
before the build.

Buildx, the client of BuildKit, runs in the same container. So its
requests start in the network namespace of the container. From the host,
it gets only the copy of the files of the build, and no environment
variable.
"""

import json
import sys
import tarfile
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from . import seccomp
from .commands import UNWRITABLE_CWD, capture_checked, feed_checked, pipe_checked, run_checked
from .container_runtime import CONTAINER_RUNTIME
from .errors import CommandError
from .images import IMAGE_TARGET, BakeFile, tagged_image_name
from .log import warn
from .workspace import Workspace

# The tag moves with each release of BuildKit.
_IMAGE = "moby/buildkit:rootless"
# The tag moves with each release of Buildx.
_BUILDX_IMAGE = "docker/buildx-bin:latest"
_BUILDX_FILE_NAME = "buildx"
# The section "Dockerfile" of README.md of Buildx v0.39.1 copies the program
# from this path of the image.
_BUILDX_PATH_IN_IMAGE = f"/{_BUILDX_FILE_NAME}"
# The section "Change UID/GID" of docs/rootless.md of BuildKit v0.35.1
# states that the image has this user and this group.
_BUILDKIT_USER_ID = 1000
_BUILDKIT_GROUP_ID = 1000
# docs/rootless.md of BuildKit v0.35.1 states that the image declares a
# volume at this path.
_STATE_DIR = "/home/user/.local/share/buildkit"
# docs/rootless.md of BuildKit v0.35.1 gives this address of the BuildKit
# of a user ID.
_BUILDKIT_ADDRESS = f"unix:///run/user/{_BUILDKIT_USER_ID}/buildkit/buildkitd.sock"
_BUILD_DIR = "/opt/normalbox"
_BUILD_DIR_IN_ARCHIVE = _BUILD_DIR.removeprefix("/")
_BUILD_DIR_MODE = 0o700
_BAKE_FILE_NAME = "bake.json"
_BUILDX_PATH_IN_BUILDER = f"{_BUILD_DIR}/{_BUILDX_FILE_NAME}"
_BUILDX_BUILDER_NAME = "normalbox"
_SECCOMP_PROFILE_FILE_NAME = "seccomp.json"
_METADATA_PATH = f"{_BUILD_DIR}/metadata.json"
# `ExporterImageDigestKey` in exporter/containerimage/exptypes/types.go of
# BuildKit v0.35.1
_DIGEST_KEY = "containerimage.digest"
_OUTPUT_TO_BUILDER = "type=image"
# With this destination, Buildx writes the tarball of the image to its
# standard output (`docker` under `--output` in
# docs/reference/buildx_build.md of Buildx v0.39.1).
_OUTPUT_TO_STDOUT = "type=docker,dest=-"
# The limit of a command that also runs when the user cannot interrupt
# normalbox.
# FIXME: Some commands that the user can always interrupt also have the
# limit. On a busy host, the limit can end such a command that would succeed.
_COMMAND_TIMEOUT_IN_SECONDS = 300


def _container_name(ws: Workspace) -> str:
    return f"{ws.project}-builder"


def _buildx_source_name(ws: Workspace) -> str:
    return f"{ws.project}-buildx-source"


def _state_volume_name(ws: Workspace) -> str:
    return ws.docker_volume_name("builder-state")


def _pull_and_read_id(image: str, *, environment: Mapping[str, str]) -> str:
    run_checked(["docker", "pull", image], env=environment)
    return capture_checked(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        env=environment,
        timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
    ).strip()


@dataclass(frozen=True, kw_only=True)
class BuilderImageSet:
    """The IDs of the images that a builder is made of.

    `buildkit_image` names an image of rootless BuildKit. `buildx_image`
    names an image that holds the program of Buildx at
    _BUILDX_PATH_IN_IMAGE.
    """

    buildkit_image: str
    buildx_image: str


def pull_builder_images(*, environment: Mapping[str, str]) -> BuilderImageSet:
    """Pulls the images of rootless BuildKit and of Buildx, and returns their IDs."""
    return BuilderImageSet(
        buildkit_image=_pull_and_read_id(_IMAGE, environment=environment),
        buildx_image=_pull_and_read_id(_BUILDX_IMAGE, environment=environment),
    )


def _build_run_command(
    ws: Workspace, *, buildkit_image: str, seccomp_profile: Path, apparmor_profile_name: str | None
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
        buildkit_image,
    ]


def _start(
    ws: Workspace,
    *,
    buildkit_image: str,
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
                buildkit_image=buildkit_image,
                seccomp_profile=seccomp_profile,
                apparmor_profile_name=apparmor_profile_name,
            ),
            env=environment,
            timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
        )


def _write_build_archive(bake_file: BakeFile, *, archive: IO[bytes]) -> None:
    """Writes a tar archive of the directory of the build to `archive`.

    The directory has the path _BUILD_DIR_IN_ARCHIVE. It holds the bake file, and
    the files of each directory of `bake_file.context_dirs` under the path of
    its key. Each entry belongs to the user of BuildKit and keeps its mode,
    because a COPY of the Dockerfile gives the mode of a file to the image.
    """

    def give_to_buildkit_user(entry: tarfile.TarInfo) -> tarfile.TarInfo:
        entry.uid, entry.gid = _BUILDKIT_USER_ID, _BUILDKIT_GROUP_ID
        entry.uname = entry.gname = ""
        return entry

    # The archive has no entry for the parent of the directory. So `docker cp`
    # creates the parent only when the image has none, and keeps the owner
    # and the mode of an existing parent (Docker Engine 29.10.1).
    build_dir = tarfile.TarInfo(_BUILD_DIR_IN_ARCHIVE)
    build_dir.type = tarfile.DIRTYPE
    build_dir.mode = _BUILD_DIR_MODE
    try:
        with tarfile.open(fileobj=archive, mode="w") as tar:
            tar.addfile(give_to_buildkit_user(build_dir))
            tar.add(
                bake_file.path,
                arcname=f"{_BUILD_DIR_IN_ARCHIVE}/{_BAKE_FILE_NAME}",
                filter=give_to_buildkit_user,
            )
            for path, directory in bake_file.context_dirs.items():
                tar.add(
                    directory,
                    arcname=f"{_BUILD_DIR_IN_ARCHIVE}/{path}",
                    filter=give_to_buildkit_user,
                )
    except (OSError, tarfile.TarError) as archive_error:
        raise CommandError(f"cannot read the files of the build: {archive_error}") from None


def _send_build_files(
    ws: Workspace, *, bake_file: BakeFile, environment: Mapping[str, str]
) -> None:
    """Puts the directory of the build of `bake_file` into the container of the builder of `ws`."""
    with tempfile.TemporaryFile() as archive:
        _write_build_archive(bake_file, archive=archive)
        archive.seek(0)
        feed_checked(
            [
                "docker",
                "cp",
                "-",
                f"{_container_name(ws)}:/",
            ],
            env=environment,
            input_file=archive,
        )


def _install_buildx(ws: Workspace, *, buildx_image: str, environment: Mapping[str, str]) -> None:
    """Copies the program of Buildx from `buildx_image` into the directory of the build.

    The directory must exist in the container of the builder of `ws`. The
    call leaves the container that gives the program, and remove_builder
    removes it.
    """
    source_container = _buildx_source_name(ws)
    # The command is a placeholder. `docker create` fails without one (Docker
    # Engine 29.10.1), because the image declares none (the stage
    # `binaries-unix` of the Dockerfile of Buildx v0.39.1).
    capture_checked(
        ["docker", "create", "--name", source_container, buildx_image, _BUILDX_PATH_IN_IMAGE],
        env=environment,
    )
    pipe_checked(
        source=["docker", "cp", f"{source_container}:{_BUILDX_PATH_IN_IMAGE}", "-"],
        sink=["docker", "cp", "-", f"{_container_name(ws)}:{_BUILD_DIR}"],
        env=environment,
    )


def _build_buildx_command(ws: Workspace, arguments: list[str], *, tty: bool = False) -> list[str]:
    """Returns the command that runs Buildx with `arguments` in the container of the builder.

    Buildx runs as the user of BuildKit in the directory of the build. With
    `tty`, Buildx writes to a terminal, and the command writes the standard
    output and the standard error of Buildx to its own standard output
    (Docker Engine 29.10.1).
    """
    return [
        "docker",
        "exec",
        # Buildx shows the progress in the form for a terminal only when it
        # writes to a terminal (`auto` under "Set type of progress output"
        # in docs/reference/buildx_build.md of Buildx v0.39.1).
        *(["--tty"] if tty else []),
        "--user",
        f"{_BUILDKIT_USER_ID}:{_BUILDKIT_GROUP_ID}",
        "--workdir",
        _BUILD_DIR,
        _container_name(ws),
        _BUILDX_PATH_IN_BUILDER,
        *arguments,
    ]


def _register(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    capture_checked(
        _build_buildx_command(
            ws,
            ["create", "--name", _BUILDX_BUILDER_NAME, "--driver", "remote", _BUILDKIT_ADDRESS],
        ),
        env=environment,
    )


def remove_builder(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    """Removes the containers of the builder of `ws`.

    The containers are the container of the builder and the container
    that gives the program of Buildx. Succeeds when no container exists.
    """
    capture_checked(
        ["docker", "rm", "--force", _container_name(ws), _buildx_source_name(ws)],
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


def _build_bake_arguments(options: list[str]) -> list[str]:
    """Returns the arguments with which Buildx builds the image with `options`."""
    return [
        "bake",
        "--builder",
        _BUILDX_BUILDER_NAME,
        "-f",
        _BAKE_FILE_NAME,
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


def _build_and_read_digest(ws: Workspace, *, environment: Mapping[str, str]) -> str:
    """Builds the image of `ws` without loading it, and returns the digest of its manifest."""
    arguments = _build_bake_arguments(
        [
            f"--set={IMAGE_TARGET}.output={_OUTPUT_TO_BUILDER}",
            f"--metadata-file={_METADATA_PATH}",
        ]
    )
    run_checked(
        _build_buildx_command(ws, arguments, tty=sys.stdout.isatty()),
        cwd=UNWRITABLE_CWD,
        env=environment,
    )
    metadata = capture_checked(
        ["docker", "exec", _container_name(ws), "cat", _METADATA_PATH],
        env=environment,
    )
    try:
        digest = json.loads(metadata)[IMAGE_TARGET][_DIGEST_KEY]
    except (ValueError, LookupError, TypeError) as metadata_error:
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


def _build_and_load(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    # The output for Docker is a tarball of the whole image. So the build
    # that has this output runs only for an image that Docker does not have.
    digest = _build_and_read_digest(ws, environment=environment)
    if _read_loaded_image_id(ws, environment=environment) == digest:
        return
    arguments = _build_bake_arguments([f"--set={IMAGE_TARGET}.output={_OUTPUT_TO_STDOUT}"])
    pipe_checked(
        source=_build_buildx_command(ws, arguments),
        sink=["docker", "load"],
        cwd=UNWRITABLE_CWD,
        env=environment,
    )


def build_image(
    ws: Workspace,
    *,
    builder_images: BuilderImageSet,
    apparmor_profile_name: str | None,
    bake_file: BakeFile,
    discard_state: bool,
    environment: Mapping[str, str],
    restrict_egress: Callable[[str], None],
) -> None:
    """Builds the image of the container of `ws` on the builder of `ws`.

    The builder is a container of the image of BuildKit of `builder_images`.
    Buildx runs in that container, and its program comes from the image
    of Buildx of `builder_images`. The build reads a copy of the files of
    `bake_file` that the call makes in the container. The call tries to
    remove the containers that it creates before it
    returns or raises. When the removal fails, a container can stay. The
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
    builder before Buildx runs. `restrict_egress` must limit the
    destinations of the network namespace of that container, or raise
    CommandError.

    `environment` is the environment of each command of Docker.
    """
    # A run that was killed during a build leaves the container, and the
    # container uses the state.
    remove_builder(ws, environment=environment)
    if discard_state:
        _discard_state(ws, environment=environment)
    try:
        _start(
            ws,
            buildkit_image=builder_images.buildkit_image,
            apparmor_profile_name=apparmor_profile_name,
            environment=environment,
        )
        restrict_egress(_container_name(ws))
        _send_build_files(ws, bake_file=bake_file, environment=environment)
        _install_buildx(ws, buildx_image=builder_images.buildx_image, environment=environment)
        _register(ws, environment=environment)
        _build_and_load(ws, environment=environment)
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
