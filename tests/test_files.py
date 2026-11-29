import os
import tempfile
import unittest
from pathlib import Path

from normalbox.errors import CommandError
from normalbox.files import (
    differs_from_real_path,
    make_private_directory,
    open_directory,
    read_regular_file,
    write_atomically,
)


class FilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.file = self.base / "file"
        self.file.write_bytes(b"abc")
        self.link = self.base / "link"
        self.link.symlink_to(self.file)

    def test_detects_a_link_in_the_path(self):
        self.assertFalse(differs_from_real_path(self.file))
        self.assertTrue(differs_from_real_path(self.link))
        self.assertTrue(differs_from_real_path(self.link / "x"))

    def test_reads_a_file_up_to_the_limit(self):
        regular_file = read_regular_file(self.file, limit=3, follow_links=False)
        self.assertEqual(regular_file.data, b"abc")
        self.assertEqual(regular_file.status.st_size, 3)
        with self.assertRaisesRegex(CommandError, "larger than 2 bytes"):
            read_regular_file(self.file, limit=2, follow_links=False)

    def test_follows_a_link_only_when_asked(self):
        self.assertEqual(read_regular_file(self.link, limit=3, follow_links=True).data, b"abc")
        with self.assertRaisesRegex(CommandError, "link must not be a symbolic link"):
            read_regular_file(self.link, limit=3, follow_links=False)

    def test_opens_a_relative_path_in_the_directory(self):
        dir_fd = os.open(self.base, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, dir_fd)
        regular_file = read_regular_file(Path("file"), limit=3, follow_links=False, dir_fd=dir_fd)
        self.assertEqual(regular_file.data, b"abc")

    def test_open_directory_refuses_a_link(self):
        linked_dir = self.base / "linked-dir"
        linked_dir.symlink_to(self.base)
        with (
            self.assertRaisesRegex(CommandError, "must be a directory and not a symbolic link"),
            open_directory(linked_dir),
        ):
            pass

    def test_open_directory_reports_a_missing_directory(self):
        with self.assertRaisesRegex(CommandError, "cannot open"), open_directory(self.base / "x"):
            pass

    def test_open_directory_closes_the_descriptor(self):
        with open_directory(self.base) as dir_fd:
            os.fstat(dir_fd)
        with self.assertRaises(OSError):
            os.fstat(dir_fd)

    def test_rejects_a_fifo_without_waiting(self):
        fifo = self.base / "fifo"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(CommandError, "must be a regular file"):
            read_regular_file(fifo, limit=3, follow_links=False)

    def test_private_directory_is_created_or_restricted(self):
        # The umask must not remove the bits, or the test passes without
        # the chmod.
        self.addCleanup(os.umask, os.umask(0o022))
        created = self.base / "a" / "b"
        make_private_directory(created)
        existing = self.base / "existing"
        existing.mkdir()
        os.chmod(existing, 0o755)
        make_private_directory(existing)
        for path in (created, existing):
            with self.subTest(path.name):
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o700)

    def test_write_replaces_the_file_with_the_mode(self):
        old_umask = os.umask(0o077)
        self.addCleanup(os.umask, old_umask)
        write_atomically(self.file, "new", mode=0o644)
        self.assertEqual(self.file.read_text(), "new")
        self.assertEqual(os.stat(self.file).st_mode & 0o777, 0o644)
        self.assertEqual(sorted(path.name for path in self.base.iterdir()), ["file", "link"])

    def test_failed_write_keeps_the_old_file(self):
        with self.assertRaises(TypeError):
            write_atomically(self.file, b"bytes", mode=0o644)
        self.assertEqual(self.file.read_bytes(), b"abc")
        self.assertEqual(sorted(path.name for path in self.base.iterdir()), ["file", "link"])


if __name__ == "__main__":
    unittest.main()
