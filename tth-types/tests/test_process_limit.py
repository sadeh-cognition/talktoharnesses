"""Recognising a sandbox that refused a fork or thread."""

from __future__ import annotations

import errno

from tth_types.errors import process_limit_reached


def test_eagain_is_a_refused_process() -> None:
    assert process_limit_reached(BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"))


def test_a_refusal_the_error_was_raised_from_counts() -> None:
    try:
        try:
            raise RuntimeError("can't start new thread")
        except RuntimeError as cause:
            raise ConnectionError("transport closed") from cause
    except ConnectionError as exc:
        assert process_limit_reached(exc)


def test_other_failures_are_not_refused_processes() -> None:
    assert not process_limit_reached(OSError(errno.ENOENT, "No such file or directory"))
    assert not process_limit_reached(RuntimeError("failed to initialize sqlite state runtime"))
