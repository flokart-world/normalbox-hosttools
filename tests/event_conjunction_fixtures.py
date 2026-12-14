"""Helpers of the tests that read an EventConjunction."""

from normalbox.event_conjunction import EventConjunction

_NO_WAIT_IN_SECONDS = 0


def is_set_now(conjunction: EventConjunction) -> bool:
    return conjunction.wait(timeout_in_seconds=_NO_WAIT_IN_SECONDS)
