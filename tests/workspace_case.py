"""The base class of a test that runs commands of normalbox on a workspace."""

import fcntl
import io
import os
import signal
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from normalbox import workspace_lock
from normalbox.trust import WorkspaceGrant
from normalbox.workspace import Workspace


class WorkspaceTestCase(unittest.TestCase):
    """A test of the workspace my-ws in a temporary directory, with its output kept.

    The test keeps the standard output and the standard error in
    self.stdout and self.stderr. It replaces signal.signal with a mock for
    the whole process during the test.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "ws"
        (self.root / ".normalbox").mkdir(parents=True)
        (self.root / ".normalbox" / "config.yaml").write_text("")
        env = {
            "XDG_STATE_HOME": str(self.base / "state"),
            "XDG_RUNTIME_DIR": str(self.base / "run"),
        }
        self.enterContext(mock.patch.dict(os.environ, env))
        self.ws = Workspace(WorkspaceGrant(name="my-ws", path=self.root))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        # A run would change the handlers of this process.
        self.enterContext(mock.patch.object(signal, "signal"))

    def hold_lock(self):
        """Takes the lock of the workspace until the end of the test."""
        self.ws.runtime_dir.mkdir(parents=True, exist_ok=True)
        lock_file = self.enterContext(open(self.ws.runtime_dir / "lock", "w"))
        # Another open file description is used in place of another process.
        fcntl.fcntl(
            lock_file, fcntl.F_OFD_SETLK, workspace_lock._pack_whole_file_lock(fcntl.F_WRLCK)
        )

    def ignored_signals(self):
        """Returns the signals that the test has set to be ignored."""
        return {
            call.args[0] for call in signal.signal.call_args_list if call.args[1] is signal.SIG_IGN
        }
