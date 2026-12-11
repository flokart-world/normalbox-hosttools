import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox.errors import CommandError
from normalbox.files import (
    CopyQuota,
    copy_directory,
    differs_from_real_path,
    make_private_directory,
    open_directory,
    read_regular_file,
    write_atomically,
)

_QUOTA = CopyQuota(max_bytes=1024, max_entries=10, max_depth=4)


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

    def make_source(self):
        source = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.base)))
        return source

    def copy(self, source, *, quota=_QUOTA):
        target = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.base)))
        with open_directory(source) as dir_fd:
            copy_directory(dir_fd, source_path=source, target_dir=target, quota=quota)
        return target

    def test_copies_files_and_directories_with_their_modes(self):
        source = self.make_source()
        (source / "sub").mkdir()
        (source / "start.sh").write_text("echo start\n")
        os.chmod(source / "start.sh", 0o750)
        (source / "sub" / "data").write_bytes(b"data")
        os.chmod(source / "sub", 0o751)
        target = self.copy(source)
        self.assertEqual((target / "start.sh").read_text(), "echo start\n")
        self.assertEqual((target / "sub" / "data").read_bytes(), b"data")
        self.assertEqual(os.stat(target / "start.sh").st_mode & 0o777, 0o750)
        self.assertEqual(os.stat(target / "sub").st_mode & 0o777, 0o751)

    def test_copy_rejects_entries_that_are_not_files_or_directories(self):
        cases = {
            "a link to a file": lambda path: path.symlink_to(self.file),
            "a link to a directory": lambda path: path.symlink_to(self.base),
            "a FIFO": os.mkfifo,
        }
        for label, make in cases.items():
            with self.subTest(label):
                source = self.make_source()
                (source / "sub").mkdir()
                make(source / "sub" / "entry")
                with self.assertRaisesRegex(
                    CommandError, r"sub/entry' must be a regular file or a directory"
                ):
                    self.copy(source)

    def test_copy_takes_a_tree_at_its_limits(self):
        source = self.make_source()
        (source / "a" / "b").mkdir(parents=True)
        (source / "a" / "b" / "file").write_bytes(b"12")
        (source / "file").write_bytes(b"345")
        target = self.copy(source, quota=CopyQuota(max_bytes=5, max_entries=4, max_depth=2))
        self.assertEqual((target / "a" / "b" / "file").read_bytes(), b"12")

    def test_copy_rejects_a_tree_beyond_its_limits(self):
        source = self.make_source()
        (source / "a" / "b").mkdir(parents=True)
        (source / "a" / "b" / "file").write_bytes(b"12")
        (source / "file").write_bytes(b"345")
        cases = {
            "bytes": (CopyQuota(max_bytes=4, max_entries=4, max_depth=2), "larger than 4 bytes"),
            "entries": (CopyQuota(max_bytes=5, max_entries=3, max_depth=2), "more than 3"),
            "depth": (CopyQuota(max_bytes=5, max_entries=4, max_depth=1), "deeper than 1"),
        }
        for label, (quota, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                self.copy(source, quota=quota)

    def test_copy_reports_a_failed_write(self):
        source = self.make_source()
        (source / "file").write_bytes(b"data")
        target = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.base)))
        (target / "file").write_bytes(b"old")
        with (
            open_directory(source) as dir_fd,
            self.assertRaisesRegex(CommandError, f"cannot copy {source}: "),
        ):
            copy_directory(dir_fd, source_path=source, target_dir=target, quota=_QUOTA)
        self.assertEqual((target / "file").read_bytes(), b"old")

    def copy_with_a_swap_after_the_lstat(self, *, make, reported):
        # The lstat of the copy reports `reported`, as it would before the
        # entry is replaced.
        source = self.make_source()
        make(source / "entry")
        real_stat = os.stat

        def stat_before_the_swap(path, *args, **kwargs):
            if path == "entry":
                return real_stat(reported)
            return real_stat(path, *args, **kwargs)

        with mock.patch("os.stat", side_effect=stat_before_the_swap):
            self.copy(source)

    def test_copy_checks_an_entry_again_after_it_opens_it(self):
        cases = {
            "a link that was a file": (
                lambda path: path.symlink_to(self.file),
                self.file,
                "cannot open .*entry",
            ),
            "a FIFO that was a file": (
                os.mkfifo,
                self.file,
                "entry' must be a regular file or a directory",
            ),
            "a file that was a directory": (
                lambda path: path.write_bytes(b"x"),
                self.base,
                "cannot open .*entry",
            ),
            "a link that was a directory": (
                lambda path: path.symlink_to(self.base),
                self.base,
                "cannot open .*entry",
            ),
        }
        for label, (make, reported, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                self.copy_with_a_swap_after_the_lstat(make=make, reported=reported)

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
        write_atomically("new", path=self.file, mode=0o644)
        self.assertEqual(self.file.read_text(), "new")
        self.assertEqual(os.stat(self.file).st_mode & 0o777, 0o644)
        self.assertEqual(sorted(path.name for path in self.base.iterdir()), ["file", "link"])

    def test_failed_write_keeps_the_old_file(self):
        with self.assertRaises(TypeError):
            write_atomically(b"bytes", path=self.file, mode=0o644)
        self.assertEqual(self.file.read_bytes(), b"abc")
        self.assertEqual(sorted(path.name for path in self.base.iterdir()), ["file", "link"])


if __name__ == "__main__":
    unittest.main()
