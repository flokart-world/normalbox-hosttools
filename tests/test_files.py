import errno
import os
import tempfile
import unittest
from contextlib import contextmanager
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
        with self.assertRaisesRegex(CommandError, "link' must not be a symbolic link"):
            read_regular_file(self.link, limit=3, follow_links=False)

    def test_rejects_a_directory(self):
        with self.assertRaisesRegex(CommandError, "must be a regular file"):
            read_regular_file(self.base, limit=3, follow_links=False)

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

    def make_source(self):
        source = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.base)))
        return source

    def copy(self, source, *, quota=_QUOTA):
        target = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.base)))
        with open_directory(source) as dir_fd:
            copy_directory(dir_fd, source_path=source, target_dir=target, quota=quota)
        return target

    @contextmanager
    def assert_closes_each_descriptor(self):
        """Fails unless the block calls os.open, and each descriptor is closed after the block."""
        real_open = os.open
        descriptors = []

        def open_and_record(*args, **kwargs):
            descriptors.append(real_open(*args, **kwargs))
            return descriptors[-1]

        with mock.patch("os.open", side_effect=open_and_record):
            yield
        self.assertTrue(descriptors)
        for fd in descriptors:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def assert_opened_only_with_o_path(self, open_spy):
        """Fails unless `open_spy` recorded a call of os.open, and each call had O_PATH."""
        flags_of_opens = [call.args[1] for call in open_spy.call_args_list]
        self.assertTrue(flags_of_opens)
        for flags in flags_of_opens:
            self.assertTrue(flags & os.O_PATH)

    @contextmanager
    def path_swapped_after_its_o_path_open(self, path, *, os_open_argument, make):
        """Replaces the entry `path` with the result of `make(path)` during the block.

        `os_open_argument` is the first argument that the tested code gives
        to os.open for the entry. The replacement comes right after the
        first such call that has the flag O_PATH. The test fails when the
        block makes no such call.
        """
        real_open = os.open
        swapped = False

        def open_then_swap(*args, **kwargs):
            nonlocal swapped
            fd = real_open(*args, **kwargs)
            if args[0] == os_open_argument and args[1] & os.O_PATH and not swapped:
                swapped = True
                # A rename also moves a directory that is not empty.
                path.rename(path.with_name("replaced"))
                make(path)
            return fd

        with mock.patch("os.open", side_effect=open_then_swap):
            yield
        self.assertTrue(swapped)

    def test_opens_an_entry_that_is_not_a_regular_file_only_with_o_path(self):
        # A test cannot make a device node without root. A FIFO is another
        # type that the function must refuse.
        fifo = self.base / "fifo"
        os.mkfifo(fifo)
        for follow_links in (False, True):
            with (
                self.subTest(follow_links=follow_links),
                mock.patch("os.open", wraps=os.open) as open_spy,
            ):
                with self.assertRaisesRegex(CommandError, "must be a regular file"):
                    read_regular_file(fifo, limit=3, follow_links=follow_links)
                self.assert_opened_only_with_o_path(open_spy)

    def test_reads_the_file_that_it_checked_when_the_path_is_replaced(self):
        cases = {
            "a FIFO": os.mkfifo,
            "a link": lambda path: path.symlink_to(self.file),
            "another file": lambda path: path.write_bytes(b"new"),
        }
        for label, make in cases.items():
            with self.subTest(label):
                entry = self.make_source() / "entry"
                entry.write_bytes(b"old")
                with self.path_swapped_after_its_o_path_open(
                    entry, os_open_argument=entry, make=make
                ):
                    regular_file = read_regular_file(entry, limit=3, follow_links=False)
                self.assertEqual(regular_file.data, b"old")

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

    def test_closes_each_descriptor_when_a_read_fails(self):
        source = self.make_source()
        (source / "entry").write_bytes(b"data")
        # read_regular_file reads through a reader of os.fdopen, and the
        # copy reads with os.read.
        cases = {
            "a read": (
                "os.fdopen",
                lambda: read_regular_file(source / "entry", limit=4, follow_links=False),
            ),
            "a copy": ("os.read", lambda: self.copy(source)),
        }
        for label, (failing_function, call) in cases.items():
            with (
                self.subTest(label),
                self.assert_closes_each_descriptor(),
                mock.patch(failing_function, side_effect=MemoryError),
                self.assertRaises(MemoryError),
            ):
                call()

    def test_copy_closes_each_descriptor_of_a_tree(self):
        source = self.make_source()
        (source / "a" / "b").mkdir(parents=True)
        (source / "a" / "b" / "file").write_bytes(b"12")
        with self.assert_closes_each_descriptor():
            target = self.copy(source)
        self.assertEqual((target / "a" / "b" / "file").read_bytes(), b"12")

    def test_copy_closes_the_descriptor_of_a_directory_beyond_the_depth_limit(self):
        source = self.make_source()
        (source / "a" / "b").mkdir(parents=True)
        quota = CopyQuota(max_bytes=5, max_entries=4, max_depth=1)
        with (
            self.assert_closes_each_descriptor(),
            self.assertRaisesRegex(CommandError, "deeper than 1"),
        ):
            self.copy(source, quota=quota)

    def test_copy_closes_the_descriptor_of_a_directory_that_it_cannot_list(self):
        source = self.make_source()
        (source / "a").mkdir()
        listings = [["a"], PermissionError(errno.EACCES, "refused")]
        with (
            self.assert_closes_each_descriptor(),
            mock.patch("os.listdir", side_effect=listings),
            self.assertRaisesRegex(CommandError, "cannot copy .*refused"),
        ):
            self.copy(source)

    def test_copy_reports_a_failed_write(self):
        source = self.make_source()
        (source / "file").write_bytes(b"data")
        target = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.base)))
        (target / "file").write_bytes(b"old")
        with (
            open_directory(source) as dir_fd,
            self.assertRaisesRegex(CommandError, f"cannot copy '{source}': "),
        ):
            copy_directory(dir_fd, source_path=source, target_dir=target, quota=_QUOTA)
        self.assertEqual((target / "file").read_bytes(), b"old")

    def test_copy_opens_an_entry_that_is_not_a_file_or_a_directory_only_with_o_path(self):
        source = self.make_source()
        os.mkfifo(source / "entry")
        target = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.base)))
        with open_directory(source) as dir_fd, mock.patch("os.open", wraps=os.open) as open_spy:
            with self.assertRaisesRegex(CommandError, "must be a regular file or a directory"):
                copy_directory(dir_fd, source_path=source, target_dir=target, quota=_QUOTA)
            self.assert_opened_only_with_o_path(open_spy)

    def test_copy_takes_the_entry_that_it_checked_when_the_entry_is_replaced(self):
        cases = {
            "a FIFO": os.mkfifo,
            "a link": lambda path: path.symlink_to(self.file),
            "a directory": lambda path: path.mkdir(),
        }
        for label, make in cases.items():
            with self.subTest(label):
                source = self.make_source()
                (source / "entry").write_bytes(b"old")
                with self.path_swapped_after_its_o_path_open(
                    source / "entry", os_open_argument="entry", make=make
                ):
                    target = self.copy(source)
                self.assertEqual((target / "entry").read_bytes(), b"old")

    def test_copy_takes_the_directory_that_it_checked_when_the_entry_is_replaced(self):
        def make_other_directory(path):
            path.mkdir()
            (path / "file").write_bytes(b"new")

        cases = {
            "a file": lambda path: path.write_bytes(b"new"),
            "a link": lambda path: path.symlink_to(self.base),
            "another directory": make_other_directory,
        }
        for label, make in cases.items():
            with self.subTest(label):
                source = self.make_source()
                (source / "entry").mkdir()
                (source / "entry" / "file").write_bytes(b"old")
                with self.path_swapped_after_its_o_path_open(
                    source / "entry", os_open_argument="entry", make=make
                ):
                    target = self.copy(source)
                self.assertEqual((target / "entry" / "file").read_bytes(), b"old")

    def copy_with_a_failing_open_for_reading(self, open_error):
        """Copies a directory of 1 file, while each os.open without O_PATH raises `open_error`."""
        source = self.make_source()
        (source / "entry").write_bytes(b"data")
        target = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.base)))
        real_open = os.open

        def open_only_with_o_path(*args, **kwargs):
            if args[1] & os.O_PATH:
                return real_open(*args, **kwargs)
            raise open_error

        with (
            open_directory(source) as dir_fd,
            mock.patch("os.open", side_effect=open_only_with_o_path),
        ):
            copy_directory(dir_fd, source_path=source, target_dir=target, quota=_QUOTA)

    def test_copy_reports_an_entry_that_it_cannot_open_without_a_path_in_proc(self):
        open_error = PermissionError(errno.EACCES, "refused", "/proc/self/fd/9")
        with self.assertRaisesRegex(CommandError, "cannot open '.*/entry': refused$"):
            self.copy_with_a_failing_open_for_reading(open_error)

    def test_copy_reports_a_missing_proc(self):
        open_error = FileNotFoundError(errno.ENOENT, "missing", "/proc/self/fd/9")
        with self.assertRaisesRegex(
            CommandError,
            "cannot open '.*/entry': .*/proc/self/fd is missing, and normalbox needs it$",
        ):
            self.copy_with_a_failing_open_for_reading(open_error)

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

    def test_write_without_a_writer_closes_the_descriptor_and_removes_the_new_file(self):
        with (
            self.assert_closes_each_descriptor(),
            mock.patch("os.fdopen", side_effect=MemoryError),
            self.assertRaises(MemoryError),
        ):
            write_atomically("new", path=self.file, mode=0o644)
        self.assertEqual(self.file.read_bytes(), b"abc")
        self.assertEqual(sorted(path.name for path in self.base.iterdir()), ["file", "link"])


if __name__ == "__main__":
    unittest.main()
