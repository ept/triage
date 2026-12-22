"""How far a piece of background work has got, for the status area of the interface."""

from __future__ import annotations

import threading
from typing import Any


class Progress:
    """Counts messages over one stretch of work: from when there is something to do until
    nothing is left.

    Two things are counted in this way, each on its own: the messages that the model has
    yet to read, and the messages that the policy is yet to be applied to.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._done = 0
        self._remaining = 0
        self._waiting: str | None = None

    def counted(self, remaining: int) -> None:
        """The cache has been asked how many messages are left."""
        with self._lock:
            self._remaining = max(0, remaining)
            self._waiting = None
            if self._remaining == 0:
                self._done = 0

    def working(self) -> None:
        """A message is being dealt with."""
        with self._lock:
            # A message that arrived after the count is one more to do.
            self._remaining = max(self._remaining, 1)
            self._waiting = None

    def dealt_with(self) -> None:
        """A message is done with, whatever came of it."""
        with self._lock:
            self._done += 1
            self._remaining = max(0, self._remaining - 1)
            if self._remaining == 0:
                self._done = 0  # what comes next is a new stretch

    def waiting(self, reason: str) -> None:
        """Nothing moves: the model is not there ("model"), or the assistant is busy with
        something else ("assistant")."""
        with self._lock:
            self._waiting = reason

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            if self._remaining == 0:
                return {"done": 0, "total": 0, "waiting": None}
            return {
                "done": self._done,
                "total": self._done + self._remaining,
                "waiting": self._waiting,
            }
