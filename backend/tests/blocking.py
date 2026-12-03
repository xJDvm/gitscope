"""Test-only helper that turns a call which would block forever into a failure."""

import threading
from collections.abc import Callable

import pytest

_DEFAULT_SECONDS: float = 10.0


def raised_without_blocking(
    action: Callable[[], object], *, seconds: float = _DEFAULT_SECONDS
) -> BaseException:
    """Run ``action`` in a daemon thread and return the exception it raised.

    Opening a FIFO without a writer blocks, so a regression in the file-type
    check would hang the suite. Running the call in a thread lets the test fail
    instead.

    Args:
        action: Call expected to raise.
        seconds: How long to wait for the call to finish.

    Returns:
        The exception raised by ``action``.

    Raises:
        pytest.fail.Exception: If ``action`` is still running after ``seconds``
            or returns without raising.
    """
    outcome: list[BaseException] = []

    def run() -> None:
        try:
            action()
        except BaseException as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        pytest.fail(f"call still blocked after {seconds} seconds")
    if not outcome:
        pytest.fail("call returned without raising")
    return outcome[0]
