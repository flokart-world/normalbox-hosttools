"""Sends and receives the messages of the DevTools protocol on the pipe of Chrome."""

import contextlib
import json
import threading
from collections.abc import Callable, Iterator
from io import BufferedReader, BufferedWriter
from typing import Protocol

# Chrome ends each message on the pipe with a NUL byte
# (--remote-debugging-pipe in the Chromium source).
_MESSAGE_END = b"\0"
_READ_SIZE = 65536

Message = dict
ReplyHandler = Callable[[Message], None]


class CommandSender(Protocol):
    """A callable with the parameters of Connection.send, such as the send of a Connection."""

    def __call__(
        self, method: str, params: Message | None = None, *, then: ReplyHandler
    ) -> None: ...


class Connection:
    """A connection to Chrome that matches each reply to the handler of its command.

    1 thread reads the connection, and any thread can send a command.
    """

    def __init__(self, from_chrome: BufferedReader, to_chrome: BufferedWriter) -> None:
        self._from_chrome = from_chrome
        self._to_chrome = to_chrome
        self._last_id = 0
        # A send adds a handler and the reading thread removes it. Each of
        # them is 1 operation on the dict, and such an operation is atomic, so
        # the dict needs no lock.
        self._reply_handlers: dict[int, ReplyHandler] = {}
        # The lock prevents the bytes of 2 commands from interleaving on the
        # pipe, and guards _last_id and _refuses_commands.
        self._send_lock = threading.Lock()
        self._refuses_commands = False

    def _close(self) -> None:
        """Closes both ends of the pipe at the end of a reading method.

        The end that the reading thread reads closes first, because the close
        of the other end waits until a write of another thread ends.

        Chrome 158 on Linux exited when the input of its pipe ended, so the
        connection closes the pipe only after Chrome has closed the end that
        it writes.
        """
        self._from_chrome.close()
        with self._send_lock:
            self._refuses_commands = True
            # The buffer can hold a message that Chrome did not read, and the
            # flush of the close fails then.
            with contextlib.suppress(BrokenPipeError):
                self._to_chrome.close()

    def send(
        self,
        method: str,
        params: Message | None = None,
        *,
        then: ReplyHandler,
    ) -> None:
        """Sends a command, and calls `then` in the reading thread with the reply when it arrives.

        Raises BrokenPipeError when the connection is closed, or when Chrome
        has closed the end that it reads. After the second case, the connection refuses each
        command with BrokenPipeError. Raises OSError when the pipe cannot be
        written.
        """
        # A write to a full pipe holds the lock until Chrome reads, and a send
        # of the reading thread waits for the lock meanwhile. Chrome 158 on
        # Linux read the pipe while its own writes to the pipe waited, so the
        # wait ends also when the reading thread waits. Chrome read 20000
        # commands while nothing read its replies.
        with self._send_lock:
            if self._refuses_commands:
                raise BrokenPipeError("the pipe to Chrome is broken or closed")
            self._last_id += 1
            message: Message = {"id": self._last_id, "method": method, "params": params or {}}
            self._reply_handlers[self._last_id] = then
            try:
                self._to_chrome.write(json.dumps(message).encode() + _MESSAGE_END)
                self._to_chrome.flush()
            except BrokenPipeError:
                self._refuses_commands = True
                raise

    def _read_messages(self) -> Iterator[bytes]:
        """Yields each message of the pipe until the pipe ends.

        Raises OSError when the pipe cannot be read.
        """
        pending = b""
        while chunk := self._from_chrome.read1(_READ_SIZE):
            *raw_messages, pending = (pending + chunk).split(_MESSAGE_END)
            yield from raw_messages

    def _handle_reply(self, reply: Message) -> None:
        self._reply_handlers.pop(reply["id"])(reply)

    def dispatch_until_end(self, on_event: Callable[[Message], None]) -> None:
        """Calls the handler that `send` registered for each reply, and `on_event` for each event.

        Reads until the pipe ends, and then closes the pipe.

        Raises OSError when the pipe cannot be read, and ValueError when a
        message is not JSON.
        """
        for raw in self._read_messages():
            message = json.loads(raw)
            if "id" in message:
                self._handle_reply(message)
            else:
                on_event(message)
        self._close()

    def drain_until_end(self) -> None:
        """Calls the handler that `send` registered for each reply, and drops the other messages.

        Reads until the pipe ends, and then closes the pipe. A message that is
        not a JSON object is dropped too.

        Raises OSError when the pipe cannot be read.
        """
        for raw in self._read_messages():
            # The drain can follow a failure of dispatch_until_end, which a
            # message that is not JSON can cause.
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if isinstance(message, dict) and "id" in message:
                self._handle_reply(message)
        self._close()
