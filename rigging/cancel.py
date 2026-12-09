"""Stopping a run without killing the process (ADR-0030).

A cancellation is an event, not a flag in one thread's memory. The loop asks a
small object whether the log says "stop", so a request posted to any process
sharing the database is seen by the one actually driving the turn, and a test can
stop a run without a database at all.
"""

from __future__ import annotations

import threading
from typing import Any, Protocol


class Cancellation(Protocol):
    """Anything the loop can ask, once per step boundary."""

    def is_set(self) -> bool:  # pragma: no cover - protocol
        ...


class NullCancellation:
    """Never cancels. The default, so a caller who does not care passes nothing."""

    def is_set(self) -> bool:
        return False


class LogCancellation:
    """Reads `cancel_requested` for one run; once seen it stays set.

    One indexed lookup per step, and none after the first hit. The log is the
    shared medium, so this works across processes and survives a restart that
    leaves the run parked (ADR-0030).
    """

    def __init__(self, log: Any, run_id: str) -> None:
        self._log = log
        self._run_id = run_id
        self._seen = False

    def is_set(self) -> bool:
        if not self._seen:
            self._seen = bool(self._log.cancel_requested(self._run_id))
        return self._seen


class EventCancellation:
    """A flag for tests and embedders that already know when to stop."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def set(self) -> None:
        self._event.set()

    def clear(self) -> None:
        self._event.clear()

    def is_set(self) -> bool:
        return self._event.is_set()
