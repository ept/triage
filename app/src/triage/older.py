"""Mail from before the months that this computer keeps, looked for on the mail server.

The local copy holds every message of the inbox, and of the other folders what arrived in the
last few months (see ``sync.py``). A search looks through that copy. So a question about
something older found nothing, although the user's mail program and the webmail had it: both
search on the server.

The server can be asked, through the gateway, for the messages of a folder that match a query
(``POST /v1/messages/search``). This module turns what a search asked for into such a query,
restricted to mail from before the months that are cached; fetches the newest of what the
server finds; and puts it into the local copy, marked as something to keep for a while (see
``Store.kept``). The search is then run again on the local copy, which decides what is found
and in which order, as for any other mail. Until their time is up, such messages can be read,
searched and acted on like the rest, and the sync leaves them where they are.

What the server takes for a word is not what the local index takes for one: it looks for the
letters anywhere, the index for whole words. So the server may find a message that the local
search then does not show; never the other way round, for mail that is on the server.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from triage.gateway import (
    MAX_SUBQUERIES,
    GatewayClient,
    GatewayError,
    Query,
    q_and,
    q_before,
    q_or,
    q_since,
)
from triage.mime import ParsedMessage, parse_message
from triage.store import FolderState, Store, StoreError, query_terms
from triage.sync import as_stored

KEEP_FOR = timedelta(days=30)
"""How long a message that was fetched for a search stays in the local copy."""
MAX_FOLDERS = 30
"""In how many folders one search looks."""
PER_FOLDER = 25
"""How many messages of one folder are fetched for one search: the newest that match."""
MAX_FETCHED = 75
"""How many messages are fetched for one search in all."""
FETCH_AT_ONCE = 10
MAX_STRING = 200
"""The longest string that the gateway accepts in a query."""

# The folders in which nobody expects a search for old mail to look, unless it names them.
UNSEARCHED_ROLES = frozenset({"inbox", "drafts", "junk", "trash", "all", "flagged"})
_ROLE_ORDER = {"sent": 0, None: 1, "archive": 2}


class NotSearchableError(Exception):
    """The mail server cannot be asked for this; the message says why, for the model."""


@dataclass(slots=True)
class Looked:
    """What became of a search on the mail server."""

    folders: int = 0
    found: int = 0
    """Messages on the server that match."""
    fetched: int = 0
    """Of those, the ones that were not in the local copy and now are."""
    more: bool = False
    """More messages match than were fetched."""
    problems: list[str] = field(default_factory=list)


def _string(text: str) -> str:
    if len(text) > MAX_STRING:
        raise NotSearchableError("the mail server takes search words of at most 200 characters")
    if not text.isascii() or not text.isprintable():
        raise NotSearchableError(
            "the mail server can only be searched for words in plain ASCII letters "
            "(no accents or other scripts)"
        )
    return text


def server_query(
    words: str,
    *,
    sender: str | None = None,
    recipient: str | None = None,
    unread: bool | None = None,
    flagged: bool | None = None,
    since: date | None = None,
    before: date,
) -> Query:
    """The query for the mail server that corresponds to a search of the local copy.

    Only mail that arrived before ``before`` is asked for: what is newer is in the local copy.
    Raises :class:`NotSearchableError` if the server cannot be asked for it.
    """
    parts: list[Query] = [q_before(before)]
    if since is not None:
        parts.append(q_since(since))
    for column, term, _is_prefix in query_terms(words):
        text = _string(term)
        if column == "subject":
            parts.append({"subject": text})
        elif column == "sender":
            parts.append({"from": text})
        elif column == "recipients":
            parts.append(q_or({"to": text}, {"cc": text}))
        elif column == "body":
            parts.append({"body": text})
        else:
            parts.append({"text": text})
    if sender and sender.strip():
        parts.append({"from": _string(sender.strip())})
    if recipient and recipient.strip():
        text = _string(recipient.strip())
        parts.append(q_or({"to": text}, {"cc": text}))
    if unread is not None:
        parts.append({"seen": not unread})
    if flagged is not None:
        parts.append({"flagged": flagged})
    if len(parts) > MAX_SUBQUERIES:
        raise NotSearchableError("that is too many words for a search on the mail server")
    return q_and(*parts)


def folders_to_search(
    folders: Sequence[FolderState], *, account: str | None = None, folder: str | None = None
) -> list[FolderState]:
    """The folders in which a search for older mail looks, the likeliest first.

    A folder that the search names is the only one. Otherwise the inbox is left out, since
    the local copy has all of it, and so are drafts, junk and trash.
    """
    usable = [
        f
        for f in folders
        if f.selectable and f.uid_validity is not None and (account is None or f.account == account)
    ]
    if folder is not None:
        return [f for f in usable if f.name == folder and f.role != "inbox"]
    chosen = [f for f in usable if f.role not in UNSEARCHED_ROLES]
    chosen.sort(key=lambda f: (_ROLE_ORDER.get(f.role, 1), f.account, f.name))
    return chosen


def look(
    gateway: GatewayClient,
    store: Store,
    query: Query,
    folders: Sequence[FolderState],
    now: datetime,
    *,
    parser: Callable[[bytes], ParsedMessage] = parse_message,
    should_stop: Callable[[], bool] = lambda: False,
) -> Generator[str, None, Looked]:
    """Ask the mail server for the messages that match, and put the newest into the local copy.

    Yields a line about how far it has got, for whoever is waiting, and returns what it
    found. A folder that cannot be searched is noted and passed over.
    """
    looked = Looked()
    until = now + KEEP_FOR
    if len(folders) > MAX_FOLDERS:
        looked.problems.append(
            f"only {MAX_FOLDERS} of {len(folders)} folders were looked in; name a folder to "
            "look in another"
        )
    for state in folders[:MAX_FOLDERS]:
        if should_stop() or looked.fetched >= MAX_FETCHED:
            looked.more = True
            break
        account, name, uid_validity = state.account, state.name, state.uid_validity
        if uid_validity is None:
            continue
        yield f"Looking on the mail server: {name}"
        looked.folders += 1
        try:
            result = gateway.search(account, name, query)
            if result.uid_validity != uid_validity:
                # The local copy is of the folder as it was numbered before. The next sync
                # starts it afresh; nothing can be added to it until then.
                looked.problems.append(f"{name} is being fetched again; try later")
                continue
            newest = sorted(result.uids, reverse=True)
            looked.found += len(newest)
            wanted = newest[:PER_FOLDER]
            looked.more = looked.more or len(newest) > len(wanted)
            cached = store.cached_flags(account, name)
            store.keep(account, name, uid_validity, [u for u in wanted if u in cached], until)
            missing = [uid for uid in wanted if uid not in cached]
            room = MAX_FETCHED - looked.fetched
            if len(missing) > room:
                missing, looked.more = missing[:room], True
            for start in range(0, len(missing), FETCH_AT_ONCE):
                if should_stop():
                    looked.more = True
                    break
                with gateway.fetch_messages(
                    account, name, missing[start : start + FETCH_AT_ONCE]
                ) as stream:
                    stored = [as_stored(message, parser) for message in stream]
                    if stream.uid_validity != uid_validity:
                        looked.problems.append(f"{name} changed on the server; try again")
                        break
                store.add_messages(account, name, uid_validity, stored, keep_until=until)
                looked.fetched += len(stored)
        except GatewayError as exc:
            looked.problems.append(f"{name}: {exc.message}")
        except StoreError as exc:
            looked.problems.append(f"{name}: {exc}")
    return looked


def bring(
    gateway: GatewayClient,
    store: Store,
    account: str,
    folder: str,
    uid_validity: int,
    uids: Sequence[int],
    now: datetime,
    *,
    parser: Callable[[bytes], ParsedMessage] = parse_message,
) -> set[int]:
    """Fetch these messages of a folder from the mail server into the local copy.

    For messages that the user asks to see and that the local copy does not have: the app
    moved them to a folder of which only the last months are kept, say, and they are older
    than that. They are kept for a while, like what a search for older mail brings in.
    Returns the UIDs that are now there. A folder that is not cached as the server numbers
    it now gives nothing: the next sync starts it afresh.
    """
    state = store.folder(account, folder)
    if state is None or state.uid_validity != uid_validity:
        return set()
    cached = store.cached_flags(account, folder)
    there = {uid for uid in uids if uid in cached}
    missing = sorted({uid for uid in uids if uid not in cached})
    until = now + KEEP_FOR
    for start in range(0, len(missing), FETCH_AT_ONCE):
        with gateway.fetch_messages(
            account, folder, missing[start : start + FETCH_AT_ONCE]
        ) as stream:
            stored = [as_stored(message, parser) for message in stream]
            if stream.uid_validity != uid_validity:
                break
        store.add_messages(account, folder, uid_validity, stored, keep_until=until)
        there.update(message.uid for message in stored)
    return there
