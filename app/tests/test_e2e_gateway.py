"""End to end: the app's client and sync engine against the real gateway and a real IMAP server.

Run with ``TRIAGE_GATEWAY_BIN=../trusted/target/debug/triage-gateway uv run pytest``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import real_gateway

from triage import older
from triage.gateway import (
    ForbiddenError,
    GatewayClient,
    MessageRef,
    NotFoundError,
    Recipient,
    UidValidityChangedError,
)
from triage.mime import Address
from triage.reply import ReplyStyle, attribution_line, with_quote
from triage.store import MessageKey, Store
from triage.sync import SyncEngine, months_before
from triage.testing.samples import ALEX, KIM, USER, make_message

pytestmark = pytest.mark.skipif(
    real_gateway.available() is not None, reason=str(real_gateway.available())
)

NOW = datetime.now(UTC)


@pytest.fixture
def server() -> Iterator[real_gateway.RealGateway]:
    gateway = real_gateway.RealGateway()
    yield gateway
    gateway.close()


@pytest.fixture
def real_client(server: real_gateway.RealGateway) -> Iterator[GatewayClient]:
    with GatewayClient(server.url) as client:
        yield client


def populate(server: real_gateway.RealGateway) -> None:
    for number in range(1, 13):
        server.deliver(
            "INBOX",
            make_message(
                sender=ALEX if number % 2 else KIM,
                subject=f"Quarterly report {number}",
                text=f"Hello Robin,\n\nplease find figure {number} for the zeppelin project.\n",
                date=NOW - timedelta(days=number),
                message_id=f"<report-{number}@example.com>",
            ),
            seen=number > 8,
        )
    server.deliver(
        "INBOX",
        make_message(
            sender=KIM,
            cc=[ALEX],
            subject="Größe des Anhangs — 添付ファイル",
            text="Grüße aus Zürich.\n",
            html='<p>Grüße aus <b>Zürich</b>.</p><img src="https://tracker.example/pixel.gif">',
            attachments=[("notes.txt", "text/plain", b"some notes")],
            date=NOW - timedelta(hours=3),
            message_id="<umlaut@example.net>",
        ),
    )
    server.deliver(
        "Archive",
        make_message(
            subject="Old but recent enough",
            text="An archived message about gardening.\n",
            date=NOW - timedelta(days=20),
            message_id="<archived@example.com>",
        ),
        seen=True,
    )


def test_sync_search_and_changes_round_trip(
    server: real_gateway.RealGateway, real_client: GatewayClient, tmp_path: Path
) -> None:
    populate(server)
    store = Store(tmp_path / "cache")
    engine = SyncEngine(real_client, store)

    # --- First sync: everything arrives, parsed and searchable.
    snapshot = engine.sync_all()
    assert snapshot.errors == []
    counts = {c.folder: c for c in store.counts("work")}
    assert counts["INBOX"].total == 13
    assert counts["INBOX"].unread == 9
    assert counts["Archive"].total == 1

    hits = store.search("zeppelin", account="work")
    assert len(hits) == 12
    umlaut = store.search("Zürich", account="work")
    assert [m.subject for m in umlaut] == ["Größe des Anhangs — 添付ファイル"]
    parsed = store.get_parsed(umlaut[0].key)
    assert parsed is not None
    assert parsed.blocked_remote_content
    assert parsed.html is not None
    assert "tracker.example" not in parsed.html.replace('data-triage-blocked-src=""', "")
    assert [a.filename for a in parsed.attachments] == ["notes.txt"]
    assert store.get_raw(umlaut[0].key) is not None

    # Fetching did not mark anything as read on the server.
    assert real_client.folder_status("work", "INBOX").unseen == 9

    # --- Changes through the gateway, then a second sync picks them up.
    inbox = store.folder("work", "INBOX")
    assert inbox is not None
    validity = inbox.uid_validity
    target = store.search("report 1", account="work", folder="INBOX")
    first = next(m for m in target if m.subject == "Quarterly report 1")
    second = next(m for m in store.search("report", account="work") if m.subject.endswith(" 2"))

    real_client.set_flags("work", "INBOX", validity, [first.key.uid], add=["\\Seen", "$Triaged"])
    moved = real_client.move_messages("work", "INBOX", validity, [second.key.uid], "Archive")
    assert [m.uid for m in moved.moved] == [second.key.uid]
    assert moved.moved[0].new_uid is not None

    draft = real_client.create_draft(
        "work",
        to=[Recipient(address=first.from_[0].address, name=first.from_[0].name)],
        subject="Re: Quarterly report 1",
        body="Thank you, received.\n",
        in_reply_to=MessageRef(folder="INBOX", uid_validity=validity, uid=first.key.uid),
    )
    assert draft.folder == "Drafts"

    snapshot = engine.sync_all()
    assert snapshot.errors == []
    refreshed = store.get_message(first.key)
    assert refreshed is not None
    assert refreshed.seen
    assert "$Triaged" in refreshed.flags
    assert store.get_message(second.key) is None, "the moved message left the inbox"
    archive = store.folder("work", "Archive")
    assert archive is not None
    moved_key = MessageKey("work", "Archive", archive.uid_validity, moved.moved[0].new_uid)
    moved_message = store.get_message(moved_key)
    assert moved_message is not None
    assert moved_message.subject == "Quarterly report 2"
    counts = {c.folder: c for c in store.counts("work")}
    assert counts["INBOX"].total == 12
    assert counts["Archive"].total == 2
    assert counts["Drafts"].total == 1

    # The draft is a plain-text reply that the gateway composed.
    drafts_folder = store.folder("work", "Drafts")
    assert drafts_folder is not None
    stored_draft = store.list_folder("work", "Drafts")[0]
    assert stored_draft.message_id == draft.message_id.strip("<>") or (
        stored_draft.message_id == draft.message_id
    )
    draft_parsed = store.get_parsed(stored_draft.key)
    assert draft_parsed is not None
    assert draft_parsed.in_reply_to in ("<report-1@example.com>", "report-1@example.com")
    assert "Thank you, received." in draft_parsed.text
    assert draft_parsed.html is None
    assert [a.address for a in draft_parsed.from_] == [USER[1]]

    # --- The operation log recorded the three changes.
    log = real_client.log()
    assert [entry.op for entry in log.entries] == ["flags", "move", "draft"]

    # --- The gateway's refusals arrive as the matching exceptions.
    with pytest.raises(ForbiddenError):
        real_client.set_flags("work", "INBOX", validity, [first.key.uid], add=["\\Deleted"])
    with pytest.raises(ForbiddenError):
        real_client.move_messages("work", "INBOX", validity, [first.key.uid], "Drafts")
    with pytest.raises(ForbiddenError):
        real_client.create_draft(
            "work",
            to=[Recipient(address="mallory@evil.example")],
            subject="Re: Quarterly report 1",
            body="x",
            in_reply_to=MessageRef(folder="INBOX", uid_validity=validity, uid=first.key.uid),
        )
    with pytest.raises(UidValidityChangedError):
        real_client.set_flags("work", "INBOX", validity + 1, [first.key.uid], add=["\\Seen"])
    with pytest.raises(NotFoundError):
        real_client.folder_status("work", "No such folder")
    assert len(real_client.log().entries) == 3, "refused requests are not logged"

    store.close()


def test_a_quoted_reply_survives_the_real_gateway(
    server: real_gateway.RealGateway, real_client: GatewayClient, tmp_path: Path
) -> None:
    """The gateway accepts a reply with a quotation, and stores its lines as they were."""
    original = (
        "Dear\u200b customer,\n\nthis\u00ad is the\ufeff offer.\u200b\u200d\n"
        "> an older line  \n\n" + "A long line of the offer that goes on and on. " * 8 + "\n"
    )
    server.deliver(
        "INBOX",
        make_message(sender=KIM, subject="Offer", text=original, message_id="<offer@example.net>"),
    )
    store = Store(tmp_path / "cache")
    SyncEngine(real_client, store).sync_all()
    message = store.get_message(store.search("offer", account="work")[0].key)
    assert message is not None
    american = ReplyStyle(day_first=False, half_day="AM", half_day_gap="\u202f")
    introduction = attribution_line(
        Address(*KIM), datetime(2026, 9, 3, 13, 5, tzinfo=UTC), UTC, american
    )
    body = with_quote("No, thank you.\n\nRobin", introduction, message.body)
    assert "\u200b" not in body
    real_client.create_draft(
        "work",
        to=[Recipient(address=KIM[1], name=KIM[0])],
        subject="Re: Offer",
        body=body,
        in_reply_to=MessageRef("INBOX", message.key.uid_validity, message.key.uid),
    )
    SyncEngine(real_client, store).sync_all()
    draft = store.get_parsed(store.list_folder("work", "Drafts")[0].key)
    assert draft is not None
    assert draft.text.rstrip("\n") == body
    assert draft.text.split("\n")[:6] == [
        "No, thank you.",
        "",
        "Robin",
        "",
        f"> On Sep 3, 2026, at 1:05\u202fPM, {KIM[0]} <{KIM[1]}> wrote:",
        "> ",
    ]
    assert ">> an older line" in draft.text
    store.close()


def test_older_mail_is_found_on_the_server_and_kept(
    server: real_gateway.RealGateway, real_client: GatewayClient, tmp_path: Path
) -> None:
    # The local copy has the last months of a folder; a search for something older asks
    # the server, in the words of the gateway's contract, and the sync then asks it whether
    # what was brought in is still there.
    sam = ("Sam Okafor", "sam.okafor@example.org")
    long_ago = NOW - timedelta(days=400)
    populate(server)
    files = [
        server.deliver(
            "Archive",
            make_message(
                sender=USER,
                to=[sam] if number != 3 else [KIM],
                cc=[sam] if number == 3 else [],
                subject=f"Zeppelin hangar {number}",
                text=f"Dear Sam, about hangar {number}.\n",
                date=long_ago,
                message_id=f"<hangar-{number}@example.org>",
            ),
            seen=True,
            arrived=long_ago + timedelta(days=number),
        )
        for number in (1, 2, 3)
    ]
    store = Store(tmp_path / "cache")
    engine = SyncEngine(real_client, store)
    assert engine.sync_all().errors == []
    assert store.search("hangar") == [], "older than what is cached"

    cutoff = months_before(NOW.date(), 3)
    folders = older.folders_to_search(store.folders())
    assert "INBOX" not in [folder.name for folder in folders]

    def look(query: Mapping[str, Any]) -> older.Looked:
        steps = older.look(real_client, store, query, folders, NOW)
        while True:
            try:
                next(steps)
            except StopIteration as stop:
                looked: older.Looked = stop.value
                return looked

    # Nothing newer than the cached months is asked for, and words are looked for as given.
    looked = look(older.server_query("gardening", before=cutoff))
    assert (looked.found, looked.fetched, looked.problems) == (0, 0, [])
    looked = look(
        older.server_query(
            'hangar subject:"zeppelin hangar"', recipient="OKAFOR", unread=False, before=cutoff
        )
    )
    assert (looked.found, looked.fetched, looked.problems) == (3, 3, [])
    found = store.search("hangar", recipient="okafor", order="date")
    assert [m.subject for m in found] == [f"Zeppelin hangar {n}" for n in (3, 2, 1)]
    assert store.get_raw(found[0].key) is not None

    # The next sync asks the server for exactly these, and leaves them where they are.
    assert engine.sync_all().errors == []
    assert len(store.search("hangar")) == 3
    # One that is deleted on the server goes from the local copy.
    files[0].unlink()
    assert engine.sync_all().errors == []
    assert [m.subject for m in store.search("hangar", order="date")] == [
        "Zeppelin hangar 3",
        "Zeppelin hangar 2",
    ]
    # What the server cannot be asked for is refused before it is asked.
    with pytest.raises(older.NotSearchableError):
        older.server_query("Zürich", before=cutoff)
    store.close()


def test_change_requests_and_events(real_client: GatewayClient) -> None:
    request = real_client.submit_change_request("feature", "Please add a dark mode.")
    assert request.state == "pending"
    assert real_client.change_request(request.id).state == "pending"
    with pytest.raises(ForbiddenError):
        real_client.submit_change_request("bug", "hidden​text")
    assert not real_client.coding_events(after=0, wait=0).events
    assert [a.id for a in real_client.accounts()] == ["work"]
    assert real_client.health()["status"] == "ok"
