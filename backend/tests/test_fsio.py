import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from blocking import raised_without_blocking
from hypothesis import given, settings
from hypothesis import strategies as st

from gitscope.fsio import NotRegularFileError, open_regular, read_regular, regular_size

PROPERTY = settings(max_examples=100, deadline=None)


def test_open_regular_reads_the_file(tmp_path: Path) -> None:
    path = tmp_path / "file"
    path.write_bytes(b"content")

    with open_regular(path) as handle:
        assert handle.read() == b"content"


def test_open_regular_refuses_a_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)

    error = raised_without_blocking(lambda: open_regular(fifo))

    assert isinstance(error, NotRegularFileError)


def test_open_regular_refuses_a_directory(tmp_path: Path) -> None:
    with pytest.raises(NotRegularFileError):
        open_regular(tmp_path)


def test_open_regular_reports_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        open_regular(tmp_path / "absent")


def test_regular_size_is_the_length_of_the_file(tmp_path: Path) -> None:
    path = tmp_path / "file"
    path.write_bytes(b"12345")

    assert regular_size(path) == 5


def test_regular_size_refuses_a_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)

    error = raised_without_blocking(lambda: regular_size(fifo))

    assert isinstance(error, NotRegularFileError)


def test_read_regular_of_an_empty_file_is_empty(tmp_path: Path) -> None:
    path = tmp_path / "empty"
    path.write_bytes(b"")

    assert read_regular(path, 0) == b""


def test_read_regular_refuses_a_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)

    error = raised_without_blocking(lambda: read_regular(fifo, 10))

    assert isinstance(error, NotRegularFileError)


@PROPERTY
@given(content=st.binary(max_size=512), limit=st.integers(min_value=0, max_value=600))
def test_read_regular_returns_at_most_one_byte_past_the_limit(content: bytes, limit: int) -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / "data"
        path.write_bytes(content)

        assert read_regular(path, limit) == content[: limit + 1]
