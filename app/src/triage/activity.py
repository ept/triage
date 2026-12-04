"""What has been done to the user's mailboxes, and undoing it.

The record itself is kept by the gateway (its operation log), where the app cannot alter it.
This module turns the entries into sentences for the user, knows how to reverse the
operations that can be reversed (moves and flag changes), and works out where the messages
of an operation are now, so that the user can look at them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from triage.gateway import GatewayClient, LogEntry, MoveResult
from triage.store import MessageKey, Store


class UndoError(Exception):
    pass


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


_FLAG_NAMES = {"\\Seen": "read", "\\Flagged": "flagged", "\\Answered": "answered"}


def describe(entry: LogEntry) -> str:
    """One sentence saying what an operation did."""
    data = entry.data
    folder = data.get("folder", "?")
    if entry.op == "move":
        moved = data.get("moved")
        number = len(moved) if isinstance(moved, list) else len(data.get("uids") or [])
        return f"Moved {_count(number, 'message')} from {folder} to {data.get('destination', '?')}"
    if entry.op == "flags":
        number = len(data.get("uids") or [])
        changes = [f"{_FLAG_NAMES.get(flag, flag)}" for flag in data.get("add") or []]
        changes += [f"not {_FLAG_NAMES.get(flag, flag)}" for flag in data.get("remove") or []]
        return f"Marked {_count(number, 'message')} in {folder} as {', '.join(changes) or '?'}"
    if entry.op == "create_folder":
        return f"Created the folder {folder}"
    if entry.op == "draft":
        if data.get("in_reply_to"):
            return f"Saved a draft reply in {folder}"
        return f"Saved a draft in {folder}"
    return f"{entry.op} in {folder}"


def message_count(entry: LogEntry) -> int:
    """How many messages an operation was about (0: it was not about messages)."""
    data = entry.data
    if entry.op == "move":
        moved = data.get("moved")
        return len(moved) if isinstance(moved, list) else 0
    if entry.op == "flags":
        uids = data.get("uids")
        return len(uids) if isinstance(uids, list) else 0
    if entry.op == "draft":
        return 1 if isinstance(data.get("message_id"), str) else 0
    return 0


@dataclass(frozen=True, slots=True)
class Place:
    """Where a message is, or was, within its account."""

    folder: str
    uid_validity: int
    uid: int


def _place(folder: object, uid_validity: object, uid: object) -> Place | None:
    if isinstance(folder, str) and type(uid_validity) is int and type(uid) is int:
        return Place(folder, uid_validity, uid)
    return None


def _moves(entry: LogEntry) -> Iterable[tuple[Place | None, Place | None]]:
    """For each message of a move: where it was, and where it went, as far as recorded."""
    data = entry.data
    moved = data.get("moved")
    for pair in moved if isinstance(moved, list) else []:
        if not isinstance(pair, dict):
            yield None, None
            continue
        yield (
            _place(data.get("folder"), data.get("uid_validity"), pair.get("uid")),
            _place(
                data.get("destination"), data.get("destination_uid_validity"), pair.get("new_uid")
            ),
        )


#: Where each move that was made through this app took a message, by account and by the
#: place that the message left. A UID is never given to a second message in the same folder,
#: so a place is left at most once.
Onward = dict[tuple[str, Place], Place]

#: No message has been moved this often; a log that says otherwise is not followed for ever.
_MAX_TRAIL = 200


def onward(log: Iterable[LogEntry]) -> Onward:
    """Where the moves in these entries of the log took each message."""
    result: Onward = {}
    for entry in log:
        if entry.op != "move":
            continue
        for before, after in _moves(entry):
            if before is not None and after is not None:
                result[(entry.account, before)] = after
    return result


def _follow(account: str, trail: list[Place], moves: Onward) -> list[Place]:
    while trail and len(trail) < _MAX_TRAIL:
        after = moves.get((account, trail[-1]))
        if after is None or after in trail:
            break
        trail.append(after)
    return trail


def trails(entry: LogEntry, later: Iterable[LogEntry] | Onward) -> list[list[Place]]:
    """For each message of an operation, the places it has been since, the latest last.

    ``later`` are the entries of the log after this one, or what :func:`onward` makes of
    the log: a message that was moved again through this app (or moved back, by an undo) is
    followed to where it went. A trail begins where the message was before the operation.
    The mail is fetched a moment after an operation, and until then the app may know the
    message only at its old place.

    What cannot be followed is what happened outside this app: a message that was moved or
    deleted in a mail program is simply no longer at the end of its trail. A UID is never
    given to a second message in the same folder, so whatever is found at a place on a trail
    is the message.
    """
    moves = later if isinstance(later, dict) else onward(later)
    result: list[list[Place]] = []
    if entry.op == "move":
        for before, after in _moves(entry):
            trail = [place for place in (before, after) if place is not None]
            # Without the place that the message went to, there is nothing to follow.
            result.append(trail if after is None else _follow(entry.account, trail, moves))
    elif entry.op == "flags":
        data = entry.data
        uids = data.get("uids")
        for uid in uids if isinstance(uids, list) else []:
            place = _place(data.get("folder"), data.get("uid_validity"), uid)
            result.append([] if place is None else _follow(entry.account, [place], moves))
    return result


def follow(account: str, place: Place, log: Iterable[LogEntry] | Onward) -> list[Place]:
    """The places a message has been, the latest last, starting from one where it once was.

    ``log`` is the operation log, in order, or what :func:`onward` makes of it. Like
    :func:`trails`, this follows only the moves made through this app. A link to a message
    names the place where the message was when the link was made; this is how such a link
    still finds the message after, say, the policy has moved it to the trash.
    """
    return _follow(account, [place], log if isinstance(log, dict) else onward(log))


def _moved_pairs(data: Mapping[str, Any]) -> list[tuple[int, int]] | None:
    moved = data.get("moved")
    if not isinstance(moved, list) or not moved:
        return None
    pairs = []
    for pair in moved:
        if not isinstance(pair, dict) or not isinstance(pair.get("new_uid"), int):
            return None
        pairs.append((int(pair["uid"]), int(pair["new_uid"])))
    return pairs


def undoable(entry: LogEntry) -> bool:
    data = entry.data
    if data.get("error"):
        return False
    if entry.op == "move":
        return (
            _moved_pairs(data) is not None
            and isinstance(data.get("destination_uid_validity"), int)
            and isinstance(data.get("destination"), str)
            and isinstance(data.get("folder"), str)
        )
    if entry.op == "flags":
        return bool(data.get("uids")) and isinstance(data.get("uid_validity"), int)
    return False


def undo(gateway: GatewayClient, entry: LogEntry) -> MoveResult | None:
    """Reverse an operation. The reversal is itself an operation in the gateway's log.

    Flag changes are reversed by applying the opposite change. The log does not record which
    flags a message had before, so a flag that was "removed" from a message which did not have
    it is set by the undo. For a move, what the gateway says about the move back is returned
    (see :func:`moved_in_store`).
    """
    if not undoable(entry):
        raise UndoError("this cannot be undone")
    data = entry.data
    if entry.op == "move":
        pairs = _moved_pairs(data) or []
        return gateway.move_messages(
            entry.account,
            data["destination"],
            data["destination_uid_validity"],
            [new_uid for _, new_uid in pairs],
            data["folder"],
        )
    gateway.set_flags(
        entry.account,
        data["folder"],
        data["uid_validity"],
        list(data["uids"]),
        add=list(data.get("remove") or []),
        remove=list(data.get("add") or []),
    )
    return None


def _is_reversal(entry: LogEntry, other: LogEntry) -> bool:
    """Whether ``other`` is what :func:`undo` does to reverse ``entry``."""
    if other.op != entry.op or other.account != entry.account or other.data.get("error"):
        return False
    data, back = entry.data, other.data
    if entry.op == "move":
        pairs = _moved_pairs(data)
        returned = back.get("moved")
        return (
            pairs is not None
            and back.get("folder") == data.get("destination")
            and back.get("destination") == data.get("folder")
            and back.get("uid_validity") == data.get("destination_uid_validity")
            and isinstance(returned, list)
            and sorted(
                pair["uid"]
                for pair in returned
                if isinstance(pair, dict) and type(pair.get("uid")) is int
            )
            == sorted(new_uid for _, new_uid in pairs)
        )
    if entry.op == "flags":
        return (
            back.get("folder") == data.get("folder")
            and back.get("uid_validity") == data.get("uid_validity")
            and sorted(back.get("uids") or []) == sorted(data.get("uids") or [])
            and sorted(back.get("add") or []) == sorted(data.get("remove") or [])
            and sorted(back.get("remove") or []) == sorted(data.get("add") or [])
        )
    return False


def reversal_of(entry: LogEntry, later: Iterable[LogEntry]) -> int | None:
    """The number of the entry among ``later`` that undoes ``entry``, as :func:`undo` does it."""
    return next((other.seq for other in later if _is_reversal(entry, other)), None)


def reversals(
    log: Iterable[LogEntry], undone: Iterable[int], known: Mapping[int, int] | None = None
) -> set[int]:
    """The entries of the log that are the undoing of an entry that the user has undone.

    The user sees an undo at the entry that it undid, which then says "undone". The move
    back, or the opposite change of flags, is in the gateway's log like any other operation,
    and would otherwise stand in the list as something new that was done. ``log`` is in
    order; ``undone`` are the numbers of the entries that were undone, and ``known`` says
    for some of them which entry undid them. For the others (undone before the app took
    note of that), it is the first entry after them that does exactly the opposite.
    """
    known = known or {}
    found = set(known.values())
    wanted = set(undone) - set(known)
    waiting: dict[int, LogEntry] = {}
    for entry in log:
        if entry.seq in found:
            continue
        match = next((seq for seq, first in waiting.items() if _is_reversal(first, entry)), None)
        if match is not None:
            del waiting[match]
            found.add(entry.seq)
        elif entry.seq in wanted:
            waiting[entry.seq] = entry
    return found


def moved_in_store(
    store: Store,
    account: str,
    folder: str,
    uid_validity: int,
    destination: str,
    result: MoveResult,
    keep_until: datetime,
) -> dict[MessageKey, MessageKey]:
    """Let the local copy follow a move that the gateway has just carried out.

    Returns where each message that the local copy still has is now, by where it was. The
    messages are kept in the local copy for a while whatever their age (see
    ``Store.move_messages``): what this app has moved, the user may want to look at, in the
    list of what was done, and to move back.
    """
    stayed = store.move_messages(
        account,
        folder,
        uid_validity,
        {message.uid: message.new_uid for message in result.moved},
        destination,
        result.destination_uid_validity,
        keep_until=keep_until,
    )
    validity = result.destination_uid_validity
    if validity is None:
        return {}
    return {
        MessageKey(account, folder, uid_validity, uid): MessageKey(
            account, destination, validity, new_uid
        )
        for uid, new_uid in stayed.items()
    }
