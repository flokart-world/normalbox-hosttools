"""Forwards ports on 127.0.0.1 of the host to ports on 127.0.0.1 of the box.

Each forward has a sidecar that stays in the network namespace of the box,
and each connection on the host runs ncat in the sidecar with `docker exec`.
A change creates and deletes forwards.
"""

import contextlib
import threading
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass

from . import sidecar_containers, sidecar_relay
from .commands import capture_checked
from .errors import CommandError

PORT_FIRST = 1
PORT_LAST = 65535
# The idle process keeps the sidecar in the network namespace of the box
# until the registry removes the sidecar, so it must run until then. The
# manual of GNU coreutils states that `sleep inf` sleeps indefinitely:
# https://www.gnu.org/software/coreutils/manual/html_node/sleep-invocation.html
# The image runs the sleep of BusyBox 1.37.0. Its usage text does not state
# `inf`, but sleep_main() handles `inf` for compatibility with GNU sleep:
# https://github.com/vda-linux/busybox_mirror/blob/be7d1b7b1701d225379bc1665487ed0871b592a5/coreutils/sleep.c#L86-L89
_IDLE_COMMAND = ("sleep", "inf")
_DOCKER_TIMEOUT_IN_SECONDS = 30


@dataclass(frozen=True, order=True, kw_only=True)
class Forward:
    """A forward from `host_port` on the host to `box_port` in the box."""

    host_port: int
    box_port: int

    def __str__(self) -> str:
        return f"127.0.0.1:{self.host_port} -> {self.box_port}"


@dataclass(frozen=True, kw_only=True)
class ForwardChange:
    """A change of the forwards.

    The change is applied in the order of delete_all, host_ports_to_delete and
    forwards_to_create.
    """

    delete_all: bool = False
    host_ports_to_delete: tuple[int, ...] = ()
    forwards_to_create: tuple[Forward, ...] = ()


def _check_port(port: int) -> None:
    if not PORT_FIRST <= port <= PORT_LAST:
        raise CommandError(f"port {port} is not in the range from {PORT_FIRST} to {PORT_LAST}")


def compute_box_ports_after(*, current: Mapping[int, int], change: ForwardChange) -> dict[int, int]:
    """Returns the box port of each host port after `change` is applied to `current`.

    `current` maps each host port to its box port. A create of a forward that
    exists changes nothing. Raises CommandError when a port is out of range,
    when a delete names a host port without a forward, such as a port that
    an earlier delete of `change` deleted, or when a create names a host port
    that another forward uses.
    """
    for port in change.host_ports_to_delete:
        _check_port(port)
    for forward in change.forwards_to_create:
        _check_port(forward.host_port)
        _check_port(forward.box_port)
    target = {} if change.delete_all else dict(current)
    for port in change.host_ports_to_delete:
        if target.pop(port, None) is None:
            raise CommandError(f"no forward uses port {port} on the host")
    for forward in change.forwards_to_create:
        box_port = target.setdefault(forward.host_port, forward.box_port)
        if box_port != forward.box_port:
            raise CommandError(
                f"port {forward.host_port} on the host is used by the forward"
                f" {Forward(host_port=forward.host_port, box_port=box_port)}"
            )
    return target


def _build_exec_command(*, sidecar_id: str, box_port: int) -> list[str]:
    """Returns the command that connects its input and output to `box_port` through the sidecar."""
    return [
        "docker",
        "exec",
        "-i",
        # The reference of docker container exec does not state the Unix user
        # of the command when the option is absent:
        # https://docs.docker.com/reference/cli/docker/container/exec/
        "--user",
        sidecar_containers.SIDECAR_USER,
        sidecar_id,
        *sidecar_relay.build_connect_command(port=box_port),
    ]


def _start_sidecar(*, box_id: str, project: str, image: str) -> str:
    """Starts the sidecar of a forward, and returns its ID.

    Raises CommandError when Docker fails.
    """
    output = capture_checked(
        [
            "docker",
            "run",
            "-d",
            *sidecar_containers.build_sidecar_options(box_id=box_id, project=project),
            image,
            *_IDLE_COMMAND,
        ],
        timeout_in_seconds=_DOCKER_TIMEOUT_IN_SECONDS,
    )
    return output.strip()


def _bind(host_port: int) -> sidecar_relay.ListeningPort:
    """Binds `host_port`, and returns it.

    Raises CommandError when the port cannot be bound.
    """
    try:
        return sidecar_relay.ListeningPort(host_port)
    except OSError as listen_error:
        raise CommandError(f"cannot listen on 127.0.0.1:{host_port}: {listen_error}") from None


@dataclass(frozen=True, kw_only=True)
class _ForwardEntry:
    """A forward with its sidecar and its relay."""

    forward: Forward
    sidecar_id: str
    # The registry keeps a forward whose relay has stopped, and the relay
    # holds the host port until the release, so no other process takes the
    # port. A connection to the port waits in the queue of the port until the
    # forward is deleted or created again.
    relay: sidecar_relay.SidecarRelay


