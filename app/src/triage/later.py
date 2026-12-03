"""Things to be done to a message later, once something else has happened.

The policy is applied to a message when it arrives. A rule such as "when I have sent or
deleted the draft, move the original to the archive" cannot be carried out then: what it waits
for has not happened yet. So the model, when it applies such a rule (or when the user asks for
the like in a conversation), does not act but *arranges*: it records what is to be done to
which message, and what to wait for. From then on no model is involved. After every sync the
app looks at what is waiting, with nothing but the local copy of the mail, and carries out what
has become due (see ``Agent.carry_out_arrangements``).

What can be waited for is a short list, because each kind needs a way of seeing that it has
happened:

``draft_done``
    The draft reply to the message has been sent or deleted. A draft is known by what it
    answers, not by its own identifier: a mail program that saves an edited draft stores a new
    message and removes the old one. So the test is whether the drafts folder still holds a
    message that refers to the original. If the user sends the draft before the app has ever
    seen it in the drafts folder, the reply in the sent folder (or the "answered" mark that
    mail programs set) tells.

``replied``
    The user has replied to the message: there is a message in the sent folder that refers to
    it, or it carries the "answered" mark.

``days``
    A number of days have passed since the message arrived.

What can be done is what the assistant may do to a message anyway: move it, flag it, mark it
as read. The gateway enforces the limits as for everything else, and the operation appears in
the activity log, where it can be undone.

An arrangement is about one message in one place. If the message is no longer there when its
time comes (the user has moved or deleted it), the arrangement lapses: the user has dealt with
the message themselves.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from triage.store import MessageKey, Store

DEFAULT_CACHE_DIR = "/data/cache"
LATER_FILE = "later.sqlite"

When = Literal["draft_done", "replied", "days"]
Action = Literal["move", "flag", "unflag", "mark_read", "mark_unread"]
State = Literal["waiting", "done", "cancelled", "lapsed"]
Origin = Literal["policy", "chat"]

WHEN: tuple[When, ...] = ("draft_done", "replied", "days")
ACTIONS: tuple[Action, ...] = ("move", "flag", "unflag", "mark_read", "mark_unread")

MAX_WAITING = 500
"""How many arrangements may be waiting at a time. More are refused."""
MAX_DAYS = 365
MAX_ATTEMPTS = 5
"""How often an arrangement that has become due is tried before it is given up."""
EXPIRY = timedelta(days=180)
"""How long an arrangement waits for something that the user does, before it lapses."""
DRAFT_GRACE = timedelta(seconds=60)
"""A draft that the app never saw in the drafts folder counts as gone only if that folder was
looked at this long after the arrangement was made. A look that was under way while the draft
was being written proves nothing."""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS arrangements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created INTEGER NOT NULL,
    account TEXT NOT NULL,
    folder TEXT NOT NULL,
    uid_validity INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    message_id TEXT,
    subject TEXT NOT NULL,
    "when" TEXT NOT NULL,
    days INTEGER,
    action TEXT NOT NULL,
    destination TEXT,
    origin TEXT NOT NULL,
    state TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    draft_seen INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    closed INTEGER
);
CREATE INDEX IF NOT EXISTS arrangements_by_state ON arrangements(state, id);
"""


def _epoch_ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _from_epoch_ms(value: int) -> datetime:
    return datetime.fromtimestamp(value / 1000, UTC)


@dataclass(frozen=True, slots=True)
class Arrangement:
    """Something to be done to one message, once something has happened."""

    id: int
    created: datetime
    key: MessageKey
    message_id: str | None
    """The message's Message-ID, by which replies to it and drafts of replies are known."""
    subject: str
    when: When
    days: int | None
    action: Action
    destination: str | None
    """For a move: where to, as it was asked for (a role such as ``archive``, or a folder)."""
    origin: Origin
    state: State
    note: str
    """Once it is no longer waiting: what happened."""
    draft_seen: bool
    attempts: int
    closed: datetime | None

    def what(self) -> str:
        """What is to be done, as the start of a sentence."""
        if self.action == "move":
            return f"Move to {self.destination}"
        return {
            "flag": "Flag",
            "unflag": "Remove the flag",
            "mark_read": "Mark as read",
            "mark_unread": "Mark as unread",
        }[self.action]

    def condition(self) -> str:
        """What is waited for, to follow :meth:`what` in the same sentence."""
        if self.when == "days":
            return f"{self.days} day{'' if self.days == 1 else 's'} after it arrived"
        if self.when == "replied":
            return "once you have replied to it"
        return "once the draft reply to it has been sent or deleted"


