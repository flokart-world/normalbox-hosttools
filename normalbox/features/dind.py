import contextlib
import os
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import MappingProxyType

from ..commands import UNWRITABLE_CWD, capture_checked
from ..configuration_scope import ConfigurationScope, check_no_configuration
from ..docker_client import DockerClient
from ..docker_names import feature_volume_name
from ..errors import CommandError
from ..log import say
from ..parsing import MappingReader, MissingKey, parse_command, parse_path, require
from ..realm import Realm
from ..terminal_text import quote_untrusted_path, quote_untrusted_text
from ..writable_bind_sources import check_open_writable_bind_source
from .base import (
    Cleanup,
    CleanupSpec,
    ContainerContribution,
    ContainerRecipe,
    EnvHandle,
    EnvReservation,
    FlavorScopedFeature,
    GlobalScopedFeature,
    NameEffect,
    RecipeSpec,
    UnscopedFeature,
    Worker,
    WorkspaceVolumeMount,
)

_NAME = "dind"
_TARGET = "/run/dind"
_DOCKER_HOST_VAR = "DOCKER_HOST"
_SOCKET_NAME = "docker.sock"
_READY_LINE = b"READY"
_RUN_ACTION = "run"
_STOP_ACTION = "stop"
_STOP_TIMEOUT_IN_SECONDS = 120
_VOLUME_NAME = "run"
_VOLUME_COMMAND_TIMEOUT_IN_SECONDS = 60


@dataclass(frozen=True)
class DindGlobalConfiguration:
    root: Path | MissingKey
    command: tuple[str, ...] | MissingKey


def _parse_global_configuration(value: object, *, context: str) -> DindGlobalConfiguration:
    with MappingReader(context=context, value=value) as reader:
        return DindGlobalConfiguration(
            root=reader.required_on_use(key="root", parse=parse_path),
            command=reader.required_on_use(key="command", parse=parse_command),
        )


def _find_dind_dir(*, configuration: DindGlobalConfiguration, workspace_name: str) -> Path:
    return require(configuration.root) / workspace_name


def _find_docker_volume_name(workspace_name: str) -> str:
    return feature_volume_name(
        workspace_name=workspace_name, feature_name=_NAME, volume_name=_VOLUME_NAME
    )


def _remove_volume(
    docker_volume_name: str, *, docker_client: DockerClient, timeout_in_seconds: float
) -> None:
    # With `--force`, the daemon reports no error for a volume that does
    # not exist. The reference of the command does not state this.
    #
    #   Moby docker-v29.4.2   daemon/volume/service/service.go
    #                           VolumesService.Remove
    #                             if IsNotExist(err) && cfg.PurgeOnError
    docker_client.capture(
        ["volume", "rm", "--force", "--", docker_volume_name],
        cwd=UNWRITABLE_CWD,
        timeout_in_seconds=timeout_in_seconds,
    )


def _recreate_volume_of_open_directory(
    docker_volume_name: str, *, directory_fd: int, docker_client: DockerClient
) -> None:
    """Removes a volume of this name, and creates the volume that mounts the open directory.

    The volume mounts the directory that `directory_fd` holds, and only
    while this process holds the descriptor.
    """
    # The reference of `docker volume create` states: "If you specify a
    # volume name already in use on the current driver, Docker assumes you
    # want to reuse the existing volume and doesn't return an error." A
    # volume that a killed supervisor left names a descriptor of a process
    # that ended, and the kernel can give the same PID to another process.
    _remove_volume(
        docker_volume_name,
        docker_client=docker_client,
        timeout_in_seconds=_VOLUME_COMMAND_TIMEOUT_IN_SECONDS,
    )
    # A bind mount of the container cannot have the file of /proc as its
    # source. runc mounts the source from the mount namespace of the
    # container, and the kernel refuses with EINVAL a source whose mount
    # belongs to another mount namespace. The daemon mounts the device of a
    # volume in its own mount namespace. symlink(7) states that a file of
    # /proc/<pid>/fd is a direct reference to the open file, and that it is
    # not resolved as a pathname. So the volume mounts the open directory
    # also after another user replaced its path.
    #
    #   runc v1.5.3           libcontainer/rootfs_linux.go
    #                           prepareRootfs, mountPropagate
    #   Linux v6.18           fs/proc/fd.c
    #                           proc_fd_link
    #                         fs/namespace.c
    #                           may_copy_tree, check_mnt
    #   Moby docker-v29.4.2   daemon/volume/local/local.go
    #                           localVolume.Mount, localVolume.Unmount
    device = f"/proc/{os.getpid()}/fd/{directory_fd}"
    docker_client.capture(
        [
            "volume",
            "create",
            "--driver=local",
            # "How mounting block devices works" of the page "Volumes" of the
            # documents of Docker states that the driver `local` "invokes
            # the Linux `mount` syscall and forwards the options you pass to
            # it unaltered", in the form `mount -t <type> <device> <target>
            # -o <o>`. "Bind mount operation" of mount(8) gives the type
            # `none` with the option `bind` as the form of a bind mount.
            "--opt=type=none",
            "--opt=o=bind",
            f"--opt=device={device}",
            "--",
            docker_volume_name,
        ],
        cwd=UNWRITABLE_CWD,
        timeout_in_seconds=_VOLUME_COMMAND_TIMEOUT_IN_SECONDS,
    )


