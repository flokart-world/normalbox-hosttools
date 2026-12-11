"""Passes the output of a command through the filter of terminal_text.

A command gets a pty in place of a terminal, and a pipe in place of any
other file. So the command still shows the progress that it shows only on a
terminal.
"""

import contextlib
import errno
import os
import selectors
import termios
import threading
import tty
from collections.abc import Iterator
from types import TracebackType
from typing import NamedTuple

from .errors import CommandError
from .log import warn
from .terminal_text import OutputFilter

_STDOUT_FD = 1
_STDERR_FD = 2
_READ_SIZE = 65536
# A command can stop after it changed the colors or hid the cursor. The
# messages that normalbox prints after the command must be visible.
_RESTORE_COLORS_AND_CURSOR = b"\x1b[0m\x1b[?25h"


class _Channel(contextlib.AbstractContextManager["_Channel"]):
    """Carries the output of a command to 1 file of this process.

    The exit closes the 2 sides of the channel.
    """

    def __init__(self, destination: int) -> None:
        self._destination = destination
        self._to_terminal = os.isatty(destination)
        self._destination_failed = False
        self._filter = OutputFilter()
        source, command_side = os.openpty() if self._to_terminal else os.pipe()
        # More than 1 place closes a side. A second close of a descriptor
        # would close another file that has got its number, and a file
        # object closes its descriptor only 1 time.
        self._source = os.fdopen(source, "rb", buffering=0)
        self._command_side = os.fdopen(command_side, "wb", buffering=0)
        try:
            if self._to_terminal:
                self._leave_output_processing_to_destination()
                self._copy_terminal_size()
        except BaseException:
            self._close()
            raise

    @property
    def command_side_fd(self) -> int:
        return self._command_side.fileno()

    def _leave_output_processing_to_destination(self) -> None:
        # The terminal of the destination already changes each line feed to
        # the 2 characters that start a new line. Without this, the pty
        # would change the line feeds first.
        attributes = termios.tcgetattr(self.command_side_fd)
        attributes[tty.OFLAG] &= ~termios.OPOST
        termios.tcsetattr(self.command_side_fd, termios.TCSANOW, attributes)

    def _copy_terminal_size(self) -> None:
        # A closed terminal has no size to copy. The source is the side of
        # the pty that stays open until the output ends.
        with contextlib.suppress(termios.error):
            termios.tcsetwinsize(self._source.fileno(), termios.tcgetwinsize(self._destination))

    def _write(self, output: bytes) -> None:
        if self._destination_failed:
            return
        unwritten = output
        try:
            while unwritten:
                unwritten = unwritten[os.write(self._destination, unwritten) :]
        except OSError as write_error:
            # A write can fail, for example to a closed terminal. The
            # command still runs and must be able to write, so the later
            # output is read and dropped.
            self._destination_failed = True
            warn(f"cannot write the output of a command, and drops the rest of it: {write_error}")

    def _read(self) -> bytes:
        try:
            return os.read(self._source.fileno(), _READ_SIZE)
        except OSError as read_error:
            # Linux reports the end of the output of a pty with this error.
            if self._to_terminal and read_error.errno == errno.EIO:
                return b""
            raise

    def relay(self, *, stop_fd: int) -> None:
        """Relays the output until it ends or until `stop_fd` is readable.

        The output ends when each program that has the command side has
        closed it. The output that is not read when `stop_fd` becomes
        readable is lost.
        """
        with selectors.DefaultSelector() as selector:
            selector.register(self._source, selectors.EVENT_READ)
            selector.register(stop_fd, selectors.EVENT_READ)
            while stop_fd not in {key.fd for key, _ in selector.select()}:
                output = self._read()
                if not output:
                    break
                if self._to_terminal:
                    # The size is copied when the command writes. A progress
                    # display reads the size for each update, and each
                    # update is output, so the display reads a new size for
                    # its next update.
                    self._copy_terminal_size()
                self._write(self._filter.pass_allowed(output))
        self._write(self._filter.finish())
        if self._to_terminal:
            self._write(_RESTORE_COLORS_AND_CURSOR)

    def close_source(self) -> None:
        self._source.close()

    def close_command_side(self) -> None:
        self._command_side.close()

    def _close(self) -> None:
        self._command_side.close()
        self._source.close()

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._close()


