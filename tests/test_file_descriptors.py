import os
import tempfile
import unittest

from normalbox.file_descriptors import wrap_descriptor_pair


class FileDescriptorsTest(unittest.TestCase):
    def assert_closed(self, fd):
        with self.assertRaises(OSError):
            os.fstat(fd)

    def open_directory(self):
        # A file object cannot be created for a directory.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return os.open(directory.name, os.O_RDONLY)

    def test_the_file_objects_own_the_descriptors(self):
        read_fd, write_fd = os.pipe()
        reader, writer = wrap_descriptor_pair(read_fd, write_fd)
        with reader, writer:
            self.assertEqual((reader.fileno(), writer.fileno()), (read_fd, write_fd))
            writer.write(b"x")
            self.assertEqual(reader.read(1), b"x")
        self.assert_closed(read_fd)
        self.assert_closed(write_fd)

    def test_closes_the_2_descriptors_when_the_reader_cannot_be_created(self):
        unused_read_fd, write_fd = os.pipe()
        os.close(unused_read_fd)
        directory_fd = self.open_directory()
        with self.assertRaises(IsADirectoryError):
            wrap_descriptor_pair(directory_fd, write_fd)
        self.assert_closed(directory_fd)
        self.assert_closed(write_fd)

    def test_closes_the_2_descriptors_when_the_writer_cannot_be_created(self):
        read_fd, unused_write_fd = os.pipe()
        os.close(unused_write_fd)
        directory_fd = self.open_directory()
        with self.assertRaises(IsADirectoryError):
            wrap_descriptor_pair(read_fd, directory_fd)
        self.assert_closed(read_fd)
        self.assert_closed(directory_fd)


if __name__ == "__main__":
    unittest.main()