_COLUMNS = (
    'id, created, account, folder, uid_validity, uid, message_id, subject, "when", days, '
    "action, destination, origin, state, note, draft_seen, attempts, closed"
)


def _arrangement(row: Sequence[Any]) -> Arrangement:
    return Arrangement(
        id=row[0],
        created=_from_epoch_ms(row[1]),
        key=MessageKey(row[2], row[3], row[4], row[5]),
        message_id=row[6],
        subject=row[7],
        when=row[8],
        days=row[9],
        action=row[10],
        destination=row[11],
        origin=row[12],
        state=row[13],
        note=row[14],
        draft_seen=bool(row[15]),
        attempts=row[16],
        closed=None if row[17] is None else _from_epoch_ms(row[17]),
    )


class TooManyError(Exception):
    """As many arrangements are waiting as may wait."""


class LaterStore:
    """The arrangements, kept next to the conversations."""

    def __init__(self, cache_dir: str | os.PathLike[str] | None = None):
        if cache_dir is None:
            cache_dir = os.environ.get("TRIAGE_CACHE_DIR", DEFAULT_CACHE_DIR)
        directory = Path(cache_dir)
        directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(
            directory / LATER_FILE, timeout=60.0, isolation_level=None, check_same_thread=False
        )
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def add(
        self,
        *,
        key: MessageKey,
        message_id: str | None,
        subject: str,
        when: When,
        days: int | None,
        action: Action,
        destination: str | None,
        origin: Origin,
        draft_seen: bool = False,
        now: datetime | None = None,
    ) -> tuple[Arrangement, bool]:
        """Record an arrangement. Returns it, and whether it is new.

        The same thing arranged twice for the same message is one arrangement.
        """
        created = now or datetime.now(UTC)
        with self._lock:
            for existing in self.waiting():
                same = (existing.key, existing.when, existing.days, existing.action)
                if same == (key, when, days, action) and existing.destination == destination:
                    return existing, False
            if len(self.waiting()) >= MAX_WAITING:
                raise TooManyError
            cursor = self._db.execute(
                "INSERT INTO arrangements (created, account, folder, uid_validity, uid, "
                'message_id, subject, "when", days, action, destination, origin, state, '
                "draft_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'waiting', ?)",
                (
                    _epoch_ms(created),
                    key.account,
                    key.folder,
                    key.uid_validity,
                    key.uid,
                    message_id,
                    subject[:500],
                    when,
                    days,
                    action,
                    destination,
                    origin,
                    int(draft_seen),
                ),
            )
            found = self.get(int(cursor.lastrowid or 0))
        assert found is not None
        return found, True

    def get(self, arrangement_id: int) -> Arrangement | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT {_COLUMNS} FROM arrangements WHERE id = ?",  # noqa: S608
                (arrangement_id,),
            ).fetchone()
        return None if row is None else _arrangement(row)

    def waiting(self) -> list[Arrangement]:
        """What is still waiting, oldest first."""
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_COLUMNS} FROM arrangements WHERE state = 'waiting' ORDER BY id"  # noqa: S608
            ).fetchall()
        return [_arrangement(row) for row in rows]

    def moved_to(self, arrangement_id: int, key: MessageKey) -> None:
        """Note that the message is now known under another key."""
        with self._lock:
            self._db.execute(
                "UPDATE arrangements SET account = ?, folder = ?, uid_validity = ?, uid = ? "
                "WHERE id = ?",
                (key.account, key.folder, key.uid_validity, key.uid, arrangement_id),
            )

    def saw_draft(self, arrangement_id: int) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE arrangements SET draft_seen = 1 WHERE id = ?", (arrangement_id,)
            )

    def tried(self, arrangement_id: int) -> int:
        """Count an attempt that failed. Returns how many there have been."""
        with self._lock:
            self._db.execute(
                "UPDATE arrangements SET attempts = attempts + 1 WHERE id = ?", (arrangement_id,)
            )
            row = self._db.execute(
                "SELECT attempts FROM arrangements WHERE id = ?", (arrangement_id,)
            ).fetchone()
        return int(row[0]) if row else 0

    def close_one(
        self, arrangement_id: int, state: State, note: str = "", now: datetime | None = None
    ) -> bool:
        """End a waiting arrangement. Returns whether it was waiting."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE arrangements SET state = ?, note = ?, closed = ? "
                "WHERE id = ? AND state = 'waiting'",
                (state, note[:500], _epoch_ms(now or datetime.now(UTC)), arrangement_id),
            )
            return cursor.rowcount > 0


# --------------------------------------------------------------------------------------------
# Has it happened?


@dataclass(frozen=True, slots=True)
class Verdict:
    """What to do about a waiting arrangement now."""

    kind: Literal["wait", "act", "lapse"]
    reason: str = ""
    """For ``act``: what has happened. For ``lapse``: why nothing will be done."""
    draft_seen: bool = False
    """For ``wait``: the draft is in the drafts folder at the moment."""
    key: MessageKey | None = None
    """The key under which the message is in its folder now, if that is not the recorded one."""


_WAIT = Verdict("wait")


def _answered(arrangement: Arrangement, store: Store, answered_mark: bool) -> bool:
    if answered_mark:
        return True
    if arrangement.message_id is None:
        return False
    return bool(store.referring(arrangement.key.account, arrangement.message_id, "sent"))


def look(arrangement: Arrangement, store: Store, now: datetime) -> Verdict:
    """Decide from the local copy of the mail whether an arrangement has become due."""
    message = store.get_summary(arrangement.key)
    if message is None and arrangement.message_id is not None:
        # A mail server may number the messages of a folder afresh. The message is then
        # still there, under another key.
        message = store.find_by_message_id(
            arrangement.key.account, arrangement.key.folder, arrangement.message_id
        )
    if message is None:
        return Verdict("lapse", f"the message is no longer in {arrangement.key.folder}")
    if message.key != arrangement.key:
        renumbered = replace(arrangement, key=message.key)
        return replace(look(renumbered, store, now), key=message.key)
    if arrangement.when == "days":
        due = message.internal_date + timedelta(days=arrangement.days or 0)
        if now >= due:
            days = arrangement.days or 0
            return Verdict("act", f"{days} day{'' if days == 1 else 's'} have passed")
        return _WAIT

    expired = now - arrangement.created > EXPIRY
    answered = _answered(arrangement, store, message.answered)
    if arrangement.when == "replied":
        if answered:
            return Verdict("act", "you have replied")
        return Verdict("lapse", "no reply was sent in half a year") if expired else _WAIT

    # The draft reply: sent, still there, or gone.
    if answered:
        return Verdict("act", "the reply was sent")
    account = arrangement.key.account
    if arrangement.message_id is not None and store.referring(
        account, arrangement.message_id, "drafts"
    ):
        if expired:
            return Verdict("lapse", "the draft was neither sent nor deleted in half a year")
        return Verdict("wait", draft_seen=True)
    if arrangement.draft_seen:
        return Verdict("act", "the draft reply was sent or deleted")
    # The app has not seen the draft. It is gone only if the drafts folder was looked at
    # after it had been written.
    looked = [
        folder.synced_at
        for folder in store.folders(account)
        if folder.role == "drafts" and folder.synced_at is not None
    ]
    if any(when >= arrangement.created + DRAFT_GRACE for when in looked):
        return Verdict("act", "the draft reply was sent or deleted")
    return (
        Verdict("lapse", "nothing could be seen of the draft in half a year") if expired else _WAIT
    )
