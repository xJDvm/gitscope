"""Non-blocking, type-checked reads of files inside a git directory.

A FIFO or device in place of a regular file would block a plain ``open`` until
a writer appears. Every file the reader opens is therefore opened with
``O_NONBLOCK`` and its type is checked on the same descriptor that is read, so
the type and the bytes refer to one file with no window between the check and
the read.
"""

import os
import stat
from typing import BinaryIO


class NotRegularFileError(OSError):
    """A path was opened successfully but does not name a regular file."""


def open_regular(path: os.PathLike[str]) -> BinaryIO:
    """Open a regular file for binary reading without blocking on special files.

    Args:
        path: File to open.

    Returns:
        A binary handle on the file. The caller closes it.

    Raises:
        FileNotFoundError: If nothing exists at ``path``.
        NotRegularFileError: If ``path`` names a FIFO, device, socket or directory.
        OSError: If the file cannot be opened or inspected.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotRegularFileError(f"{os.fspath(path)!r} is not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_regular(path: os.PathLike[str], limit: int) -> bytes:
    """Read at most ``limit + 1`` bytes of a regular file from a single open.

    Reading one byte past the limit lets the caller tell that the file is too
    large without reading all of it.

    Args:
        path: File to read.
        limit: Largest size the caller accepts, in bytes.

    Returns:
        The first ``limit + 1`` bytes of the file, or the whole file if it is shorter.

    Raises:
        FileNotFoundError: If nothing exists at ``path``.
        NotRegularFileError: If ``path`` does not name a regular file.
        OSError: If the file cannot be opened, inspected or read.
    """
    with open_regular(path) as handle:
        return handle.read(limit + 1)


def regular_size(path: os.PathLike[str]) -> int:
    """Return the size of a regular file, measured on an open descriptor.

    Args:
        path: File to measure.

    Returns:
        The size of the file in bytes.

    Raises:
        FileNotFoundError: If nothing exists at ``path``.
        NotRegularFileError: If ``path`` does not name a regular file.
        OSError: If the file cannot be opened or inspected.
    """
    with open_regular(path) as handle:
        return os.fstat(handle.fileno()).st_size
