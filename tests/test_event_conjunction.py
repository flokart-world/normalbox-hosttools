import threading
import unittest
from unittest import mock

from normalbox.event_conjunction import EventConjunction
from tests.event_conjunction_fixtures import is_set_now

_TIMEOUT_IN_SEC = 5
_LONGER_THAN_THE_TEST_IN_SEC = 600


class EventConjunctionTest(unittest.TestCase):
    def setUp(self):
        self.conjunction = EventConjunction()

    def test_is_set_without_an_event(self):
        self.assertTrue(is_set_now(self.conjunction))

    def test_is_not_set_until_an_added_event_is_set(self):
        event = self.conjunction.add_event()
        self.assertFalse(is_set_now(self.conjunction))
        event.set()
        self.assertTrue(is_set_now(self.conjunction))

    def test_is_set_only_while_each_event_is_set(self):
        first = self.conjunction.add_event()
        second = self.conjunction.add_event()
        first.set()
        self.assertFalse(is_set_now(self.conjunction))
        second.set()
        self.assertTrue(is_set_now(self.conjunction))
        first.clear()
        self.assertFalse(is_set_now(self.conjunction))
        first.set()
        self.assertTrue(is_set_now(self.conjunction))

    def test_is_set_after_the_only_event_that_is_not_set_is_removed(self):
        event = self.conjunction.add_event()
        self.conjunction.remove_event(event)
        self.assertTrue(is_set_now(self.conjunction))

    def test_a_removed_event_does_not_change_the_conjunction(self):
        other = self.conjunction.add_event()
        event = self.conjunction.add_event()
        self.conjunction.remove_event(event)
        event.set()
        self.assertFalse(is_set_now(self.conjunction))
        other.set()
        event.clear()
        self.assertTrue(is_set_now(self.conjunction))

    def test_a_second_removal_of_an_event_fails(self):
        event = self.conjunction.add_event()
        self.conjunction.remove_event(event)
        with self.assertRaises(KeyError):
            self.conjunction.remove_event(event)

    def assert_ends_a_wait_before_its_timeout(self, change):
        """Checks that `change` ends a wait that started before it and that would last longer."""
        condition = self.conjunction._changed
        wait_until_notified = condition.wait_for
        waiting = threading.Event()

        def signal_and_wait(*args, **kwargs):
            # The lock of the condition is held here, so the change below
            # runs only after the wait has started.
            waiting.set()
            return wait_until_notified(*args, **kwargs)

        results = []

        def wait_and_record():
            results.append(self.conjunction.wait(timeout_in_seconds=_LONGER_THAN_THE_TEST_IN_SEC))

        waiter = threading.Thread(target=wait_and_record, daemon=True)
        with mock.patch.object(condition, "wait_for", side_effect=signal_and_wait):
            waiter.start()
            self.assertTrue(waiting.wait(_TIMEOUT_IN_SEC))
            change()
            waiter.join(_TIMEOUT_IN_SEC)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(results, [True])

    def test_a_set_of_the_last_event_ends_a_wait_before_its_timeout(self):
        event = self.conjunction.add_event()
        self.assert_ends_a_wait_before_its_timeout(event.set)

    def test_a_removal_of_the_last_event_ends_a_wait_before_its_timeout(self):
        event = self.conjunction.add_event()
        self.assert_ends_a_wait_before_its_timeout(lambda: self.conjunction.remove_event(event))


if __name__ == "__main__":
    unittest.main()
