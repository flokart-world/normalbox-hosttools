"""An event that is the conjunction of other events."""

import threading


class MemberEvent:
    """An event that can be 1 of the events of a conjunction.

    The event is not set at first. Any thread can call each method.
    """

    def __init__(self, changed: threading.Condition) -> None:
        """The event notifies `changed` when it is set."""
        self._changed = changed
        self._is_set = False

    def set(self) -> None:
        with self._changed:
            self._is_set = True
            self._changed.notify_all()

    def clear(self) -> None:
        with self._changed:
            self._is_set = False

    def is_set(self) -> bool:
        return self._is_set


class EventConjunction:
    """The conjunction of events. It is set while each of its events is set.

    A conjunction without an event is set. Any thread can call each method.
    """

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._events: set[MemberEvent] = set()

    def add_event(self) -> MemberEvent:
        """Adds an event that is not set, and returns it."""
        event = MemberEvent(self._changed)
        with self._changed:
            self._events.add(event)
        return event

    def remove_event(self, event: MemberEvent) -> None:
        """Removes `event`, which must be an event of the conjunction."""
        with self._changed:
            self._events.remove(event)
            self._changed.notify_all()

    def _is_set(self) -> bool:
        return all(event.is_set() for event in self._events)

    def wait(self, *, timeout_in_seconds: float) -> bool:
        """Waits until the conjunction is set, and returns whether it is set.

        Returns False when the conjunction is not set after
        `timeout_in_seconds` seconds.
        """
        with self._changed:
            return self._changed.wait_for(self._is_set, timeout=timeout_in_seconds)
