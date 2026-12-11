import contextlib
import itertools
import os
import subprocess
import tempfile
import termios
import threading
import tty
import unittest
from pathlib import Path
from unittest import mock

from normalbox import filtered_output
from normalbox.errors import CommandError
from normalbox.filtered_output import open_filtered_output
from normalbox.terminal_text import OutputFilter

_RESTORE = b"\x1b[0m\x1b[?25h"
# A command that does not stop fails the test at this limit.
_COMMAND_TIMEOUT_IN_SECONDS = 30


@contextlib.contextmanager
def _descriptor_replaced(*, descriptor: int, replacement: int):
    saved = os.dup(descriptor)
    try:
        os.dup2(replacement, descriptor)
        yield
    finally:
        os.dup2(saved, descriptor)
        os.close(saved)


@contextlib.contextmanager
def _streams_to(*, stdout: int, stderr: int):
    with (
        _descriptor_replaced(descriptor=1, replacement=stdout),
        _descriptor_replaced(descriptor=2, replacement=stderr),
    ):
        yield


def _run(script: str) -> None:
    with open_filtered_output() as files:
        subprocess.run(
            ["sh", "-c", script],
            stdout=files.stdout,
            stderr=files.stderr,
            check=True,
            timeout=_COMMAND_TIMEOUT_IN_SECONDS,
        )


def _read_all(descriptor: int) -> bytes:
    os.set_blocking(descriptor, False)
    output = b""
    with contextlib.suppress(BlockingIOError):
        while chunk := os.read(descriptor, 65536):
            output += chunk
    return output


