"""Sends and receives the messages of the DevTools protocol on the pipe of Chrome."""

import contextlib
import json
from collections.abc import Callable, Iterator
from io import BufferedReader, BufferedWriter

# Chrome ends each message on the pipe with a NUL byte
# (--remote-debugging-pipe in the Chromium source).
_MESSAGE_END = b"\0"
_READ_SIZE = 65536

Message = dict
ReplyHandler = Callable[[Message], None]


class Connection:
    """A connection to Chrome that matches each reply to the handler of its command."""

    def __init__(self, from_chrome: BufferedReader, to_chrome: BufferedWriter) -> None:
        self._from_chrome = from_chrome
        self._to_chrome = to_chrome
        self._last_id = 0
        self._reply_handlers: dict[int, ReplyHandler] = {}

    def _close(self) -> None:
        """Closes both ends of the pipe.

        Chrome 158 on Linux exited when the input of its pipe ended, so the
        connection closes the pipe only after Chrome has closed its end.
        """
        self._from_chrome.close()
        # The buffer can hold a message that Chrome did not read, and the
        # flush of the close fails then.
        with contextlib.suppress(BrokenPipeError):
            self._to_chrome.close()

    def send(
        self,
        method: str,
        params: Message | None = None,
        *,
        session: str | None = None,
        then: ReplyHandler,
    ) -> None:
        """Sends a command, and calls `then` with the reply when it arrives.

        Raises BrokenPipeError after it closes the pipe, when Chrome has closed
        its end, and OSError when the pipe cannot be written.
        """
        self._last_id += 1
        message: Message = {"id": self._last_id, "method": method, "params": params or {}}
        if session is not None:
            message["sessionId"] = session
        self._reply_handlers[self._last_id] = then
        try:
            self._to_chrome.write(json.dumps(message).encode() + _MESSAGE_END)
            self._to_chrome.flush()
        except BrokenPipeError:
            self._close()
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
