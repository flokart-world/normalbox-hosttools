import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox import writable_bind_sources
from normalbox.errors import CommandError

_OPEN_MODE = 0o40755
_PRIVATE_MODE = 0o40700
_NO_FLAGS = 0
_SAFE_FLAGS = os.ST_NOSUID | os.ST_NODEV


def _patch_mount_flags(flags):
    return mock.patch.object(
        writable_bind_sources.os, "statvfs", return_value=mock.Mock(f_flag=flags)
    )


def _patch_statuses(read_status):
    return mock.patch.object(
        Path, "stat", autospec=True, side_effect=lambda path, **options: read_status(path)
    )


def _status(*, mode, uid=None):
    return mock.Mock(st_mode=mode, st_uid=os.geteuid() if uid is None else uid)


class CheckWritableBindSourceTest(unittest.TestCase):
    # A test cannot give an open mode to each directory above a temporary
    # directory, so these tests replace the read of the modes.
    def check_on_host(self, source, *, flags, private=(), owner=None):
        """Checks `source` on a host where only the paths in `private` have the private mode."""

        def read_status(path):
            return _status(mode=_PRIVATE_MODE if str(path) in private else _OPEN_MODE, uid=owner)

        with _patch_mount_flags(flags), _patch_statuses(read_status):
            writable_bind_sources.check_writable_bind_source(Path(source))

    def check_below_ancestors_with_mode(self, mode):
        with _patch_mount_flags(_NO_FLAGS), _patch_statuses(lambda path: _status(mode=mode)):
            writable_bind_sources.check_writable_bind_source(Path("/home/user/ws"))

    def test_refuses_a_path_that_another_user_can_reach(self):
        with self.assertRaisesRegex(
            CommandError, "^another user of the host can reach '/home/user/ws', and "
        ):
            self.check_on_host("/home/user/ws", flags=_NO_FLAGS)

    def test_accepts_a_path_below_a_directory_without_access_of_the_group_and_the_others(self):
        for private in ("/home/user", "/home"):
            with self.subTest(private=private):
                self.check_on_host("/home/user/ws", flags=_NO_FLAGS, private={private})

    def test_accepts_modes_that_give_access_only_to_the_owner(self):
        for mode in (0o40700, 0o40500, 0o41700):
            with self.subTest(mode=oct(mode)):
                self.check_below_ancestors_with_mode(mode)

    def test_refuses_modes_that_give_access_to_the_group_or_to_the_others(self):
        for mode in (0o40750, 0o40710, 0o40701, 0o40704):
            with self.subTest(mode=oct(mode)), self.assertRaises(CommandError):
                self.check_below_ancestors_with_mode(mode)

    def test_accepts_a_path_below_a_private_directory_of_root(self):
        self.check_on_host("/root/ws", flags=_NO_FLAGS, private={"/root"}, owner=0)

    def test_refuses_a_path_below_a_private_directory_of_another_user(self):
        another_uid = os.geteuid() + 1
        with self.assertRaises(CommandError):
            self.check_on_host(
                "/run/dockerbot/ws", flags=_NO_FLAGS, private={"/run/dockerbot"}, owner=another_uid
            )

    def test_the_mode_of_the_path_does_not_count(self):
        with self.assertRaises(CommandError):
            self.check_on_host("/home/user/ws", flags=_NO_FLAGS, private={"/home/user/ws"})

    def test_accepts_a_file_system_with_nosuid_and_nodev(self):
        self.check_on_host("/run/dockerbot/ws", flags=_SAFE_FLAGS)

    def test_refuses_a_file_system_that_lacks_nosuid_or_nodev(self):
        for flags in (os.ST_NOSUID, os.ST_NODEV):
            with self.subTest(flags=flags), self.assertRaises(CommandError):
                self.check_on_host("/run/dockerbot/ws", flags=flags)

    def test_checks_the_target_of_a_symbolic_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            (base / "private").mkdir()
            (base / "open" / "ws").mkdir(parents=True)
            link = base / "private" / "ws"
            link.symlink_to(base / "open" / "ws")
            target = re.escape(str(base / "open" / "ws"))
            with self.assertRaisesRegex(
                CommandError, f"^another user of the host can reach '{target}', and "
            ):
                self.check_on_host(link, flags=_NO_FLAGS, private={str(base / "private")})
            self.check_on_host(link, flags=_NO_FLAGS, private={str(base / "open")})

    def test_reports_a_path_that_cannot_be_read(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            self.assertRaisesRegex(CommandError, "^cannot check '.*/missing': "),
        ):
            writable_bind_sources.check_writable_bind_source(Path(tmp) / "missing")

    def test_accepts_a_path_below_a_real_private_directory(self):
        # mkdtemp gives the directory to the user with the mode 0700.
        with tempfile.TemporaryDirectory() as tmp, _patch_mount_flags(_NO_FLAGS):
            source = Path(tmp) / "ws"
            source.mkdir(mode=0o755)
            writable_bind_sources.check_writable_bind_source(source)


if __name__ == "__main__":
    unittest.main()
