import contextlib
import ipaddress
import json
import os
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from . import (
    box_egress,
    browser,
    builder,
    builder_egress,
    egress_image,
    exit_statuses,
    image_labels,
    sidecar_containers,
    sidecar_image,
    user_scopes,
    workspace_lock,
    wsl_interop,
)
from .app_chrome_owner import AppChromeOwner
from .app_endpoint import AppEndpoint
from .app_gateway import AppGateway
from .build_environment import prepare_build_environment
from .callback_relay import BoxProcess, CallbackRelayRegistry
from .commands import (
    capture_checked,
    capture_compose,
    compose_project_has_containers_or_networks,
    run_compose,
)
from .compose import (
    APP_PORT,
    BOX_SERVICE,
    CREDENTIAL_PROXY_SERVICE,
    NETWORK_HOLDER_SERVICE,
    ProjectPlan,
    build_plan_draft,
    feature_runtime_root,
    remove_plan_files,
    write_plan,
)
from .daemon import STOP_SIGNALS, StartCompletion, start_daemon
from .errors import CommandError
from .event_conjunction import EventConjunction
from .feature_record import (
    feature_record_path,
    read_feature_record,
    remove_feature_record,
    write_feature_record,
)
from .features.base import (
    App,
    CleanupSpec,
    DependencySet,
    GlobalScopedFeature,
    ImageLayer,
)
from .files import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE, make_private_directory, write_atomically
from .forward import ForwardRegistry
from .guest_config import GuestConfig
from .images import write_bake_file
from .link_hook import start_url_opener
from .log import say, warn
from .nginx_release import select_nginx_image
from .public_addresses import IpAddress
from .supervisor import SupervisorContext
from .terminal_text import quote_untrusted_path
from .trust import Trust
from .workspace import NORMALBOX_DIR_NAME, Workspace
from .writable_bind_sources import check_writable_bind_source

_READY_TIMEOUT_IN_SECONDS = 600
_READY_POLL_INTERVAL_IN_SECONDS = 2
_STOP_SCRIPT_TIMEOUT_IN_SECONDS = 120
_SHORT_COMMAND_TIMEOUT_IN_SECONDS = 30
# Ctrl+C cannot interrupt the commands, so a command that hangs in the
# cleanup is ended by this deadline.
_CLEANUP_COMMAND_TIMEOUT_IN_SECONDS = 300
# The supervisor replies to a stop request after the cleanup, so this limit
# covers the steps of the stop. Each step has a limit, such as
# _CLEANUP_COMMAND_TIMEOUT_IN_SECONDS, but the number of the Chromes, of the
# forwards and of the relays changes the sum, so this limit leaves a margin.
STOP_REPLY_TIMEOUT_IN_SECONDS = 1200
_BOX_LOG_FILE_NAME = "box.log"
_SUPERVISOR_LOG_FILE_NAME = "supervisor.log"
_BOX_CHECK_INTERVAL_IN_SECONDS = 30
_BUILD_CONTEXT_PREFIX = ".context-"
_BUILD_DOCKER_CONFIG_PREFIX = ".docker-config-"
_DOCKERFILE_NAME = "Dockerfile"
_STOP_SCRIPT_NAME = "stop.sh"
# The wait covers the exit of the processes that remain in the scope after
# the lock is released, such as the supervisor itself. A process that stays
# longer is a leftover, and the error names the scope.
_SCOPE_REMOVAL_TIMEOUT_IN_SECONDS = 30


class _StopRequested(Exception):
    pass


def supervisor_log_path(ws: Workspace) -> Path:
    return ws.state_dir / _SUPERVISOR_LOG_FILE_NAME


def _scope_name(ws: Workspace) -> str:
    return f"{ws.project}.scope"


def wait_until_scope_is_gone(ws: Workspace) -> None:
    user_scopes.wait_until_scope_is_gone(
        name=_scope_name(ws), timeout_in_seconds=_SCOPE_REMOVAL_TIMEOUT_IN_SECONDS
    )