class _Relay(contextlib.AbstractContextManager[None]):
    """Relays the output of a channel in a thread, from the entry to the exit.

    The exit waits for the end of the output. When an exception leaves the
    context, the exit stops the relay and does not wait for that end.

    When an exception stopped the relay, the exit raises CommandError, or
    warns when another exception already leaves the context.
    """

    def __init__(self, channel: _Channel) -> None:
        self._channel = channel
        self._failure: BaseException | None = None
        # The thread stops when the write end is closed. A blocked read of
        # the output does not end when another thread closes its file.
        stop_reader, stop_writer = os.pipe()
        self._stop_reader = os.fdopen(stop_reader, "rb", buffering=0)
        self._stop_writer = os.fdopen(stop_writer, "wb", buffering=0)
        self._thread = threading.Thread(target=self._run)

    def _run(self) -> None:
        try:
            self._channel.relay(stop_fd=self._stop_reader.fileno())
        except BaseException as failure:
            self._failure = failure
            # Without a reader, a command that writes more than the pipe or
            # the pty holds would block indefinitely. With the closed
            # source, its write fails.
            self._channel.close_source()

    def _close_stop_pipe(self) -> None:
        self._stop_writer.close()
        self._stop_reader.close()

    def __enter__(self) -> None:
        try:
            self._thread.start()
        except BaseException:
            self._close_stop_pipe()
            raise

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            # The caller has stopped or abandoned the command after an
            # exception, for example at its deadline, and a program that the
            # command left running can keep the files of the output open
            # without an end.
            if exception is None:
                self._thread.join()
        finally:
            # An interrupt of the wait above also arrives here.
            self._stop_writer.close()
            self._thread.join()
            self._stop_reader.close()
        if self._failure is None:
            return
        problem = f"cannot relay the output of a command: {self._failure!r}"
        # The exception that already leaves the context tells why the
        # command stopped, for example at its deadline.
        if exception is not None:
            warn(problem)
            return
        raise CommandError(problem)


class CommandOutputFiles(NamedTuple):
    """The file descriptors that a command must write its output to."""

    stdout: int
    stderr: int


@contextlib.contextmanager
def open_filtered_output() -> Iterator[CommandOutputFiles]:
    """Yields the file descriptors that a command must write its output to.

    In the context, threads write what passes the filter of that output to
    the standard output and to the standard error of this process. The
    exit waits until each program that has the file descriptors has closed
    them, as a filter in a pipeline of a shell does. When an exception
    leaves the context, the exit does not wait, and the output that the
    threads have not read is lost.

    Raises CommandError when it cannot create the files, when it cannot
    start a thread, and at the exit when a thread failed.
    """
    with contextlib.ExitStack() as resources:
        channels: list[_Channel] = []
        try:
            try:
                stdout_channel = resources.enter_context(_Channel(_STDOUT_FD))
                channels.append(stdout_channel)
                # The 2 streams keep their order in a shared file only when
                # the command writes both to 1 file.
                if os.path.sameopenfile(_STDOUT_FD, _STDERR_FD):
                    stderr_channel = stdout_channel
                else:
                    stderr_channel = resources.enter_context(_Channel(_STDERR_FD))
                    channels.append(stderr_channel)
                for channel in channels:
                    resources.enter_context(_Relay(channel))
            except (OSError, termios.error, RuntimeError) as open_error:
                raise CommandError(
                    f"cannot open the files for the output of a command: {open_error}"
                ) from None
            yield CommandOutputFiles(
                stdout=stdout_channel.command_side_fd, stderr=stderr_channel.command_side_fd
            )
        finally:
            # The output ends only after this process has also closed the
            # files of the command, and the exit of a relay can wait for
            # that end.
            for channel in channels:
                channel.close_command_side()