@dataclass(frozen=True, kw_only=True)
class _Preparation:
    """The ports that a change bound and the sidecars that it started, before its relays start."""

    # The other new forwards take their ports from the forwards that the
    # change closes.
    bound_ports: dict[int, sidecar_relay.ListeningPort]
    sidecar_ids: dict[Forward, str]


def _end_forwards(
    entries: Sequence[_ForwardEntry],
    *,
    host_ports_to_keep: Set[int],
    remove_sidecars: Callable[[list[str]], None],
) -> dict[int, sidecar_relay.ListeningPort]:
    """Ends the forwards of `entries`, and returns the ports of `host_ports_to_keep` by host port.

    Closes the other ports before it calls `remove_sidecars` with the IDs of
    the sidecars, because a port that is closed after the call stays open
    when `remove_sidecars` raises.
    """
    kept_ports = {}
    for entry in entries:
        released_port = entry.relay.release()
        if entry.forward.host_port in host_ports_to_keep:
            kept_ports[entry.forward.host_port] = released_port
        else:
            released_port.close()
    # The relays release before the removal of the sidecars, because a
    # connection whose sidecar is removed ends with an error, and its relay
    # warns of the error.
    remove_sidecars([entry.sidecar_id for entry in entries])
    return kept_ports


@dataclass(frozen=True, kw_only=True)
class _ChangeEffect:
    """What a change closes and creates."""

    entries_to_close: list[_ForwardEntry]
    new_forwards: list[Forward]

    @property
    def host_ports_to_take(self) -> set[int]:
        """Returns the host ports that a new forward takes from a forward that the change closes."""
        return {entry.forward.host_port for entry in self.entries_to_close} & {
            new_forward.host_port for new_forward in self.new_forwards
        }


