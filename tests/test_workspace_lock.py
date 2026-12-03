import fcntl
import unittest
from unittest import mock

from normalbox import workspace_lock
from tests.workspace_case import WorkspaceTestCase


class WorkspaceLockTest(WorkspaceTestCase):
    def test_the_lock_check_does_not_take_the_lock(self):
        with workspace_lock.hold_lock(self.ws):
            with mock.patch.object(workspace_lock.fcntl, "fcntl", wraps=fcntl.fcntl) as fcntl_call:
                self.assertFalse(workspace_lock.lock_is_free(self.ws))
            self.assertEqual(
                [call.args[1] for call in fcntl_call.call_args_list], [fcntl.F_OFD_GETLK]
            )
        self.assertTrue(workspace_lock.lock_is_free(self.ws))

    def test_a_second_attempt_does_not_take_a_held_lock(self):
        self.hold_lock()
        with workspace_lock.hold_lock(self.ws) as lock:
            self.assertFalse(lock)


if __name__ == "__main__":
    unittest.main()
