import errno
import fcntl
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox import ports
from normalbox.errors import CommandError


class ReservePortTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()

    def reserve(self, name):
        return ports.reserve_port(hosttools_state_dir=self.base, name=name)

    def test_reads_the_state_under_the_reservation_lock(self):
        events = []
        real_flock = fcntl.flock
        real_read_port = ports._read_port

        def flock(lock_file, operation):
            events.append(("flock", Path(lock_file.name).name, operation))
            real_flock(lock_file, operation)

        def read_port(path):
            events.append(("read", path.name))
            return real_read_port(path)

        with (
            mock.patch("normalbox.ports.fcntl.flock", side_effect=flock),
            mock.patch("normalbox.ports._read_port", side_effect=read_port),
        ):
            self.reserve("my-ws")
        self.assertEqual(events[0], ("flock", "port.lock", fcntl.LOCK_EX))
        self.assertIn(("read", "port"), events[1:])

    def test_skips_a_port_in_use(self):
        def make_probe(*_):
            probe = mock.MagicMock()

            def bind(address):
                if address[1] == 47100:
                    raise OSError(errno.EADDRINUSE, "in use")

            probe.__enter__.return_value.bind.side_effect = bind
            return probe

        with mock.patch("normalbox.ports.socket.socket", side_effect=make_probe):
            self.assertEqual(self.reserve("my-ws"), 47101)

    def test_reports_an_unreadable_port_file(self):
        (self.base / "my-ws" / "port").mkdir(parents=True)
        with self.assertRaisesRegex(CommandError, "cannot read .*port"):
            self.reserve("my-ws")

    def test_reports_a_failed_probe(self):
        probe = mock.MagicMock()
        probe.__enter__.return_value.bind.side_effect = OSError(errno.EACCES, "denied")
        with (
            mock.patch("normalbox.ports.socket.socket", return_value=probe),
            self.assertRaisesRegex(CommandError, "cannot probe port 47100"),
        ):
            self.reserve("my-ws")

    def test_keeps_the_port_and_does_not_share_it(self):
        port = self.reserve("my-ws")
        self.assertIn(port, range(47100, 48000))
        self.assertEqual(self.reserve("my-ws"), port)
        self.assertNotEqual(self.reserve("other"), port)

    def test_rejects_invalid_port_files(self):
        other_file = self.base / "other" / "port"
        own_file = self.base / "my-ws" / "port"
        cases = {
            "own file not a number": (own_file, b"x\n"),
            "own file out of range": (own_file, b"80\n"),
            "own file not UTF-8": (own_file, b"\xff\n"),
            "own file with a digit that int rejects": (own_file, "4710\u00b2\n".encode()),
            "file of another workspace": (other_file, b"x\n"),
        }
        for label, (path, data) in cases.items():
            with self.subTest(label):
                for stale in (own_file, other_file):
                    stale.unlink(missing_ok=True)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                with self.assertRaisesRegex(CommandError, "must hold a port in 47100-47999"):
                    self.reserve("my-ws")

    def test_reports_no_free_port(self):
        with (
            mock.patch("normalbox.ports._is_free", return_value=False),
            self.assertRaisesRegex(CommandError, "no free port in 47100-47999"),
        ):
            self.reserve("my-ws")


if __name__ == "__main__":
    unittest.main()
