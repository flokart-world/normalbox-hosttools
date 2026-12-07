"""Moves this process into a scope of systemd, stops a scope, and waits until a scope is gone.

The user manager stops the units of the user when the last session of the
user ends, and a scope is such a unit. A process in a logind session stays
in the cgroup of the session after setsid, because a child process
inherits the cgroup of its parent (cgroups(7)). With KillUserProcesses=no,
which is the default of logind, systemd does not stop such a process when
the session ends.

The move goes through `busctl --user`, so it needs the session bus of the
user. `systemd-run --user --scope` cannot move this process, because it
runs a command of its own in the scope and returns only when that command
finishes (systemd-run(1)).
"""

import os
import time
from pathlib import Path

from .commands import capture_checked
from .errors import CommandError

_USER_MANAGER_CALL_TIMEOUT_IN_SECONDS = 30
_MOVE_TIMEOUT_IN_SECONDS = 10
_MOVE_POLL_INTERVAL_IN_SECONDS = 0.01
_REMOVAL_POLL_INTERVAL_IN_SECONDS = 0.2
_OWN_CGROUP_PATH = Path("/proc/self/cgroup")
# The entry of the unified hierarchy of cgroup v2 has hierarchy ID 0 and no
# controllers (cgroups(7)).
_UNIFIED_HIERARCHY_PREFIX = "0::"


def _own_cgroup() -> str | None:
    """Returns the cgroup of this process in the unified hierarchy.

    Returns None when the system has no unified hierarchy.
    """
    for line in _OWN_CGROUP_PATH.read_text().splitlines():
        if line.startswith(_UNIFIED_HIERARCHY_PREFIX):
            return line.removeprefix(_UNIFIED_HIERARCHY_PREFIX)
    return None


def _status_hint(name: str) -> str:
    return f"See `systemctl --user status {name}`"


def _scope_exists(name: str) -> bool:
    """Returns whether the user manager has loaded the unit `name`.

    Raises CommandError when systemctl fails.
    """
    output = capture_checked(
        ["systemctl", "--user", "show", "--property=LoadState", "--value", name],
        timeout_in_seconds=_USER_MANAGER_CALL_TIMEOUT_IN_SECONDS,
    )
    # systemctl show of systemd v257 gave not-found, and exited with 0, for a
    # unit that the user manager did not have.
    return output.strip() != "not-found"


def _start_scope(name: str) -> None:
    """Asks the user manager to start the scope `name` with this process in it.

    Raises CommandError when busctl fails.
    """
    # busctl takes the number of the items of an array before the items
    # (busctl(1)).
    properties = [
        ["PIDs", "au", "1", str(os.getpid())],
        # The user manager does not unload a failed unit by default, so a
        # scope that a stop timeout makes failed would keep the name until
        # `systemctl --user reset-failed` (systemd.unit(5)).
        ["CollectMode", "s", "inactive-or-failed"],
    ]
    no_auxiliary_units = "0"
    capture_checked(
        [
            "busctl",
            "--user",
            "call",
            "org.freedesktop.systemd1",
            "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager",
            "StartTransientUnit",
            "ssa(sv)a(sa(sv))",
            name,
            "fail",
            str(len(properties)),
            *(item for prop in properties for item in prop),
            no_auxiliary_units,
        ],
        timeout_in_seconds=_USER_MANAGER_CALL_TIMEOUT_IN_SECONDS,
    )


def enter_scope(name: str) -> None:
    """Moves this process into a new scope `name` of the systemd user manager.

    `name` must end with `.scope`. Returns after the cgroup of this process
    has changed to that of the scope. The children that this process starts
    after that are in the scope too.

    Raises CommandError when the scope cannot be started, for example
    because the scope already exists or because there is no session bus, or
    when this process does not move in time.
    """
    try:
        _start_scope(name)
    except CommandError as start_error:
        # A message of busctl can end with a period, and the text after it
        # adds another one.
        failure = f"cannot start {name} in the systemd user manager: {start_error}".rstrip(".")
        requirement = "normalbox needs the user manager and the session bus of the user"
        # busctl of systemd v257 printed only the message of the D-Bus error,
        # such as "Unit x.scope was already loaded or has a fragment file",
        # and not its name. So the state of the scope tells a scope that
        # already exists from other failures.
        try:
            exists = _scope_exists(name)
        except CommandError as state_error:
            raise CommandError(
                f"{failure}. The state of {name} cannot be read either:"
                f" {str(state_error).rstrip('.')}. {requirement}"
            ) from None
        if exists:
            raise CommandError(
                f"{name} already exists, so a process can remain in it. {_status_hint(name)}"
            ) from None
        raise CommandError(f"{failure}. {requirement}") from None
    # The call returns when the user manager has queued the start, and the
    # user manager moves the process after that.
    deadline = time.monotonic() + _MOVE_TIMEOUT_IN_SECONDS
    while True:
        cgroup = _own_cgroup()
        if cgroup is None:
            raise CommandError(
                "this system has no unified hierarchy of cgroup v2, which the scopes of"
                " systemd need"
            )
        # The user manager names the cgroup of a unit after the unit.
        if Path(cgroup).name == name:
            return
        if time.monotonic() >= deadline:
            raise CommandError(
                f"normalbox did not move into {name} in {_MOVE_TIMEOUT_IN_SECONDS} seconds."
                f" {_status_hint(name)}"
            )
        time.sleep(_MOVE_POLL_INTERVAL_IN_SECONDS)


class ScopeRemainsError(CommandError):
    """The error that reports a scope that remains after the wait for its removal."""


def wait_until_scope_is_gone(*, name: str, timeout_in_seconds: float) -> None:
    """Waits until the user manager has no unit `name`.

    A scope ends when its last process exits, and the user manager removes
    it after that. So the scope can remain for a short time after its last
    process has exited.

    Raises ScopeRemainsError when the unit remains after
    `timeout_in_seconds`. Raises CommandError when systemctl fails.
    """
    deadline = time.monotonic() + timeout_in_seconds
    while _scope_exists(name):
        if time.monotonic() >= deadline:
            raise ScopeRemainsError(
                f"{name} still exists after {timeout_in_seconds} seconds, so a process can"
                f" remain in it. {_status_hint(name)}"
            )
        time.sleep(_REMOVAL_POLL_INTERVAL_IN_SECONDS)


def stop_scope(name: str) -> None:
    """Stops the scope `name`, and returns when the user manager has stopped it.

    The user manager sends SIGTERM to the processes of the scope. It sends
    SIGKILL to the processes that remain after the stop timeout of the
    scope (systemd.kill(5)), so the function sets no time limit of its own.
    Returns also when the user manager has no unit `name`.

    Raises CommandError when systemctl fails for a scope that exists.
    """
    try:
        capture_checked(["systemctl", "--user", "stop", name])
    except CommandError:
        # The scope ends by itself when its last process exits, so it can be
        # gone before the stop.
        if _scope_exists(name):
            raise