def _wait_for_or_stop_scope_of_earlier_run_locked(ws: Workspace) -> None:
    try:
        wait_until_scope_is_gone(ws)
    except user_scopes.ScopeRemainsError:
        scope_name = _scope_name(ws)
        # A run keeps the lock until its cleanup ends, and the caller holds
        # the lock. So what a run left comes from a run that ended without its
        # cleanup, such as a killed supervisor.
        say(
            f"A process of an earlier run of {ws.name} remains in {scope_name}. Stopping the scope."
        )
        user_scopes.stop_scope(scope_name)
        # stop_scope returns when the scope has stopped, and the user manager
        # removes the scope after that.
        wait_until_scope_is_gone(ws)


def _ignore_stop_signals() -> None:
    # The cleanup must finish even when the user presses Ctrl+C again or
    # closes the terminal.
    for sig in STOP_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)


def _install_signal_handlers() -> None:
    def handler(signum, frame):
        # A second signal before the cleanup would end the stop without the
        # cleanup.
        _ignore_stop_signals()
        raise _StopRequested()

    signal.signal(signal.SIGHUP, handler)
    signal.signal(signal.SIGTERM, handler)


@contextmanager
def _build_environment(ws: Workspace) -> Iterator[dict[str, str]]:
    make_private_directory(ws.runtime_dir)
    with tempfile.TemporaryDirectory(
        dir=ws.runtime_dir, prefix=_BUILD_DOCKER_CONFIG_PREFIX
    ) as docker_config_dir:
        yield prepare_build_environment(config_dir=Path(docker_config_dir))


def _build_images(
    *,
    ws: Workspace,
    config: GuestConfig,
    image_layers: Sequence[ImageLayer],
    rebuild: bool,
    egress_image_id: str,
    builder_apparmor_profile_name: str | None,
) -> None:
    # The Docker client follows a symbolic link in the path of the build
    # context and of the Dockerfile (Docker Buildx v0.39.1), and a program in
    # the box can make such a link at any time. The build therefore reads a
    # copy that only the Unix user of the host can write.
    make_private_directory(ws.runtime_dir)
    with tempfile.TemporaryDirectory(dir=ws.runtime_dir, prefix=_BUILD_CONTEXT_PREFIX) as name:
        context_dir = Path(name)
        ws.copy_normalbox_dir(context_dir)
        dockerfile = context_dir / _DOCKERFILE_NAME
        if not dockerfile.is_file():
            raise CommandError(
                f"{quote_untrusted_path(ws.root / NORMALBOX_DIR_NAME / _DOCKERFILE_NAME)}"
                " does not exist"
            )
        with (
            write_bake_file(
                ws=ws,
                config=config,
                image_layers=image_layers,
                dockerfile=dockerfile,
                context_dir=context_dir,
            ) as bake_file,
            _build_environment(ws) as environment,
        ):
            builder.build_image(
                ws,
                builder_image=builder.pull_builder_image(environment=environment),
                apparmor_profile_name=builder_apparmor_profile_name,
                bake_file=bake_file,
                discard_state=rebuild,
                environment=environment,
                restrict_egress=lambda container_name: builder_egress.restrict(
                    container=container_name,
                    image=egress_image_id,
                    timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS,
                ),
            )
    image_labels.permit_only_oci_labels(ws, timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS)