class _CommandProcess:
    """The process of the action `run` of the command, with its pipes and its error output."""

    def __init__(self, command: list[str]) -> None:
        """Starts `command`. Raises CommandError when the command cannot start."""
        self.command_line = quote_untrusted_text(" ".join(command))
        with contextlib.ExitStack() as stack:
            error_file = stack.enter_context(tempfile.TemporaryFile())
            try:
                process = subprocess.Popen(
                    command,
                    cwd=UNWRITABLE_CWD,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=error_file,
                    # The command runs in a new session, so the terminal does
                    # not send it SIGINT or SIGHUP. Only the worker ends the
                    # command.
                    start_new_session=True,
                )
            except OSError as run_error:
                raise CommandError(
                    f"cannot run {quote_untrusted_path(command[0])}: {run_error}"
                ) from None
            # `end` closes the file.
            stack.pop_all()
        assert process.stdin is not None and process.stdout is not None
        self._process = process
        self._input = process.stdin
        self._output = process.stdout
        self._error_file = error_file
        self._end_has_begun = threading.Event()
        self._watcher: threading.Thread | None = None

    def _read_first_line(self) -> bytes | None:
        """Returns the first line that the command prints, or None when it prints no whole line.

        The wait has no time limit, because no limit tells a command that
        is slow from a command that never prints.
        """
        # Nothing reads the output after the line. A command that printed to
        # an open output would wait when the pipe is full.
        with self._output:
            line = self._output.readline()
        return line[:-1] if line.endswith(b"\n") else None

    def wait_until_ready(self) -> None:
        """Waits until the command prints the line `READY`, and closes its output.

        Raises CommandError when the command does not print the line.
        """
        line = self._read_first_line()
        if line == _READY_LINE:
            return
        expected = repr(_READY_LINE.decode())
        if line is None:
            raise CommandError(f"{self.command_line} ended its output before it printed {expected}")
        printed = quote_untrusted_text(line.decode(errors="replace"))
        raise CommandError(f"{self.command_line} printed {printed} in place of {expected}")

    def watch(self, report_return: Callable[[int], None]) -> None:
        """Gives the status to `report_return` when the command returns before its end begins."""

        def wait() -> None:
            # The thread leaves the status of the process unread, so that
            # `end` alone reads it and learns whether the command returned
            # before the end began.
            try:
                result = os.waitid(os.P_PID, self._process.pid, os.WEXITED | os.WNOWAIT)
            except ChildProcessError:
                # `end` read the status before the thread began to wait.
                return
            if not self._end_has_begun.is_set():
                exited = result.si_code == os.CLD_EXITED
                report_return(result.si_status if exited else -result.si_status)

        self._watcher = threading.Thread(target=wait, daemon=True)
        self._watcher.start()

    def end(self) -> None:
        """Closes the input of the command, and waits until the command returns.

        Raises CommandError in the following cases:

        - The command returned before the call, after `watch` began.
        - The command returns with a status other than 0.
        - The command does not return in the limit.
        """
        self._end_has_begun.set()
        # The return of a command that nothing watched is no failure,
        # because the workspace did not run yet.
        returned_while_watched = self._watcher is not None and self._process.poll() is not None
        with self._error_file:
            self._input.close()
            try:
                status = self._process.wait(timeout=_STOP_TIMEOUT_IN_SECONDS)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
                raise CommandError(
                    f"{self.command_line} did not return in {_STOP_TIMEOUT_IN_SECONDS} seconds"
                    " after the end of its input"
                ) from None
            finally:
                if self._watcher is not None:
                    self._watcher.join()
            self._error_file.seek(0)
            error_output = self._error_file.read().decode(errors="replace").strip()
        details = f": {quote_untrusted_text(error_output)}" if error_output else ""
        if returned_while_watched:
            raise CommandError(
                f"{self.command_line} returned with status {status} while the workspace ran"
                f"{details}"
            )
        if status != 0:
            raise CommandError(f"{self.command_line} failed with status {status}{details}")


