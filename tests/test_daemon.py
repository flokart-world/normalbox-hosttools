import json
import os
import signal
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from normalbox import daemon
from normalbox.errors import CommandError
from tests.stderr_fd import capture_stderr_fd

_TIMEOUT_IN_SEC = 5


def _write_whole(details: dict, *, path: Path) -> None:
    """Writes `details` to `path` so that the file appears whole, because the test polls for it."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(details))
    temporary.rename(path)


class StartDaemonTest(unittest.TestCase):
    """Starts real child processes, because the guarantees are those of the processes."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.log = self.base / "log" / "daemon.log"
        self.report = self.base / "report.json"
        self.errors = self.base / "stderr"

    def start(self, serve):
        with capture_stderr_fd(self.errors):
            return daemon.start_daemon(serve=serve, log_path=self.log, failure_status=1)

    def wait_for_report(self):
        deadline = time.monotonic() + _TIMEOUT_IN_SEC
        while not self.report.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        return json.loads(self.report.read_text())

    def test_the_ready_child_runs_apart_from_the_terminal(self):
        def serve(completion):
            null = os.stat(os.devnull)
            stdin = os.fstat(0)
            completion.move_output_and_report_ready()
            print("in the log", flush=True)
            child_details = {
                "sid": os.getsid(0),
                "pid": os.getpid(),
                "stdin_is_null": (stdin.st_rdev, stdin.st_ino) == (null.st_rdev, null.st_ino),
                "sigterm_is_default": signal.getsignal(signal.SIGTERM) == signal.SIG_DFL,
                "sighup_is_default": signal.getsignal(signal.SIGHUP) == signal.SIG_DFL,
                "sigint_raises": signal.getsignal(signal.SIGINT) is signal.default_int_handler,
            }
            _write_whole(child_details, path=self.report)
            return 0

        self.assertIsNone(self.start(serve))
        details = self.wait_for_report()
        self.assertEqual(details["sid"], details["pid"])
        self.assertNotEqual(details["sid"], os.getsid(0))
        self.assertTrue(details["stdin_is_null"])
        self.assertTrue(details["sigterm_is_default"])
        self.assertTrue(details["sighup_is_default"])
        self.assertTrue(details["sigint_raises"])
        self.assertEqual(self.log.read_text(), "in the log\n")
        self.assertEqual(os.stat(self.log).st_mode & 0o777, 0o600)

    def test_returns_the_status_of_a_child_that_fails_before_it_is_ready(self):
        self.assertEqual(self.start(lambda completion: 3), 3)

    def test_a_child_that_returns_0_before_it_is_ready_has_failed(self):
        self.assertEqual(self.start(lambda completion: 0), 1)

    def test_a_child_that_a_signal_ends_before_it_is_ready_has_failed(self):
        def serve(completion):
            os.kill(os.getpid(), signal.SIGKILL)

        self.assertEqual(self.start(serve), 1)

    def test_a_child_that_raises_reports_the_error(self):
        def serve(completion):
            raise RuntimeError("a bug")

        self.assertEqual(self.start(serve), 1)
        self.assertIn("RuntimeError: a bug", self.errors.read_text())

    def test_a_child_that_cannot_open_its_log_fails(self):
        self.log.parent.parent.mkdir(exist_ok=True)
        self.log.parent.write_text("not a directory")

        def serve(completion):
            completion.move_output_and_report_ready()
            return 0

        self.assertEqual(self.start(serve), 1)
        self.assertIn("CommandError: cannot open", self.errors.read_text())

    def test_reporting_ready_twice_fails_before_it_changes_the_log(self):
        def serve(completion):
            completion.move_output_and_report_ready()
            print("in the log", flush=True)
            try:
                completion.move_output_and_report_ready()
            except RuntimeError as second_call_error:
                _write_whole({"error": str(second_call_error)}, path=self.report)
            return 0

        self.assertIsNone(self.start(serve))
        self.assertEqual(
            self.wait_for_report(), {"error": "the child has already reported that it is ready"}
        )
        self.assertEqual(self.log.read_text(), "in the log\n")

    def test_passes_a_stop_that_arrives_during_the_fork_to_the_child(self):
        real_fork = os.fork

        def fork_after_a_stop():
            os.kill(os.getpid(), signal.SIGTERM)
            return real_fork()

        def serve(completion):
            # When the stop is lost, the child waits and returns 2.
            time.sleep(_TIMEOUT_IN_SEC)
            return 2

        with mock.patch.object(daemon.os, "fork", side_effect=fork_after_a_stop):
            self.assertEqual(self.start(serve), 1)

    def test_passes_a_stop_that_the_handler_gets_before_the_fork_ends(self):
        real_fork = os.fork

        def fork_after_a_handled_stop():
            # Another thread can let the handler run while the signals are
            # blocked in this thread.
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            return real_fork()

        def serve(completion):
            time.sleep(_TIMEOUT_IN_SEC)
            return 2

        with mock.patch.object(daemon.os, "fork", side_effect=fork_after_a_handled_stop):
            self.assertEqual(self.start(serve), 1)

    def test_the_child_gets_the_signal_mask_of_the_caller(self):
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
        self.addCleanup(signal.pthread_sigmask, signal.SIG_UNBLOCK, {signal.SIGUSR1})

        def serve(completion):
            child_mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
            completion.move_output_and_report_ready()
            _write_whole({"mask": sorted(int(sig) for sig in child_mask)}, path=self.report)
            return 0

        self.assertIsNone(self.start(serve))
        self.assertEqual(self.wait_for_report(), {"mask": [int(signal.SIGUSR1)]})

    def test_keeps_the_signal_mask_of_the_caller(self):
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        self.addCleanup(signal.pthread_sigmask, signal.SIG_UNBLOCK, {signal.SIGTERM})
        self.assertEqual(self.start(lambda completion: 3), 3)
        self.assertIn(signal.SIGTERM, signal.pthread_sigmask(signal.SIG_BLOCK, []))

    def test_passes_a_stop_to_the_child_and_restores_the_handlers(self):
        previous = signal.getsignal(signal.SIGINT)

        def serve(completion):
            stopped = threading.Event()
            signal.signal(signal.SIGTERM, lambda signum, frame: stopped.set())
            _write_whole({}, path=self.report)
            stopped.wait(_TIMEOUT_IN_SEC)
            return 130 if stopped.is_set() else 2

        def interrupt_when_the_child_waits():
            self.wait_for_report()
            os.kill(os.getpid(), signal.SIGINT)

        thread = threading.Thread(target=interrupt_when_the_child_waits)
        thread.start()
        self.assertEqual(self.start(serve), 130)
        thread.join(_TIMEOUT_IN_SEC)
        self.assertIs(signal.getsignal(signal.SIGINT), previous)
        self.assertFalse(set(daemon.STOP_SIGNALS) & signal.pthread_sigmask(signal.SIG_BLOCK, []))

    def test_a_failed_fork_closes_the_pipe_and_restores_the_handlers(self):
        previous = signal.getsignal(signal.SIGTERM)
        with (
            mock.patch.object(daemon.os, "fork", side_effect=OSError("no memory")),
            mock.patch.object(daemon.os, "close", wraps=os.close) as close,
            self.assertRaisesRegex(OSError, "no memory"),
        ):
            daemon.start_daemon(serve=lambda completion: 0, log_path=self.log, failure_status=1)
        self.assertEqual(close.call_count, 2)
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        self.assertFalse(set(daemon.STOP_SIGNALS) & signal.pthread_sigmask(signal.SIG_BLOCK, []))

    def test_a_failed_read_of_the_report_closes_the_pipe(self):
        real_fork = os.fork
        child_pids = []

        def fork_and_record():
            child_pids.append(real_fork())
            return child_pids[-1]

        descriptors_before = set(os.listdir("/proc/self/fd"))
        with (
            mock.patch.object(daemon.os, "fork", side_effect=fork_and_record),
            mock.patch.object(daemon.os, "read", side_effect=OSError("no memory")),
            self.assertRaisesRegex(OSError, "no memory"),
        ):
            daemon.start_daemon(serve=lambda completion: 0, log_path=self.log, failure_status=1)
        os.waitpid(child_pids[0], 0)
        self.assertEqual(set(os.listdir("/proc/self/fd")), descriptors_before)


class StartCompletionTest(unittest.TestCase):
    def test_reporting_ready_to_a_parent_that_is_gone_succeeds(self):
        read_end, write_end = os.pipe()
        os.close(read_end)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        saved = [os.dup(1), os.dup(2)]
        for fd, target in ((saved[0], 1), (saved[1], 2)):
            self.addCleanup(os.close, fd)
            self.addCleanup(os.dup2, fd, target)
        daemon.StartCompletion(
            ready_fd=write_end, log_path=Path(tmp.name) / "daemon.log"
        ).move_output_and_report_ready()
        with self.assertRaises(OSError):
            os.fstat(write_end)

    def test_reporting_ready_reports_a_log_that_cannot_be_opened(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        blocker = Path(tmp.name) / "file"
        blocker.write_text("")
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        self.addCleanup(os.close, write_end)
        with self.assertRaisesRegex(CommandError, "cannot open .*daemon.log"):
            daemon.StartCompletion(
                ready_fd=write_end, log_path=blocker / "daemon.log"
            ).move_output_and_report_ready()


if __name__ == "__main__":
    unittest.main()
