"""What has been done to the user's mailboxes, and undoing it.

The record itself is kept by the gateway (its operation log), where the app cannot alter it.
This module turns the entries into sentences for the user, knows how to reverse the
operations that can be reversed (moves and flag changes), and works out where the messages
of an operation are now, so that the user can look at them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from triage.gateway import GatewayClient, LogEntry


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


def trails(entry: LogEntry, later: Iterable[LogEntry]) -> list[list[Place]]:
    """For each message of an operation, the places it has been since, the latest last.

    ``later`` are the entries of the log after this one, in order: a message that was moved
    again through this app (or moved back, by an undo) is followed to where it went. A trail
    begins where the message was before the operation. The mail is fetched a moment after an
    operation, and until then the app knows the message only at its old place.

    What cannot be followed is what happened outside this app: a message that was moved or
    deleted in a mail program is simply no longer at the end of its trail. A UID is never
    given to a second message in the same folder, so whatever is found at a place on a trail
    is the message.
    """
    result: list[list[Place]] = []
    # Whose trail ends at a place. A message that went somewhere unrecorded is in nobody's.
    last: dict[Place, int] = {}
    if entry.op == "move":
        for before, after in _moves(entry):
            if after is not None:
                last[after] = len(result)
            result.append([place for place in (before, after) if place is not None])
    elif entry.op == "flags":
        data = entry.data
        uids = data.get("uids")
        for uid in uids if isinstance(uids, list) else []:
            place = _place(data.get("folder"), data.get("uid_validity"), uid)
            if place is not None:
                last[place] = len(result)
            result.append([] if place is None else [place])
    for other in later:
        if other.op != "move" or other.account != entry.account or not last:
            continue
        for before, after in _moves(other):
            index = last.pop(before, None) if before is not None else None
            if index is None or after is None:
                continue
            result[index].append(after)
            last[after] = index
    return result


def follow(account: str, place: Place, log: Iterable[LogEntry]) -> list[Place]:
    """The places a message has been, the latest last, starting from one where it once was.

    ``log`` is the operation log, in order. Like :func:`trails`, this follows only the moves
    made through this app. A link to a message names the place where the message was when
    the link was made; this is how such a link still finds the message after, say, the
    policy has moved it to the trash.
    """
    trail = [place]
    for entry in log:
        if entry.op != "move" or entry.account != account:
            continue
        for before, after in _moves(entry):
            if before == trail[-1] and after is not None:
                trail.append(after)
                break
    return trail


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


def undo(gateway: GatewayClient, entry: LogEntry) -> None:
    """Reverse an operation. The reversal is itself an operation, and appears in the log.

    Flag changes are reversed by applying the opposite change. The log does not record which
    flags a message had before, so a flag that was "removed" from a message which did not have
    it is set by the undo.
    """
    if not undoable(entry):
        raise UndoError("this cannot be undone")
    data = entry.data
    if entry.op == "move":
        pairs = _moved_pairs(data) or []
        gateway.move_messages(
            entry.account,
            data["destination"],
            data["destination_uid_validity"],
            [new_uid for _, new_uid in pairs],
            data["folder"],
        )
    else:
        gateway.set_flags(
            entry.account,
            data["folder"],
            data["uid_validity"],
            list(data["uids"]),
            add=list(data.get("remove") or []),
            remove=list(data.get("add") or []),
        )
