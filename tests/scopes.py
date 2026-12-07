"""Helpers of the tests that start scopes in the systemd user manager."""

import contextlib
import os
import signal
import subprocess
import traceback
import unittest
import uuid
from collections.abc import Callable
from pathlib import Path

from normalbox import user_scopes
from normalbox.errors import CommandError

SYSTEMD_TIMEOUT_IN_SECONDS = 30

needs_systemd = unittest.skipUnless(
    os.environ.get("NORMALBOX_SYSTEMD_TESTS") == "1",
    "set NORMALBOX_SYSTEMD_TESTS=1 to start scopes in the systemd user manager",
)


class ChildInScope:
    """A child process that tries to enter a scope, and stays until the test ends it.

    The test process stays out of every scope, because the move would last
    after the test. After the child has entered the scope, it calls `then`
    before it reports the result.
    """

    def __init__(self, *, name: str, then: Callable[[], None] | None = None) -> None:
        result_read, result_write = os.pipe()
        self._pid: int | None = os.fork()
        if self._pid == 0:
            try:
                os.close(result_read)
                try:
                    user_scopes.enter_scope(name)
                    message = b"entered"
                except CommandError as enter_error:
                    message = str(enter_error).encode()
                else:
                    if then is not None:
                        then()
                os.write(result_write, message)
                os.close(result_write)
                while True:
                    signal.pause()
            except BaseException:
                # The parent reads an empty result when the child fails, so the
                # traceback is the only record of the cause.
                traceback.print_exc()
            finally:
                os._exit(os.EX_SOFTWARE)
        os.close(result_write)
        with os.fdopen(result_read, "rb") as result_file:
            self.result = result_file.read().decode()

    def cgroup(self) -> str:
        return Path(f"/proc/{self._pid}/cgroup").read_text()

    def wait(self) -> int:
        """Waits until the child exits, and returns its exit code as Popen.returncode gives it."""
        assert self._pid is not None
        _, status = os.waitpid(self._pid, 0)
        self._pid = None
        return os.waitstatus_to_exitcode(status)

    def end(self) -> None:
        if self._pid is None:
            return
        os.kill(self._pid, signal.SIGKILL)
        os.waitpid(self._pid, 0)
        self._pid = None


class ScopeTestCase(unittest.TestCase):
    """A test that starts children in the scope self.name, and stops the scope at the end."""

    def setUp(self):
        # A name of its own keeps each test apart from the runs of normalbox
        # and from the other tests.
        self.name = f"normalbox-test-{uuid.uuid4().hex}.scope"
        self.addCleanup(self.stop_scope)

    def stop_scope(self):
        with contextlib.suppress(subprocess.CalledProcessError):
            subprocess.run(
                ["systemctl", "--user", "stop", self.name],
                check=True,
                capture_output=True,
                timeout=SYSTEMD_TIMEOUT_IN_SECONDS,
            )

    def enter_child(self, *, then: Callable[[], None] | None = None) -> ChildInScope:
        child = ChildInScope(name=self.name, then=then)
        self.addCleanup(child.end)
        return child