class ForwardRegistry:
    """Holds the forwards of a run, and applies the changes to them."""

    def __init__(
        self,
        *,
        project: str,
        find_box_id: Callable[[], str],
        provide_image: Callable[[], str],
        warn: Callable[[str], None],
    ) -> None:
        """Creates a registry that has no forward.

        `project` is the Compose project of the box. `find_box_id` must return
        the ID of the container of the box, and `provide_image` must return
        the ID of an image that has ncat in its path. Each of them must raise
        CommandError when it fails. The registry calls `provide_image` for
        each change that creates a forward, so `provide_image` must build the
        image at each call until a build succeeds, and must return the ID of
        that build at each later call.
        """
        self._project = project
        self._find_box_id = find_box_id
        self._provide_image = provide_image
        self._warn = warn
        # Each computation of the effect of a change and the prepare and commit
        # that follow it run under 1 hold of the lock, so that 2 changes do not
        # compute their effects from the same forwards.
        self._lock = threading.Lock()
        self._closed = False
        self._forwards: dict[int, _ForwardEntry] = {}
        # The forwards in the order of their host ports. Each change replaces
        # the tuple while it holds the lock. A change holds the lock while it
        # runs Docker, so snapshot reads the tuple without the lock.
        self._listed_forwards: tuple[Forward, ...] = ()

    def snapshot(self) -> tuple[Forward, ...]:
        """Returns the forwards after the last change, in the order of their host ports.

        Does not wait for a change that runs.
        """
        return self._listed_forwards

    def _remove_sidecars_or_warn(self, sidecar_ids: Sequence[str], *, description: str) -> None:
        """Removes `sidecar_ids`, and warns when they cannot be removed.

        `description` names the forwards of the sidecars in the warning.
        """
        try:
            sidecar_containers.remove_sidecars(
                sidecar_ids, timeout_in_seconds=_DOCKER_TIMEOUT_IN_SECONDS
            )
        except CommandError as remove_error:
            # A warning is enough, because each sidecar has the label of the
            # project, and find_sidecars lists the sidecar later.
            self._warn(f"cannot remove the sidecars of {description}: {remove_error}")

    def _prepare(self, *, effect: _ChangeEffect, image: str) -> _Preparation:
        """Binds the free host ports and starts the sidecars of the new forwards of `effect`.

        `image` is the image of the sidecars. Undoes each step when one fails,
        and raises CommandError.
        """
        if not effect.new_forwards:
            return _Preparation(bound_ports={}, sidecar_ids={})
        with contextlib.ExitStack() as undo:
            # A port in use is the most likely failure and needs no Docker
            # command, so the ports are bound first.
            bound_ports = {}
            for new_forward in effect.new_forwards:
                if new_forward.host_port not in effect.host_ports_to_take:
                    bound_port = _bind(new_forward.host_port)
                    undo.callback(bound_port.close)
                    bound_ports[new_forward.host_port] = bound_port
            box_id = self._find_box_id()
            sidecar_ids = {}
            for new_forward in effect.new_forwards:
                sidecar_id = _start_sidecar(box_id=box_id, project=self._project, image=image)
                undo.callback(
                    self._remove_sidecars_or_warn, [sidecar_id], description="the failed forwards"
                )
                sidecar_ids[new_forward] = sidecar_id
            undo.pop_all()
        return _Preparation(bound_ports=bound_ports, sidecar_ids=sidecar_ids)

    def _commit(self, *, effect: _ChangeEffect, preparation: _Preparation) -> None:
        """Closes the forwards that `effect` closes, and starts the relays of `preparation`.

        A sidecar that cannot be removed gives a warning, and the commit
        continues, so that the change is applied completely.
        """
        for entry_to_close in effect.entries_to_close:
            del self._forwards[entry_to_close.forward.host_port]
        ports = preparation.bound_ports | _end_forwards(
            effect.entries_to_close,
            host_ports_to_keep=effect.host_ports_to_take,
            remove_sidecars=lambda sidecar_ids: self._remove_sidecars_or_warn(
                sidecar_ids, description="the deleted forwards"
            ),
        )
        for new_forward, sidecar_id in preparation.sidecar_ids.items():
            self._forwards[new_forward.host_port] = _ForwardEntry(
                forward=new_forward,
                sidecar_id=sidecar_id,
                relay=sidecar_relay.SidecarRelay(
                    host_port=ports[new_forward.host_port],
                    sidecar_command=_build_exec_command(
                        sidecar_id=sidecar_id, box_port=new_forward.box_port
                    ),
                    name=f"the forward {new_forward}",
                    warn=self._warn,
                ),
            )
        self._listed_forwards = tuple(sorted(entry.forward for entry in self._forwards.values()))

    def _compute_effect(self, change: ForwardChange) -> _ChangeEffect:
        """Returns what `change` closes and creates.

        Must be called with the lock. Raises CommandError when `change` is not
        valid, or after close().
        """
        if self._closed:
            raise CommandError("the forwards are closed, because the workspace is stopping")
        current = {port: entry.forward.box_port for port, entry in self._forwards.items()}
        target = compute_box_ports_after(current=current, change=change)
        # The user recovers a forward whose relay has stopped with 1 change.
        host_ports_to_remake = {
            forward.host_port
            for forward in change.forwards_to_create
            if (existing_entry := self._forwards.get(forward.host_port)) is not None
            and existing_entry.relay.is_stopped()
        }
        return _ChangeEffect(
            entries_to_close=[
                entry
                for port, entry in self._forwards.items()
                if target.get(port) != entry.forward.box_port or port in host_ports_to_remake
            ],
            new_forwards=sorted(
                Forward(host_port=host_port, box_port=box_port)
                for host_port, box_port in target.items()
                if current.get(host_port) != box_port or host_port in host_ports_to_remake
            ),
        )

    def apply(self, change: ForwardChange) -> tuple[Forward, ...]:
        """Applies `change`, or changes nothing when it fails.

        Returns the forwards right after `change`, in the order of their host
        ports. The forwards are read while this call holds the lock, so they
        do not include the effect of a later call.

        Binds the host ports and starts the sidecars of the new forwards
        before it closes the deleted forwards. A new forward on the host port
        of a deleted forward takes the port from the deleted forward, so no
        other process can bind the port during the change. A forward that
        `change` deletes and creates again keeps its relay and its
        connections. A create of a forward whose relay has stopped makes the
        forward again, also when `change` deletes it first. Every other
        deleted forward loses its connections before this returns. A deleted
        forward whose sidecar cannot be removed gives a warning.

        Raises CommandError when the change fails, or after close().
        """
        with self._lock:
            effect_before_build = self._compute_effect(change)
            if not effect_before_build.new_forwards:
                self._commit(
                    effect=effect_before_build,
                    preparation=_Preparation(bound_ports={}, sidecar_ids={}),
                )
                return self._listed_forwards
        # A build of the image can take minutes, and the lock would make a
        # close wait for it.
        image = self._provide_image()
        with self._lock:
            # Another change or a close can have run during the build.
            effect_after_build = self._compute_effect(change)
            preparation = self._prepare(effect=effect_after_build, image=image)
            self._commit(effect=effect_after_build, preparation=preparation)
            return self._listed_forwards

    def close(self) -> None:
        """Closes each forward, removes its sidecar, and marks the registry as closed.

        Raises CommandError when the sidecars cannot be removed.
        """
        with self._lock:
            self._closed = True
            entries = list(self._forwards.values())
            self._forwards.clear()
            self._listed_forwards = ()
        _end_forwards(
            entries,
            host_ports_to_keep=set(),
            remove_sidecars=lambda sidecar_ids: sidecar_containers.remove_sidecars(
                sidecar_ids, timeout_in_seconds=_DOCKER_TIMEOUT_IN_SECONDS
            ),
        )
