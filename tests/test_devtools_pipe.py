import threading
import unittest
from unittest import mock

from normalbox.devtools_pipe import Connection

_TIMEOUT_IN_SEC = 5


class ConnectionTest(unittest.TestCase):
    def test_a_send_that_finds_the_pipe_broken_leaves_the_close_to_the_reading_thread(self):
        from_chrome = mock.Mock(**{"read1.return_value": b""})
        # The close flushes the message that Chrome did not read, and the
        # flush fails again.
        to_chrome = mock.Mock(
            **{"flush.side_effect": BrokenPipeError(), "close.side_effect": BrokenPipeError()}
        )
        connection = Connection(from_chrome=from_chrome, to_chrome=to_chrome)
        with self.assertRaises(BrokenPipeError):
            connection.send("Browser.close", then=mock.Mock())
        # Another thread can be reading the pipe.
        from_chrome.close.assert_not_called()
        to_chrome.close.assert_not_called()
        connection.drain_until_end()
        from_chrome.close.assert_called_once_with()
        to_chrome.close.assert_called_once_with()

    def test_refuses_a_command_after_finish_sending_and_keeps_the_reading_end_open(self):
        from_chrome = mock.Mock(**{"read1.return_value": b""})
        to_chrome = mock.Mock()
        connection = Connection(from_chrome=from_chrome, to_chrome=to_chrome)
        connection.finish_sending()
        to_chrome.close.assert_called_once_with()
        from_chrome.close.assert_not_called()
        with self.assertRaises(BrokenPipeError):
            connection.send("Browser.close", then=mock.Mock())
        to_chrome.write.assert_not_called()
        connection.drain_until_end()
        from_chrome.close.assert_called_once_with()

    def test_the_sending_end_closes_also_when_its_flush_fails(self):
        to_chrome = mock.Mock(**{"close.side_effect": OSError("flush failed")})
        connection = Connection(from_chrome=mock.Mock(), to_chrome=to_chrome)
        connection.finish_sending()
        with self.assertRaises(BrokenPipeError):
            connection.send("Browser.close", then=mock.Mock())

    def test_the_end_of_the_pipe_closes_the_pipe(self):
        from_chrome = mock.Mock(**{"read1.return_value": b""})
        to_chrome = mock.Mock()
        Connection(from_chrome=from_chrome, to_chrome=to_chrome).drain_until_end()
        from_chrome.close.assert_called_once_with()
        to_chrome.close.assert_called_once_with()

    def test_reads_and_closes_its_end_while_another_thread_waits_to_write(self):
        write_waits = threading.Event()
        chrome_reads = threading.Event()

        def wait_for_chrome():
            write_waits.set()
            # The write waits longer than the test, so that the test fails
            # when the reading thread waits for the write.
            chrome_reads.wait(2 * _TIMEOUT_IN_SEC)

        input_closed = threading.Event()
        from_chrome = mock.Mock(
            **{"read1.side_effect": [b'{"id": 1}\0', b""], "close.side_effect": input_closed.set}
        )
        to_chrome = mock.Mock()
        connection = Connection(from_chrome=from_chrome, to_chrome=to_chrome)
        replied = threading.Event()
        connection.send("Target.getTargets", then=lambda reply: replied.set())
        # The next command fills the pipe.
        to_chrome.flush.side_effect = wait_for_chrome
        sending_thread = threading.Thread(
            target=connection.send, args=("Browser.close",), kwargs={"then": mock.Mock()}
        )
        reading_thread = threading.Thread(target=connection.dispatch_until_end, args=(mock.Mock(),))
        self.addCleanup(sending_thread.join, _TIMEOUT_IN_SEC)
        self.addCleanup(reading_thread.join, _TIMEOUT_IN_SEC)
        # The cleanups run in reverse order, so the write ends first.
        self.addCleanup(chrome_reads.set)
        sending_thread.start()
        self.assertTrue(write_waits.wait(_TIMEOUT_IN_SEC))
        reading_thread.start()
        self.assertTrue(replied.wait(_TIMEOUT_IN_SEC))
        self.assertTrue(input_closed.wait(_TIMEOUT_IN_SEC))

    def test_refuses_a_command_after_a_write_finds_the_pipe_broken(self):
        from_chrome = mock.Mock()
        to_chrome = mock.Mock(**{"flush.side_effect": BrokenPipeError()})
        connection = Connection(from_chrome=from_chrome, to_chrome=to_chrome)
        with self.assertRaises(BrokenPipeError):
            connection.send("Browser.close", then=mock.Mock())
        to_chrome.write.reset_mock()
        with self.assertRaises(BrokenPipeError):
            connection.send("Browser.close", then=mock.Mock())
        to_chrome.write.assert_not_called()

    def test_keeps_the_pipe_open_after_another_error_of_a_write(self):
        from_chrome = mock.Mock()
        to_chrome = mock.Mock(**{"flush.side_effect": OSError("write failed")})
        with self.assertRaises(OSError):
            Connection(from_chrome=from_chrome, to_chrome=to_chrome).send(
                "Browser.close", then=mock.Mock()
            )
        from_chrome.close.assert_not_called()
        to_chrome.close.assert_not_called()
