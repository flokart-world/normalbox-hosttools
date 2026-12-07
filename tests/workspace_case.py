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

from normalbox import user_scopes, workspace_lock
from normalbox.workspace import Workspace
from tests.grant_fixtures import make_grant


class WorkspaceTestCase(unittest.TestCase):
    """A test of the workspace my-ws in a temporary directory, with its output kept.

    The test keeps the standard output and the standard error in
    self.stdout and self.stderr. It replaces signal.signal with a mock for
    the whole process during the test. It also replaces the functions of
    user_scopes with the mocks self.enter_scope,
    self.wait_until_scope_is_gone and self.stop_scope.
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
        self.ws = Workspace(make_grant(name="my-ws", path=self.root))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        # A run would change the handlers of this process.
        self.enterContext(mock.patch.object(signal, "signal"))
        # A start would move the process of the tests into a scope of the
        # user manager of the host.
        self.enter_scope = self.enterContext(mock.patch.object(user_scopes, "enter_scope"))
        self.wait_until_scope_is_gone = self.enterContext(
            mock.patch.object(user_scopes, "wait_until_scope_is_gone")
        )
        self.stop_scope = self.enterContext(mock.patch.object(user_scopes, "stop_scope"))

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
