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
from ..errors import CommandError
from ..log import say
from ..parsing import MappingReader, MissingKey, parse_command, parse_path, require
from ..realm import Realm
from ..terminal_text import quote_untrusted_path, quote_untrusted_text
from .base import (
    BindMount,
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
)

_NAME = "dind"
_TARGET = "/run/dind"
_DOCKER_HOST_VAR = "DOCKER_HOST"
_SOCKET_NAME = "docker.sock"
_READY_LINE = b"READY"
_RUN_ACTION = "run"
_STOP_ACTION = "stop"
_STOP_TIMEOUT_IN_SECONDS = 120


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
    """

    def __init__(
        self,
        *,
        command: tuple[str, ...],
        workspace_name: str,
        dind_dir: Path,
        warn: Callable[[str], None],
    ) -> None:
        self._command = [*command, _RUN_ACTION, workspace_name]
        self._workspace_name = workspace_name
        self._dind_dir = dind_dir
        self._warn = warn
        self._process: _CommandProcess | None = None

    def _warn_about_return(self, process: _CommandProcess, status: int) -> None:
        self._warn(
            f"workspace {self._workspace_name} has no DinD, because {process.command_line}"
            f" returned with status {status} while the workspace runs"
        )

    def __enter__(self) -> None:
        process = _CommandProcess(self._command)
        try:
            # The wait can take minutes, for example when the host downloads
            # an image, so the user must see what the start waits for.
            say("waiting for the DinD")
            process.wait_until_ready()
            if not self._dind_dir.is_dir():
                raise CommandError(
                    f"{quote_untrusted_path(self._dind_dir)} does not exist after the start of"
                    f" the DinD of workspace {self._workspace_name}. The action `{_RUN_ACTION}` of"
                    " the command must create the directory, and"
                    " the setting `root` of feature dind must name the directory that holds it."
                )
            say("the DinD is ready")
            # The worker reads the result of the command only at the stop of
            # the workspace, so it warns at once when the command returns
            # before the stop.
            process.watch(partial(self._warn_about_return, process))
            self._process = process
        except BaseException:
            try:
                process.end()
            except CommandError as end_error:
                # The caller gets the error of the start, so the
                # worker reports the end that failed as a warning.
                self._warn(str(end_error))
            raise

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        assert self._process is not None
        self._process.end()


class DindCleanup(Cleanup):
    """Stops the DinD that a run left, with the action `stop` of the command."""

    def __init__(self, configuration: DindGlobalConfiguration) -> None:
        self._configuration = configuration

    def run(self, spec: CleanupSpec) -> None:
        capture_checked(
            [*require(self._configuration.command), _STOP_ACTION, spec.workspace_name],
            cwd=UNWRITABLE_CWD,
            timeout_in_seconds=spec.timeout_in_seconds,
        )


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
            bind_mounts=(BindMount(source=dind_dir, target=_TARGET),),
            workers=(
                DindRun(
                    command=require(self._configuration.command),
                    workspace_name=spec.workspace_name,
                    dind_dir=dind_dir,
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
