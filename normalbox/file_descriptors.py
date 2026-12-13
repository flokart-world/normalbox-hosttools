"""Creates file objects that own file descriptors."""

import io
import os


def _wrap_descriptor(fd: int, mode: str) -> io.FileIO:
    try:
        return io.FileIO(fd, mode)
    except BaseException:
        # FileIO does not close a descriptor that it did not open when its
        # creation fails (the label `error` of _io_FileIO___init___impl in
        # Modules/_io/fileio.c of CPython 3.13.5).
        os.close(fd)
        raise


def wrap_descriptor_pair(read_fd: int, write_fd: int) -> tuple[io.FileIO, io.FileIO]:
    """Returns unbuffered file objects that own `read_fd` and `write_fd`.

    When a file object cannot be created, closes `read_fd` and `write_fd`,
    and raises the exception that the creation raised.
    """
    try:
        reader = _wrap_descriptor(read_fd, "rb")
    except BaseException:
        os.close(write_fd)
        raise
    try:
        return reader, _wrap_descriptor(write_fd, "wb")
    except BaseException:
        reader.close()
        raise