class FilteredOutputTest(unittest.TestCase):
    def open_pipe(self) -> tuple[int, int]:
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        self.addCleanup(os.close, write_end)
        return read_end, write_end

    def open_terminal(self) -> tuple[int, int]:
        """Returns the 2 sides of a pty that changes no byte of its output."""
        terminal_reader, terminal = os.openpty()
        self.addCleanup(os.close, terminal_reader)
        self.addCleanup(os.close, terminal)
        tty.setraw(terminal)
        return terminal_reader, terminal

    def test_writes_the_filtered_output_of_both_streams_to_a_file_in_their_order(self):
        read_end, write_end = self.open_pipe()
        with _streams_to(stdout=write_end, stderr=write_end):
            _run(r'printf "a\033]0;t\007\n"; printf "b\033[6n\n" >&2; printf "c\033[31m\n"')
        self.assertEqual(_read_all(read_end), b"a\nb\nc\x1b[31m\n")

    def test_a_command_with_a_file_for_its_output_has_no_terminal(self):
        read_end, write_end = self.open_pipe()
        with _streams_to(stdout=write_end, stderr=write_end):
            _run("test -t 1 || test -t 2 || echo none")
        self.assertEqual(_read_all(read_end), b"none\n")

    def test_writes_each_stream_to_its_own_file(self):
        stdout_read, stdout_write = self.open_pipe()
        stderr_read, stderr_write = self.open_pipe()
        with _streams_to(stdout=stdout_write, stderr=stderr_write):
            _run(r'printf "out\033]0;t\007\n"; printf "err\033]0;t\007\n" >&2')
        self.assertEqual(_read_all(stdout_read), b"out\n")
        self.assertEqual(_read_all(stderr_read), b"err\n")

    def test_a_command_with_a_terminal_for_its_output_has_a_terminal(self):
        terminal_reader, terminal = self.open_terminal()
        with _streams_to(stdout=terminal, stderr=terminal):
            _run(r'test -t 1 && test -t 2 && printf "a\033]52;c;ZWNobw==\007\033[1A\n"')
        self.assertEqual(_read_all(terminal_reader), b"a\x1b[1A\n" + _RESTORE)

    def test_gives_only_the_stream_with_a_terminal_a_terminal(self):
        terminal_reader, terminal = self.open_terminal()
        read_end, write_end = self.open_pipe()
        with _streams_to(stdout=write_end, stderr=terminal):
            _run("test -t 1 || echo file; test -t 2 && echo terminal >&2")
        self.assertEqual(_read_all(read_end), b"file\n")
        self.assertEqual(_read_all(terminal_reader), b"terminal\n" + _RESTORE)

    def test_the_command_reads_the_size_of_the_terminal_and_each_change_of_it(self):
        terminal_reader, terminal = self.open_terminal()
        termios.tcsetwinsize(terminal, (33, 77))
        # The command changes the size of the terminal of the test itself,
        # so the change comes after the entry has copied the first size.
        # The size is copied when the command writes, so the command writes
        # a dot before each read of the size.
        script = f"""
            stty size <&2
            stty rows 44 cols 88 <{os.ttyname(terminal)}
            attempts=0
            until [ "$(stty size <&2)" = "44 88" ]; do
                attempts=$((attempts + 1))
                [ "$attempts" -lt 1000 ] || exit 1
                printf .
                sleep 0.01
            done
            echo changed
        """
        with _streams_to(stdout=terminal, stderr=terminal):
            _run(script)
        self.assertRegex(_read_all(terminal_reader), rb"^33 77\n\.+changed\n\x1b\[0m\x1b\[\?25h$")

    def test_the_exit_waits_for_a_program_that_keeps_the_files_open(self):
        read_end, write_end = self.open_pipe()
        ready = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ready"
        os.mkfifo(ready)
        # The program in the background writes after the command has stopped,
        # because it waits until the test opens the pipe.
        opener = threading.Thread(target=lambda: ready.open("w").close())
        with _streams_to(stdout=write_end, stderr=write_end), open_filtered_output() as files:
            subprocess.run(
                ["sh", "-c", f"(cat {ready}; echo late) & echo first"],
                stdout=files.stdout,
                stderr=files.stderr,
                check=True,
                timeout=_COMMAND_TIMEOUT_IN_SECONDS,
            )
            opener.start()
        opener.join()
        self.assertEqual(_read_all(read_end), b"first\nlate\n")

    def start_program_that_keeps_the_files_open(self, files) -> subprocess.Popen:
        """Starts a program that ends only after the time that fails a test."""
        program = subprocess.Popen(
            ["sleep", str(_COMMAND_TIMEOUT_IN_SECONDS)], stdout=files.stdout, stderr=files.stderr
        )
        self.addCleanup(program.wait)
        self.addCleanup(program.kill)
        return program

    def test_the_exit_after_an_exception_does_not_wait_for_the_end_of_the_output(self):
        for destination in ("file", "terminal"):
            with self.subTest(destination):
                _, write_end = self.open_pipe() if destination == "file" else self.open_terminal()
                with (
                    _streams_to(stdout=write_end, stderr=write_end),
                    self.assertRaises(KeyboardInterrupt),
                    open_filtered_output() as files,
                ):
                    program = self.start_program_that_keeps_the_files_open(files)
                    raise KeyboardInterrupt
                self.assertIsNone(program.poll())

    def test_an_interrupt_of_the_wait_for_the_end_of_the_output_stops_the_wait(self):
        _, write_end = self.open_pipe()
        join = threading.Thread.join
        earlier_calls = itertools.count()

        def interrupt_first_join(thread, timeout=None):
            if not next(earlier_calls):
                raise KeyboardInterrupt
            join(thread, timeout)

        with (
            _streams_to(stdout=write_end, stderr=write_end),
            self.assertRaises(KeyboardInterrupt),
            open_filtered_output() as files,
        ):
            program = self.start_program_that_keeps_the_files_open(files)
            self.enterContext(mock.patch.object(threading.Thread, "join", interrupt_first_join))
        self.assertIsNone(program.poll())

    def test_writes_all_the_output_of_a_command_that_fills_the_terminal(self):
        terminal_reader, terminal = self.open_terminal()
        expected = b"a" * 200000 + _RESTORE
        received = bytearray()

        def receive():
            while len(received) < len(expected):
                received.extend(os.read(terminal_reader, 65536))

        receiver = threading.Thread(target=receive)
        receiver.start()
        with _streams_to(stdout=terminal, stderr=terminal):
            _run("head -c 200000 /dev/zero | tr '\\0' a")
        receiver.join(_COMMAND_TIMEOUT_IN_SECONDS)
        self.assertEqual(bytes(received), expected)

    def assert_warned_once_of_dropped_output(self, warn) -> None:
        (warning,) = (call.args[0] for call in warn.call_args_list)
        self.assertRegex(
            warning, "^cannot write the output of a command, and drops the rest of it: "
        )

    def test_a_closed_file_gets_a_warning_and_the_command_still_stops(self):
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, write_end)
        os.close(read_end)
        _, stderr_write = self.open_pipe()
        marker = Path(self.enterContext(tempfile.TemporaryDirectory())) / "marker"
        with (
            _streams_to(stdout=write_end, stderr=stderr_write),
            mock.patch.object(filtered_output, "warn") as warn,
        ):
            _run(f"head -c 1000000 /dev/zero | tr '\\0' a; echo more; touch {marker}")
        self.assertTrue(marker.exists())
        self.assert_warned_once_of_dropped_output(warn)

    def test_a_terminal_that_closes_during_the_command_does_not_stop_the_command(self):
        terminal_reader, terminal = os.openpty()
        self.addCleanup(os.close, terminal)
        marker = Path(self.enterContext(tempfile.TemporaryDirectory())) / "marker"
        with (
            mock.patch.object(filtered_output, "warn") as warn,
            _streams_to(stdout=terminal, stderr=terminal),
            open_filtered_output() as files,
        ):
            os.close(terminal_reader)
            subprocess.run(
                ["sh", "-c", f"echo lost; touch {marker}"],
                stdout=files.stdout,
                stderr=files.stderr,
                check=True,
                timeout=_COMMAND_TIMEOUT_IN_SECONDS,
            )
        self.assertTrue(marker.exists())
        self.assert_warned_once_of_dropped_output(warn)

    def test_writes_a_replacement_for_an_incomplete_character_at_the_end(self):
        read_end, write_end = self.open_pipe()
        with _streams_to(stdout=write_end, stderr=write_end):
            _run(r'printf "a\346\227"')
        self.assertEqual(_read_all(read_end), "a\ufffd".encode())

    def run_with_failing_relay(self, script_end: str) -> None:
        _, write_end = self.open_pipe()
        defect = RuntimeError("defect of the filter")
        with (
            mock.patch.object(OutputFilter, "pass_allowed", side_effect=defect),
            _streams_to(stdout=write_end, stderr=write_end),
            open_filtered_output() as files,
        ):
            subprocess.run(
                ["sh", "-c", f"head -c 1000000 /dev/zero | tr '\\0' a; {script_end}"],
                stdout=files.stdout,
                stderr=files.stderr,
                timeout=_COMMAND_TIMEOUT_IN_SECONDS,
                check=True,
            )

    def test_the_exit_raises_the_failure_of_the_relay_and_the_command_does_not_wait(self):
        with self.assertRaisesRegex(
            CommandError,
            r"^cannot relay the output of a command: RuntimeError\('defect of the filter'\)$",
        ):
            self.run_with_failing_relay("true")

    def test_the_exit_warns_of_the_failure_of_the_relay_when_the_command_failed(self):
        with (
            mock.patch.object(filtered_output, "warn") as warn,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            self.run_with_failing_relay("exit 3")
        warn.assert_called_once_with(
            "cannot relay the output of a command: RuntimeError('defect of the filter')"
        )

    def assert_failed_entry_leaves_no_file(self, *, failure_patch, problem: str) -> None:
        _, stdout_write = self.open_pipe()
        _, stderr_write = self.open_pipe()
        descriptors_before = set(os.listdir("/proc/self/fd"))
        with (
            _streams_to(stdout=stdout_write, stderr=stderr_write),
            failure_patch,
            self.assertRaisesRegex(
                CommandError, f"^cannot open the files for the output of a command: {problem}$"
            ),
            open_filtered_output(),
        ):
            self.fail("the entry did not raise")
        self.assertEqual(set(os.listdir("/proc/self/fd")), descriptors_before)

    def test_an_entry_without_the_second_pipe_closes_the_files_that_it_created(self):
        open_pipe = os.pipe
        earlier_calls = itertools.count()

        def open_first_pipe_only():
            if next(earlier_calls):
                raise OSError("no more files")
            return open_pipe()

        self.assert_failed_entry_leaves_no_file(
            failure_patch=mock.patch.object(os, "pipe", open_first_pipe_only),
            problem="no more files",
        )

    def test_an_entry_that_cannot_set_up_its_pty_closes_the_files_that_it_created(self):
        _, terminal = self.open_terminal()
        descriptors_before = set(os.listdir("/proc/self/fd"))
        with (
            _streams_to(stdout=terminal, stderr=terminal),
            mock.patch.object(
                termios, "tcsetattr", side_effect=termios.error(5, "Input/output error")
            ),
            self.assertRaisesRegex(
                CommandError, "^cannot open the files for the output of a command: "
            ),
            open_filtered_output(),
        ):
            self.fail("the entry did not raise")
        self.assertEqual(set(os.listdir("/proc/self/fd")), descriptors_before)

    def test_an_entry_without_the_thread_closes_the_files_that_it_created(self):
        self.assert_failed_entry_leaves_no_file(
            failure_patch=mock.patch(
                "threading.Thread.start", side_effect=RuntimeError("can't start new thread")
            ),
            problem="can't start new thread",
        )

    def test_the_exit_closes_the_files_that_the_entry_created(self):
        _, write_end = self.open_pipe()
        descriptors_before = set(os.listdir("/proc/self/fd"))
        with _streams_to(stdout=write_end, stderr=write_end):
            _run("echo a")
        self.assertEqual(set(os.listdir("/proc/self/fd")), descriptors_before)


if __name__ == "__main__":
    unittest.main()
