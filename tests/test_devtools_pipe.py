import unittest
from unittest import mock

from normalbox.devtools_pipe import Connection


class ConnectionTest(unittest.TestCase):
    def test_closes_the_pipe_when_chrome_has_closed_its_end(self):
        from_chrome = mock.Mock()
        # The close flushes the message that Chrome did not read, and the
        # flush fails again.
        to_chrome = mock.Mock(
            **{"flush.side_effect": BrokenPipeError(), "close.side_effect": BrokenPipeError()}
        )
        with self.assertRaises(BrokenPipeError):
            Connection(from_chrome, to_chrome).send("Browser.close", then=mock.Mock())
        from_chrome.close.assert_called_once_with()
        to_chrome.close.assert_called_once_with()

    def test_keeps_the_pipe_open_after_another_error_of_a_write(self):
        from_chrome = mock.Mock()
        to_chrome = mock.Mock(**{"flush.side_effect": OSError("write failed")})
        with self.assertRaises(OSError):
            Connection(from_chrome, to_chrome).send("Browser.close", then=mock.Mock())
        from_chrome.close.assert_not_called()
        to_chrome.close.assert_not_called()