class DindRun(Worker):
    """Runs the DinD of a workspace from the start of the worker to its stop.

    The worker holds the standard input of the action `run` of the command.
    The action stops the DinD when the input ends, so the DinD also stops
    when the process of the worker is killed.

    The worker opens the directory of the DinD without following a symbolic
    link, and creates the volume that mounts the open directory, so that the
    box mounts the directory that the worker checked. The worker holds the
    directory open until its stop, because the daemon mounts the volume each
    time the container starts.
    """

    def __init__(
        self,
        *,
        command: tuple[str, ...],
        workspace_name: str,
        dind_dir: Path,
        docker_client: DockerClient,
        warn: Callable[[str], None],
    ) -> None:
        self._command = [*command, _RUN_ACTION, workspace_name]
        self._workspace_name = workspace_name
        self._dind_dir = dind_dir
        self._docker_client = docker_client
        self._docker_volume_name = _find_docker_volume_name(workspace_name)
        self._warn = warn
        self._stop_stack = contextlib.ExitStack()

    def _warn_about_return(self, process: _CommandProcess, status: int) -> None:
        self._warn(
            f"workspace {self._workspace_name} has no DinD, because {process.command_line}"
            f" returned with status {status} while the workspace runs"
        )

    def _open_dind_dir(self) -> int:
        try:
            return os.open(self._dind_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as open_error:
            raise CommandError(
                f"cannot open the directory {quote_untrusted_path(self._dind_dir)} after the start"
                f" of the DinD of workspace {self._workspace_name}: {open_error.strerror}."
                f" The action `{_RUN_ACTION}` of the command must create it as a directory and"
                " not as a symbolic link, and the setting `root` of feature dind must name the"
                " directory that holds it."
            ) from None

    def _push_stop_step(self, step: Callable[[], None]) -> None:
        """Makes the stop of the worker run `step`, before the steps that were pushed earlier."""

        def stop(exc_type: object, earlier_error: BaseException | None, traceback: object) -> None:
            try:
                step()
            except (CommandError, OSError):
                # The stack raises the error of the last step that fails, and
                # the error of each earlier step becomes a warning. The end
                # of the command is the last step, so its error, which tells
                # whether the DinD has stopped, is never only a warning.
                if earlier_error is not None:
                    self._warn(str(earlier_error))
                raise

        self._stop_stack.push(stop)

    def __enter__(self) -> None:
        try:
            process = _CommandProcess(self._command)
            self._push_stop_step(process.end)
            # The wait can take minutes, for example when the host downloads
            # an image, so the user must see what the start waits for.
            say("waiting for the DinD")
            process.wait_until_ready()
            directory_fd = self._open_dind_dir()
            self._push_stop_step(partial(os.close, directory_fd))
            check_open_writable_bind_source(directory_fd)
            self._push_stop_step(
                partial(
                    _remove_volume,
                    self._docker_volume_name,
                    docker_client=self._docker_client,
                    timeout_in_seconds=_VOLUME_COMMAND_TIMEOUT_IN_SECONDS,
                )
            )
            _recreate_volume_of_open_directory(
                self._docker_volume_name,
                directory_fd=directory_fd,
                docker_client=self._docker_client,
            )
            say("the DinD is ready")
            # The worker reads the result of the command only at the stop of
            # the workspace, so it warns at once when the command returns
            # before the stop.
            process.watch(partial(self._warn_about_return, process))
        except BaseException:
            # The caller gets the error of the start, so the worker reports
            # each stop that failed as a warning.
            try:
                self._stop_stack.close()
            except (CommandError, OSError) as stop_error:
                self._warn(str(stop_error))
            raise

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self._stop_stack.close()


class DindCleanup(Cleanup):
    """Stops the DinD that a run left, with the action `stop` of the command."""

    def __init__(self, configuration: DindGlobalConfiguration) -> None:
        self._configuration = configuration

    def run(self, spec: CleanupSpec) -> None:
        volume_error = None
        try:
            # A supervisor that was killed leaves the volume of its worker.
            _remove_volume(
                _find_docker_volume_name(spec.workspace_name),
                docker_client=spec.docker_client,
                timeout_in_seconds=spec.timeout_in_seconds,
            )
        except CommandError as removal_error:
            # The stop of the DinD must also run when the volume remains,
            # for example because a container that uses it remains.
            volume_error = removal_error
        try:
            capture_checked(
                [*require(self._configuration.command), _STOP_ACTION, spec.workspace_name],
                cwd=UNWRITABLE_CWD,
                timeout_in_seconds=spec.timeout_in_seconds,
            )
        except CommandError as stop_error:
            if volume_error is None:
                raise
            raise CommandError(f"{stop_error}. Also: {volume_error}") from None
        if volume_error is not None:
            raise volume_error


class DindContainerRecipe(ContainerRecipe):
    def __init__(
        self, *, configuration: DindGlobalConfiguration, docker_host_handle: EnvHandle
    ) -> None:
        self._configuration = configuration
        self._docker_host_handle = docker_host_handle

    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        dind_dir = _find_dind_dir(
            configuration=self._configuration, workspace_name=spec.workspace_name
        )
        return ContainerContribution(
            env={self._docker_host_handle: f"unix://{_TARGET}/{_SOCKET_NAME}"},
            mounts=(WorkspaceVolumeMount(name=_VOLUME_NAME, target=_TARGET, external=True),),
            workers=(
                DindRun(
                    command=require(self._configuration.command),
                    workspace_name=spec.workspace_name,
                    dind_dir=dind_dir,
                    docker_client=spec.docker_client,
                    warn=spec.warn,
                ),
            ),
        )


@dataclass(frozen=True, kw_only=True)
class DindFlavorScopedFeature(FlavorScopedFeature):
    global_scoped_feature: "DindGlobalScopedFeature"

    def container_recipe(self) -> ContainerRecipe:
        return DindContainerRecipe(
            configuration=self.global_scoped_feature.configuration,
            docker_host_handle=self.global_scoped_feature.docker_host_handle,
        )


@dataclass(frozen=True, kw_only=True)
class DindGlobalScopedFeature(GlobalScopedFeature):
    configuration: DindGlobalConfiguration
    docker_host_handle: EnvHandle

    def cleanup(self) -> Cleanup:
        return DindCleanup(self.configuration)

    def paths_that_no_workspace_may_overlap(self) -> tuple[Path, ...]:
        root = self.configuration.root
        return () if isinstance(root, MissingKey) else (root,)

    def scope_to_flavor(self, *, config: object, context: str) -> DindFlavorScopedFeature:
        check_no_configuration(
            config, context=context, feature_name=_NAME, scope=ConfigurationScope.FLAVOR
        )
        return DindFlavorScopedFeature(global_scoped_feature=self)


class DindUnscopedFeature(UnscopedFeature):
    name = _NAME
    # The host tools start the DinD of each workspace that has the feature,
    # so only the host decides which workspace gets a DinD.
    name_effects_by_realm = MappingProxyType(
        {Realm.HOST: NameEffect.ENABLES, Realm.GUEST: NameEffect.REQUESTS}
    )

    def __init__(self, reservation: EnvReservation) -> None:
        self._docker_host_handle = reservation.reserve(_DOCKER_HOST_VAR)

    def scope_globally(self, *, config: object, context: str) -> DindGlobalScopedFeature:
        return DindGlobalScopedFeature(
            unscoped_feature=self,
            configuration=_parse_global_configuration(config, context=context),
            docker_host_handle=self._docker_host_handle,
        )