def _running_service_id(ws: Workspace, *, service: str) -> str | None:
    output = capture_compose(
        project=ws.project,
        args=["ps", "-q", "--status", "running", service],
        timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    return output.strip() or None


def _box_running(ws: Workspace) -> bool:
    return _running_service_id(ws, service=BOX_SERVICE) is not None


def _require_service_id(ws: Workspace, *, service: str, description: str) -> str:
    """Returns the ID of the running container of `service`.

    Raises CommandError that names the container as `description` when no
    such container runs.
    """
    container_id = _running_service_id(ws, service=service)
    if container_id is None:
        raise CommandError(f"{description} does not run")
    return container_id


def _require_box_id(ws: Workspace) -> str:
    return _require_service_id(ws, service=BOX_SERVICE, description="the box")


def _require_network_holder_id(ws: Workspace) -> str:
    return _require_service_id(ws, service=NETWORK_HOLDER_SERVICE, description="the network holder")


def _open_box_process(ws: Workspace) -> BoxProcess:
    return BoxProcess.open(
        _require_box_id(ws), timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS
    )


def _inspect_ip_address(container_id: str) -> IpAddress:
    """Returns the address of the container `container_id` in the network of the project."""
    networks_json = capture_checked(
        [
            "docker",
            "inspect",
            "--format",
            "{{json .NetworkSettings.Networks}}",
            "--",
            container_id,
        ],
        timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    try:
        networks = json.loads(networks_json)
        # The project has 1 network.
        (network,) = networks.values()
        return ipaddress.ip_address(network["IPAddress"])
    except (ValueError, KeyError):
        raise CommandError(
            f"Docker did not give 1 address of the container {container_id}:"
            f" {networks_json.strip()}"
        ) from None


def _start_containers(*, ws: Workspace, plan: ProjectPlan, egress_image_id: str) -> None:
    """Starts the containers of `plan`, with the egress limits in the namespace of the box."""
    compose_file = write_plan(plan, ws=ws)
    for source in plan.writable_bind_sources:
        check_writable_bind_source(source)
    up_arguments = ["-f", str(compose_file), "up", "-d", "--remove-orphans"]
    # The limits must be in the network namespace before the box starts, and
    # they name the address of the credential proxy.
    has_credential_proxy = plan.credential_proxy_config is not None
    services_before_box = [
        NETWORK_HOLDER_SERVICE,
        *([CREDENTIAL_PROXY_SERVICE] if has_credential_proxy else []),
    ]
    run_compose(project=ws.project, args=[*up_arguments, *services_before_box])
    allowed_addresses = []
    if has_credential_proxy:
        credential_proxy_id = _require_service_id(
            ws, service=CREDENTIAL_PROXY_SERVICE, description="the credential proxy"
        )
        allowed_addresses.append(_inspect_ip_address(credential_proxy_id))
    box_egress.restrict(
        container=_require_network_holder_id(ws),
        image=egress_image_id,
        allowed_addresses=allowed_addresses,
        timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    run_compose(project=ws.project, args=up_arguments)


# TODO: Write the output of the box to box.log while the box runs, because
# the cleanup removes the container and the output with it.
def _save_box_log(ws: Workspace) -> Path:
    log = capture_compose(
        project=ws.project,
        args=["logs", "--no-color", BOX_SERVICE],
        timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    path = ws.state_dir / _BOX_LOG_FILE_NAME
    try:
        make_private_directory(ws.state_dir)
        # The log holds whatever the box printed, which can include the
        # token.
        write_atomically(log, path=path, mode=PRIVATE_FILE_MODE)
    except OSError as write_error:
        raise CommandError(f"cannot write {quote_untrusted_path(path)}: {write_error}") from None
    return path


def _save_box_log_for_report(ws: Workspace) -> str:
    """Saves the log of the box, and returns a note.

    The note tells where the log is, or why the log cannot be saved.
    """
    # A stopped box is the reason for the error, and the cleanup after the
    # error removes the container and its log.
    try:
        return f"See its log in {quote_untrusted_path(_save_box_log(ws))}"
    except CommandError as save_error:
        return f"Its log cannot be saved: {save_error}"


def _build_stopped_box_error(log_note: str) -> CommandError:
    return CommandError(f"the container stopped. {log_note}")


def _start_gateway(
    *,
    ws: Workspace,
    endpoint: AppEndpoint,
    all_hooks_work: EventConjunction,
    warn: Callable[[str], None],
) -> AppGateway:
    """Returns the running app gateway of a run of `ws`.

    The gateway starts to relay a connection only while `all_hooks_work` is set.

    The containers of the run must have started. Raises CommandError when
    Docker gives no address of the network holder, or when the gateway cannot
    listen.
    """
    # The box listens in the network namespace of the network holder, so the
    # host reaches the app at the address of the network holder.
    holder_ip_address = _inspect_ip_address(_require_network_holder_id(ws))
    return AppGateway(
        endpoint=endpoint,
        box_app_socket_address=(str(holder_ip_address), APP_PORT),
        # A Chrome without a working link hook could show any site in the
        # profile.
        relay_condition=all_hooks_work,
        relay_error_explanation=browser.MISSING_LINK_HOOK_EXPLANATION,
        warn=warn,
    )


def _wait_ready(*, ws: Workspace, app: App, token: str, gateway: AppGateway) -> None:
    deadline = time.monotonic() + _READY_TIMEOUT_IN_SECONDS
    say("waiting for the app")
    while time.monotonic() < deadline:
        if app.responds(endpoint=gateway.endpoint, token=token):
            return
        if not _box_running(ws):
            raise _build_stopped_box_error(_save_box_log_for_report(ws))
        time.sleep(_READY_POLL_INTERVAL_IN_SECONDS)
    # A host on which the gateway does not reach the address of the box gives
    # the same result as a slow app, so the error tells the difference.
    connect_error = gateway.find_app_connect_error()
    gateway_note = "" if connect_error is None else f". The app gateway {connect_error}"
    raise CommandError(f"the app did not start in time{gateway_note}")


# The redirection puts the output of stop.sh in the log of the container,
# where the output of start.sh goes, and normalbox saves that log when the
# script fails. The process 1 of the container has the files of that log.
_STOP_SCRIPT_COMMAND = (
    'exec >/proc/1/fd/1 2>/proc/1/fd/2; if [ -f "$1" ]; then cd "$2" && bash "$1"; fi'
)


def _run_stop_script(ws: Workspace) -> None:
    # The script runs in the box, so it cannot run when the box has stopped.
    # The cleanup parts of the features after it run in any case.
    if not _box_running(ws):
        return
    stop_script = f"{ws.container_root}/{NORMALBOX_DIR_NAME}/{_STOP_SCRIPT_NAME}"
    args = [
        "exec",
        "-T",
        BOX_SERVICE,
        "bash",
        "-c",
        _STOP_SCRIPT_COMMAND,
        "bash",
        stop_script,
        ws.container_root,
    ]
    # The services that the workspace starts, such as the services on the DinD, are
    # defined by files that a program in the box can write. Those files are
    # used only inside the container, because the Compose client reads build
    # contexts on the machine that runs it.
    try:
        capture_compose(
            project=ws.project, args=args, timeout_in_seconds=_STOP_SCRIPT_TIMEOUT_IN_SECONDS
        )
    except CommandError as script_error:
        # The log of the box has the output of the script, and the cleanup
        # after the script removes the container and its log.
        try:
            log_note = f"The log of the box is in {quote_untrusted_path(_save_box_log(ws))}"
        except CommandError as save_error:
            log_note = f"The log of the box cannot be saved: {save_error}"
        raise CommandError(f"{script_error}. {log_note}") from None


def _remove_build_leftovers(ws: Workspace) -> None:
    # A run that is killed during the build leaves its copy of the build
    # context and the configuration directory of its builds.
    for context_dir in ws.runtime_dir.glob(f"{_BUILD_CONTEXT_PREFIX}*"):
        # The copy keeps the modes of the directories, and rmtree cannot
        # empty a directory without the write permission.
        for directory, _, _ in os.walk(context_dir):
            os.chmod(directory, PRIVATE_DIR_MODE)
        shutil.rmtree(context_dir)
    for docker_config_dir in ws.runtime_dir.glob(f"{_BUILD_DOCKER_CONFIG_PREFIX}*"):
        shutil.rmtree(docker_config_dir)


def _remove_builder(ws: Workspace) -> None:
    with _build_environment(ws) as environment:
        builder.remove_builder(ws, environment=environment)


def _run_cleanup_step(step: Callable[[], None], *, description: str) -> bool:
    """Runs `step`, and returns whether it succeeded.

    A failure becomes a warning, so that the later steps still run.
    """
    try:
        step()
    except (CommandError, OSError) as step_error:
        warn(f"cannot {description}: {step_error}")
        return False
    return True


def _remove_sidecars(ws: Workspace) -> None:
    sidecar_ids = sidecar_containers.find_sidecars(
        project=ws.project, timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS
    )
    sidecar_containers.remove_sidecars(
        sidecar_ids, timeout_in_seconds=_CLEANUP_COMMAND_TIMEOUT_IN_SECONDS
    )


def _remove_containers(ws: Workspace) -> None:
    # Compose warns when `down` finds nothing to remove (Docker Compose
    # v5.8.1). A cleanup after a failed start can find nothing, and the
    # warning there misleads the user who looks for the cause of the failure.
    try:
        has_containers_or_networks = compose_project_has_containers_or_networks(
            project=ws.project, timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS
        )
    except CommandError:
        # The check exists only to prevent the warning, so `down` runs also
        # when the check fails. `down` then reports the failure of Docker.
        has_containers_or_networks = True
    if has_containers_or_networks:
        run_compose(
            project=ws.project,
            args=["down", "--remove-orphans"],
            timeout_in_seconds=_CLEANUP_COMMAND_TIMEOUT_IN_SECONDS,
        )


def _remove_feature_runtime_root(ws: Workspace) -> None:
    with contextlib.suppress(FileNotFoundError):
        shutil.rmtree(feature_runtime_root(ws))


def _cleanup(ws: Workspace) -> bool:
    """Removes the files and the containers of a run, and returns whether every step succeeded.

    Does not run the cleanup parts of the features, and does not remove the
    record of the features.
    """
    say("cleaning up")
    # The files hold the tokens. They are removed first, so that a cleanup
    # that stops in a later step leaves no token.
    steps: list[tuple[str, Callable[[], None]]] = [
        ("remove the files of the run", lambda: remove_plan_files(ws)),
        ("remove the token", ws.remove_token),
        ("remove the launch page", lambda: browser.remove_launch_page(ws)),
        ("remove the leftovers of the builds", lambda: _remove_build_leftovers(ws)),
    ]
    steps.append((f"run {_STOP_SCRIPT_NAME}", lambda: _run_stop_script(ws)))
    # Compose does not manage the sidecars, and a supervisor that was killed
    # leaves them.
    steps.append(("remove the sidecars", lambda: _remove_sidecars(ws)))
    # A run that is killed during the build leaves the container of the
    # builder.
    steps.append(("remove the builder", lambda: _remove_builder(ws)))
    steps.append(("remove the containers", lambda: _remove_containers(ws)))
    # The step comes after the removal of the containers, because the box
    # can use a file of a worker until then.
    steps.append(
        ("remove the runtime directories of the features", lambda: _remove_feature_runtime_root(ws))
    )
    results = [_run_cleanup_step(step, description=description) for description, step in steps]
    return all(results)


def _run_cleanup_parts(ws: Workspace, *, features: Sequence[GlobalScopedFeature]) -> bool:
    """Runs the cleanup part of each of `features`, and returns whether every part succeeded."""
    cleanup_spec = CleanupSpec(
        workspace_name=ws.name,
        timeout_in_seconds=_CLEANUP_COMMAND_TIMEOUT_IN_SECONDS,
    )
    results = []
    for feature in features:
        cleanup = feature.cleanup()
        if cleanup is not None:
            results.append(
                _run_cleanup_step(
                    partial(cleanup.run, cleanup_spec),
                    description=f"clean up feature {feature.name}",
                )
            )
    return all(results)


def _remove_record(ws: Workspace) -> bool:
    """Removes the record of the features of the run of `ws`, and returns whether it succeeded.

    The caller must call it only after every other step of the cleanup
    succeeded.
    """
    return _run_cleanup_step(
        lambda: remove_feature_record(ws), description="remove the record of the features"
    )


def _down_locked(ws: Workspace, *, trust: Trust) -> int:
    _ignore_stop_signals()
    try:
        feature_names = read_feature_record(ws)
    except CommandError as record_error:
        warn(
            f"{record_error}. Cleaning up without the parts of the features. Remove"
            f" {quote_untrusted_path(feature_record_path(ws))} after you stop the parts of the"
            " features."
        )
        # The parts of the features were not removed, so the cleanup is not
        # complete, and the record stays for the user to check.
        _cleanup(ws)
        return exit_statuses.FAILURE
    # A custom feature can be removed from the host after the run. The other
    # features are still cleaned up, but the record stays, because what the
    # removed feature left is not stopped.
    global_scoped_feature_registry = trust.global_scoped_feature_registry
    unknown_names = sorted(
        name for name in feature_names if name not in global_scoped_feature_registry
    )
    if unknown_names:
        warn(
            "the host tools do not have the features that the run used: "
            + ", ".join(unknown_names)
            + f". Remove {quote_untrusted_path(feature_record_path(ws))} after you stop what they"
            " left."
        )
    known_features = tuple(
        global_scoped_feature_registry[name] for name in sorted(feature_names - set(unknown_names))
    )
    cleaned = _cleanup(ws)
    parts_succeeded = _run_cleanup_parts(ws, features=known_features)
    all_steps_succeeded = cleaned and parts_succeeded and not unknown_names and _remove_record(ws)
    return exit_statuses.SUCCESS if all_steps_succeeded else exit_statuses.FAILURE


def find_leftover(ws: Workspace) -> str | None:
    """Returns what a run of `ws` left, or None when it left nothing.

    When the containers cannot be listed, the result says so, because they
    may remain.
    """
    try:
        containers = capture_compose(
            project=ws.project,
            args=["ps", "-a", "-q"],
            timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS,
        )
    except CommandError as list_error:
        return f"the containers cannot be listed: {list_error}"
    try:
        sidecars = sidecar_containers.find_sidecars(
            project=ws.project, timeout_in_seconds=_SHORT_COMMAND_TIMEOUT_IN_SECONDS
        )
    except CommandError as list_error:
        return f"the sidecars cannot be listed: {list_error}"
    # The cleanup removes the files of the run first, the containers next and
    # the record of the features last. A cleanup that stopped therefore
    # leaves containers. A run that was killed before the containers started
    # leaves the token. A cleanup with a step that failed leaves the record.
    if containers.strip():
        return "a run left containers"
    if sidecars:
        return "a run left sidecars"
    if ws.token_path.exists():
        return "a run left files"
    if feature_record_path(ws).exists():
        return "a cleanup of a run did not finish"
    return None


def _clean_up_found_leftover_locked(leftover: str, *, ws: Workspace, trust: Trust) -> int:
    # Each step of the cleanup runs even when Docker fails, so the files are
    # removed also when the containers cannot be listed.
    say(f"{ws.name} is not running, but {leftover}")
    warn(browser.build_orphan_window_warning(ws.name))
    return _down_locked(ws, trust=trust)


def _ignore_link(url: str) -> None:
    pass


def _request_own_stop() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


def _watch_box(*, ws: Workspace, report_warning: Callable[[str], None]) -> None:
    reported: set[str] = set()
    while True:
        time.sleep(_BOX_CHECK_INTERVAL_IN_SECONDS)
        try:
            problem = None if _box_running(ws) else f"the box of {ws.name} has stopped"
        except CommandError as check_error:
            problem = f"cannot check the box of {ws.name}: {check_error}"
        # The status shows the count of the warnings, which a repeated
        # warning would inflate.
        if problem is not None and problem not in reported:
            reported.add(problem)
            report_warning(problem)


@dataclass(frozen=True, kw_only=True)
class StartSpec:
    ws: Workspace
    trust: Trust
    config: GuestConfig
    workspace_dependency_set: DependencySet
    gateway_port: int
    rebuild: bool

    @property
    def app(self) -> App:
        app = self.trust.global_scoped_feature_registry.find_app(self.ws.grant.flavor.app_name)
        # The parser of the flavor accepts only the name of a feature with an app.
        assert app is not None
        return app


def _run_supervisor(*, spec: StartSpec, completion: StartCompletion) -> int:
    ws, trust, config, app = spec.ws, spec.trust, spec.config, spec.app
    endpoint = ws.app_endpoint(gateway_port=spec.gateway_port)
    _install_signal_handlers()
    context: SupervisorContext | None = None
    relay_registry: CallbackRelayRegistry | None = None
    forward_registry: ForwardRegistry | None = None
    gateway: AppGateway | None = None
    running_workers = contextlib.ExitStack()
    ready = False
    try:
        context = SupervisorContext(
            ws=ws,
            gateway_port=endpoint.gateway_port,
            request_stop=_request_own_stop,
            print_warning=warn,
        )
        token = ws.issue_token()
        draft = build_plan_draft(
            ws=ws,
            config=config,
            workspace_dependency_set=spec.workspace_dependency_set,
            app=app,
            trust=trust,
            warn=context.warn,
        )
        egress_image_id = egress_image.build(no_cache=spec.rebuild)
        plan = draft.finish(
            select_nginx_image=select_nginx_image, network_holder_image_id=egress_image_id
        )
        for warning in plan.warnings:
            warn(warning)
        _build_images(
            ws=ws,
            config=config,
            image_layers=spec.workspace_dependency_set.image_layers,
            rebuild=spec.rebuild,
            egress_image_id=egress_image_id,
            builder_apparmor_profile_name=trust.builder_apparmor_profile_name,
        )
        lazy_sidecar_image = sidecar_image.LazySidecarImage(no_cache=spec.rebuild)
        # The image must be on the host before a callback arrives. The forwards
        # build it when the user first creates a forward.
        sidecar_image_id = lazy_sidecar_image.get_id() if ws.grant.callback_origins else None
        write_feature_record(ws=ws, names=spec.workspace_dependency_set.feature_names)
        make_private_directory(feature_runtime_root(ws))
        for directory in plan.feature_runtime_dirs:
            make_private_directory(directory)
        for worker in plan.workers:
            running_workers.enter_context(worker)
        if browser.is_wsl():
            # The window of the app must stay open after the terminal of
            # the start closes. The search of Chrome also starts programs of
            # Windows.
            wsl_interop.start_interop_keeper()
            launcher = browser.prepare_wsl_launcher(
                ws,
                endpoint=endpoint,
                check_profile_root=trust.check_that_each_workspace_is_apart_from,
            )
        else:
            launcher = browser.prepare_native_launcher(ws, endpoint=endpoint)
        _start_containers(ws=ws, plan=plan, egress_image_id=egress_image_id)
        all_hooks_work = EventConjunction()
        gateway = _start_gateway(
            ws=ws, endpoint=endpoint, all_hooks_work=all_hooks_work, warn=context.warn
        )
        _wait_ready(ws=ws, app=app, token=token, gateway=gateway)
        forward_registry = ForwardRegistry(
            project=ws.project,
            find_box_id=lambda: _require_box_id(ws),
            provide_image=lazy_sidecar_image.get_id,
            warn=context.warn,
        )
        before_open = _ignore_link
        if sidecar_image_id is not None:
            relay_registry = CallbackRelayRegistry(
                origins=ws.grant.callback_origins,
                image=sidecar_image_id,
                project=ws.project,
                open_box=lambda: _open_box_process(ws),
                warn=context.warn,
            )
            before_open = relay_registry.start_relay_for
        browser.set_up_profile(launcher=launcher, app=app, token=token)

        context.enter_running(
            app_chrome_owner=AppChromeOwner(
                browser.ChromeWithLinkHookStarter(
                    launcher=launcher,
                    app=app,
                    all_hooks_work=all_hooks_work,
                    open_url_in_default_browser=start_url_opener(
                        before_open=before_open, warn=context.warn
                    ),
                    warn=context.warn,
                )
            ),
            forward_registry=forward_registry,
        )
        completion.move_output_and_report_ready()
        ready = True
        say(f"{ws.name} is ready. Its app gateway is {endpoint.gateway_url}")
        _watch_box(ws=ws, report_warning=context.warn)
    except (_StopRequested, KeyboardInterrupt):
        say("stopping", file=sys.stderr)
    finally:
        _ignore_stop_signals()

        def close_connections_and_clean_up() -> bool:
            # The forwards and the relays close before the cleanup, because
            # the cleanup removes only the sidecars that exist when it lists
            # them. While they are open, a change of the forwards starts a
            # sidecar for each forward that it creates, and a relay starts a
            # sidecar for each connection.
            forwards_closed = forward_registry is None or _run_cleanup_step(
                forward_registry.close, description="close the forwards"
            )
            relays_closed = relay_registry is None or _run_cleanup_step(
                relay_registry.close, description="close the relays of the callbacks"
            )
            gateway_closed = gateway is None or _run_cleanup_step(
                gateway.close, description="close the app gateway"
            )
            cleaned = _cleanup(ws)
            # The workers stop after the cleanup, because the cleanup runs the
            # stop script in the box, and the script can use them.
            workers_stopped = _run_cleanup_step(
                running_workers.close, description="stop the workers of the features"
            )
            parts_succeeded = _run_cleanup_parts(
                ws, features=spec.workspace_dependency_set.global_scoped_features
            )
            return (
                cleaned
                and forwards_closed
                and relays_closed
                and gateway_closed
                and workers_stopped
                and parts_succeeded
                and _remove_record(ws)
            )

        all_steps_succeeded = (
            close_connections_and_clean_up()
            if context is None
            else context.stop(close_connections_and_clean_up)
        )
    if not all_steps_succeeded:
        return exit_statuses.FAILURE
    # A start that a stop request ended did not start the workspace.
    return exit_statuses.SUCCESS if ready else exit_statuses.INTERRUPTED


def _start_locked(spec: StartSpec) -> int:
    ws = spec.ws

    def serve(completion: StartCompletion) -> int:
        try:
            return _run_supervisor(spec=spec, completion=completion)
        except CommandError as error:
            say(str(error), file=sys.stderr)
            return exit_statuses.FAILURE

    # The name of the scope stays taken until the user manager has removed
    # the scope of an earlier run.
    _wait_for_or_stop_scope_of_earlier_run_locked(ws)
    # For the reason in _wait_for_or_stop_scope_of_earlier_run_locked, what a run left
    # comes from a run that ended without its cleanup. A container that it
    # left would keep the configuration of that run, because
    # `docker compose up` recreates the containers of a service only when the
    # configuration or the image of the service changed
    # (https://docs.docker.com/reference/cli/docker/compose/up/). The credential
    # proxy gets its token from a file, so its configuration does not change.
    leftover = find_leftover(ws)
    if leftover is not None:
        cleanup_status = _clean_up_found_leftover_locked(leftover, ws=ws, trust=spec.trust)
        if cleanup_status != exit_statuses.SUCCESS:
            return cleanup_status
    user_scopes.enter_scope(_scope_name(ws))
    child_exit_status = start_daemon(
        serve=serve, log_path=supervisor_log_path(ws), failure_status=exit_statuses.FAILURE
    )
    if child_exit_status is not None:
        return child_exit_status
    say(f"{ws.name} is ready. Open a window with `normalbox open`.")
    say(f"The log of the supervisor is in {quote_untrusted_path(supervisor_log_path(ws))}")
    return exit_statuses.SUCCESS


def start(*, spec: StartSpec, if_lock_taken_by_other: Callable[[], int]) -> int:
    """Runs the supervisor of `spec.ws` in a child process, and returns the exit status.

    Moves this process into the scope of the run in the systemd user
    manager before the fork, so that the supervisor runs in that scope.
    Calls `if_lock_taken_by_other` in place of the start when another process
    holds the lock of `spec.ws`, and returns the status that it returns.
    Otherwise the function first cleans up what an earlier run left, as
    stop does, and returns the status of that cleanup when it fails. The
    cleanup stops the scope of the earlier run when a process remains in it.
    The child keeps the lock until it exits, which is after its cleanup.
    Returns when the workspace is ready, or when the child exits before
    that.
    """
    return workspace_lock.run_as_owner(
        lambda: _start_locked(spec), ws=spec.ws, if_lock_taken_by_other=if_lock_taken_by_other
    )


def _clean_up_leftover_locked(*, ws: Workspace, trust: Trust) -> int:
    _wait_for_or_stop_scope_of_earlier_run_locked(ws)
    leftover = find_leftover(ws)
    if leftover is None:
        say(f"{ws.name} is not running")
        return exit_statuses.SUCCESS
    return _clean_up_found_leftover_locked(leftover, ws=ws, trust=trust)


def clean_up_leftover(
    *,
    ws: Workspace,
    trust: Trust,
    if_lock_taken_by_other: Callable[[], int],
) -> int:
    """Cleans up what a run of `ws` left, and returns the exit status.

    The cleanup removes the parts of the features that the run recorded,
    with the cleanup parts of these features in the global scope of `trust`.
    Stops the scope of the run when a process remains in it. Calls
    `if_lock_taken_by_other` in place of the cleanup when another process
    holds the lock of `ws`, and returns the status that it returns.
    """
    return workspace_lock.run_as_owner(
        lambda: _clean_up_leftover_locked(ws=ws, trust=trust),
        ws=ws,
        if_lock_taken_by_other=if_lock_taken_by_other,
    )
