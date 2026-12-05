"""Mail from before the months that are cached: found on the mail server, and kept for a while."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_agent import NOW, Setup

from triage import older
from triage.gateway import GatewayClient, q_uids
from triage.store import MessageKey, Store
from triage.testing.fake_gateway import FakeGateway, Fault
from triage.testing.fake_llm import Call
from triage.testing.samples import ALEX, KIM, USER

SAM = ("Sam Okafor", "sam.okafor@example.org")
LONG_AGO = NOW - timedelta(days=400)
CUTOFF = "20 August 2026"


@pytest.fixture
def setup(
    tmp_path: Path, fake: FakeGateway, client: GatewayClient, store: Store
) -> Iterator[Setup]:
    env = Setup(tmp_path, fake, client, store)
    env.deliver(sender=ALEX, subject="Invoice 1042", text="Please pay by Friday.\n")
    # What the user wrote to Sam: once last week, and twice more than a year ago.
    env.deliver("Sent", sender=USER, to=[SAM], subject="Room for the workshop", text="Booked?\n")
    env.old = [  # type: ignore[attr-defined]
        env.deliver(
            "Sent",
            sender=USER,
            to=[SAM],
            subject=f"Zeppelin hangar {number}",
            text=f"Dear Sam, about hangar {number}.\n",
            date=LONG_AGO + timedelta(days=number),
        )
        for number in (1, 2)
    ]
    env.deliver(
        "Archive",
        sender=KIM,
        to=[USER],
        cc=[SAM],
        subject="Zeppelin minutes",
        text="Minutes of the zeppelin meeting.\n",
        date=LONG_AGO,
    )
    env.sync()
    yield env
    env.chats.close()
    env.later.close()
    env.texts.close()


def subjects(setup: Setup, folder: str) -> list[str]:
    return sorted(m.subject for m in setup.store.search("", folder=folder, limit=50))


def results(setup: Setup) -> list[str]:
    return [m["content"] for m in setup.scripted.last_messages() if m["role"] == "tool"]


def searches(setup: Setup) -> list[dict[str, Any]]:
    """What the mail server was asked to search for, since the mail was first fetched."""
    return [s for s in setup.fake.searches if "before" in str(s["query"])]


def steps(events: list[Any]) -> list[str]:
    return [e.data["tool"]["summary"] for e in events if e.kind == "item" and e.data.get("tool")]


def test_the_local_copy_does_not_have_what_is_older(setup: Setup) -> None:
    assert subjects(setup, "Sent") == ["Room for the workshop"]
    assert subjects(setup, "Archive") == []


def test_a_search_that_finds_nothing_here_looks_on_the_mail_server(setup: Setup) -> None:
    # The user asked what they had sent to an address. The messages were more than three
    # months old: their mail program found them, and the assistant said there were none.
    events = setup.say(
        "What did I write to Sam about the hangar?",
        Call("search_mail", {"query": "hangar", "to": "sam.okafor@example.org"}),
        "Two messages about hangars.",
    )
    (result,) = results(setup)
    assert result.startswith("2 messages found:")
    assert "Zeppelin hangar 1" in result
    assert "Zeppelin hangar 2" in result
    assert result.endswith(
        f"Mail from before {CUTOFF} is not kept on this computer, so the mail server was "
        "searched for it as well: 2 older messages came from there."
    )
    assert steps(events) == [
        "Searched for “hangar”, to “sam.okafor@example.org”, also on the mail server: 2 messages"
    ]
    # The user is told what is going on while it takes its time.
    progress = [e.data["text"] for e in events if e.kind == "progress"]
    assert progress == ["Looking on the mail server: Sent", "Looking on the mail server: Archive"]
    # They are in the local copy now, where they can be read and acted on like any other.
    assert subjects(setup, "Sent") == [
        "Room for the workshop",
        "Zeppelin hangar 1",
        "Zeppelin hangar 2",
    ]
    setup.say("Read the first.", Call("read_message", {"id": "m1"}), "It is about hangar 2.")
    assert "about hangar 2" in results(setup)[-1]
    # The inbox is whole in the local copy, and drafts, junk and trash are nobody's idea
    # of old mail: the server was not asked about them.
    assert [search["folder"] for search in searches(setup)] == ["Sent", "Archive"]
    assert searches(setup)[0]["query"] == {
        "and": [
            {"before": "2026-08-20"},
            {"text": "hangar"},
            {"or": [{"to": "sam.okafor@example.org"}, {"cc": "sam.okafor@example.org"}]},
        ]
    }


def test_what_is_found_here_does_not_keep_older_mail_from_being_looked_for(setup: Setup) -> None:
    # One recent message to an address (a single draft, the user said) was enough for the
    # assistant to stop there, and a year of sent mail was not found; and their model did
    # not set "older" for such a question. Now the server is asked whenever what was found
    # here could be taken for everything.
    events = setup.say(
        "What have I sent to Sam?", Call("search_mail", {"to": "okafor"}), "Four messages."
    )
    (result,) = results(setup)
    assert result.startswith("4 messages found:"), "to or cc, in every folder"
    assert "3 older messages came from there" in result
    assert steps(events) == ["Searched for mail to “okafor”, also on the mail server: 4 messages"]
    # The model is told what the local copy holds, and that the server is asked as well.
    request = setup.scripted.requests[0]
    (tool,) = [t for t in request["tools"] if t["function"]["name"] == "search_mail"]
    assert "older" in tool["function"]["parameters"]["properties"]
    assert "of the other folders the mail of the last few months" in tool["function"]["description"]
    assert "also looks on the mail server for older mail" in tool["function"]["description"]
    assert "search with older set to true" in request["messages"][0]["content"]


def test_more_here_than_a_search_returns_is_not_added_to_from_the_server(setup: Setup) -> None:
    # The newest come first, so older mail would not be among what is shown; and looking
    # for it takes time. The result says that there is more, and how to get older mail.
    setup.deliver("Sent", sender=USER, to=[SAM], subject="Catering", text="45 people.\n")
    setup.sync()
    events = setup.say(
        "What did I last send to Sam?",
        Call("search_mail", {"to": "okafor", "limit": 1}),
        Call("search_mail", {"to": "okafor", "limit": 1, "older": True}),
        "The catering numbers.",
    )
    first, second = results(setup)
    assert first.startswith("1 message found:")
    assert "More messages match than are shown here. These are the newest." in first
    assert first.endswith(
        f"Outside the inbox, only mail since {CUTOFF} was searched. For older mail, search "
        "again with older set to true."
    )
    assert "older messages came from there" in second
    assert steps(events) == [
        "Searched for mail to “okafor”: 1 message (there are more)",
        "Searched for mail to “okafor”, also on the mail server: 1 message (there are more)",
    ]


def test_the_sync_leaves_what_a_search_brought_in(setup: Setup) -> None:
    setup.say("Find it.", Call("search_mail", {"query": "zeppelin"}), "Three.")
    assert len(subjects(setup, "Sent")) == 3
    assert subjects(setup, "Archive") == ["Zeppelin minutes"]
    setup.sync()
    assert len(subjects(setup, "Sent")) == 3, "kept, though older than what is cached"

    # A message that has gone from the server goes from the local copy too.
    setup.fake.delete_message("work", "Sent", setup.old[0])  # type: ignore[attr-defined]
    setup.sync()
    assert subjects(setup, "Sent") == ["Room for the workshop", "Zeppelin hangar 2"]

    # After a month in which nobody asked for them again, they are let go.
    setup.now += older.KEEP_FOR - timedelta(days=1)
    setup.sync()
    assert "Zeppelin hangar 2" in subjects(setup, "Sent")
    setup.now += timedelta(days=2)
    setup.sync()
    assert subjects(setup, "Archive") == []
    assert "Zeppelin hangar 2" not in subjects(setup, "Sent")


def test_a_search_that_finds_them_again_keeps_them_longer(setup: Setup) -> None:
    setup.say("Find it.", Call("search_mail", {"query": "hangar"}), "Two.")
    setup.now += older.KEEP_FOR - timedelta(days=1)
    setup.conversation = setup.chats.create().id
    events = setup.say("Again.", Call("search_mail", {"query": "hangar", "older": True}), "Two.")
    assert results(setup)[-1].endswith("what it has of that kind is here already.")
    assert steps(events) == ["Searched for “hangar”, also on the mail server: 2 messages"]
    setup.now += timedelta(days=5)
    setup.sync()
    assert len(subjects(setup, "Sent")) == 3, "both old ones are still there"


def test_nothing_on_the_server_either_is_said_so(setup: Setup) -> None:
    setup.say("Find it.", Call("search_mail", {"query": "submarine"}), "Nothing.")
    assert results(setup) == [
        f"No messages found. The mail server was searched as well, for mail from before {CUTOFF}: "
        "it has none that matches."
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        {"folder": "INBOX", "query": "hangar"},  # all of the inbox is here
        {"query": "hangar", "days": 30},  # and all of the last month
        {"query": "hangar", "needs_reply": True},  # only known of mail that was analysed
        {"folder": "Sent", "unread_only": True},  # nothing to look for
    ],
)
def test_the_server_is_not_asked_where_it_could_not_add_anything(
    setup: Setup, arguments: dict[str, Any]
) -> None:
    setup.say("Find it.", Call("search_mail", arguments), "Nothing.")
    assert searches(setup) == []
    assert "mail server" not in results(setup)[0]


def test_how_far_back_a_search_reaches_can_be_limited(setup: Setup) -> None:
    # "days" still means what it says, on the server too.
    setup.say("Find it.", Call("search_mail", {"query": "hangar", "days": 365}), "Nothing.")
    assert results(setup)[0].startswith("No messages found. The mail server was searched")
    setup.say("Find it.", Call("search_mail", {"query": "hangar", "days": 500}), "Two.")
    assert results(setup)[-1].startswith("2 messages found:")


def test_a_folder_is_known_by_the_name_that_the_list_of_folders_gives_it(setup: Setup) -> None:
    # The user's model named a folder as the list of folders shows it, with its account in
    # front. No folder is called that, so the search found nothing, whatever it looked for.
    events = setup.say(
        "What did I send to Sam?",
        Call("list_folders"),
        Call("search_mail", {"to": "okafor", "folder": "work: Sent"}),
        Call("search_mail", {"to": "okafor", "folder": "work: Sent (sent)"}),
        Call("search_mail", {"to": "okafor", "folder": "sent"}),
        Call("search_mail", {"to": "okafor", "folder": "work: Sent Items"}),
        "One recent message.",
    )
    listed, *found, unknown = results(setup)
    assert "work: Sent (sent)" in listed
    # The one of last week, and the two of long ago that the mail server has in that folder.
    assert all(result.startswith("3 messages found:") for result in found)
    assert unknown == (
        "Error: there is no folder called work: Sent Items. The folders are: Archive, Drafts, "
        "INBOX, Junk, Sent, Trash"
    )
    assert steps(events)[1] == (
        "Searched for mail to “okafor”, in Sent, also on the mail server: 3 messages"
    )


def test_a_message_can_be_moved_to_a_folder_named_with_its_account(setup: Setup) -> None:
    setup.say(
        "Archive the invoice.",
        Call("search_mail", {"query": "invoice"}),
        Call("move_messages", {"ids": ["m1"], "destination": "work: Archive"}),
        "Done.",
    )
    assert len(setup.fake.folder("work", "Archive").messages) == 2


def test_what_the_server_cannot_be_asked_for_is_said(setup: Setup) -> None:
    setup.say("Find it.", Call("search_mail", {"query": "Zürich hangar"}), "Nothing.")
    assert results(setup) == [
        "No messages found. Older mail was not looked for on the mail server: the mail server "
        "can only be searched for words in plain ASCII letters (no accents or other scripts)."
    ]


def test_a_folder_that_cannot_be_searched_does_not_spoil_the_rest(setup: Setup) -> None:
    setup.fake.add_fault(Fault("imap_error", "busy", op="messages/search", folder="Sent"))
    setup.say("Find it.", Call("search_mail", {"query": "zeppelin"}), "One.")
    (result,) = results(setup)
    assert result.startswith("1 message found:")
    assert "Zeppelin minutes" in result
    assert "Not everything could be searched (Sent: " in result


def test_only_so_much_is_fetched_for_one_search(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(older, "PER_FOLDER", 1)
    setup.say("Find it.", Call("search_mail", {"query": "hangar"}), "One.")
    (result,) = results(setup)
    # The newest of them, and word that there are more.
    assert result.startswith("1 message found:")
    assert "Zeppelin hangar 2" in result
    assert "The server has more that match than were fetched: narrow the search" in result


def test_the_query_for_the_server_says_what_the_search_asked_for() -> None:
    query = older.server_query(
        'hangar subject:"zeppelin minutes" from:kim to:sam body:booked* !!',
        sender="Kim",
        recipient=" okafor ",
        unread=True,
        flagged=None,
        since=date(2025, 1, 1),
        before=date(2026, 8, 20),
    )
    assert query == {
        "and": [
            {"before": "2026-08-20"},
            {"since": "2025-01-01"},
            {"text": "hangar"},
            {"subject": "zeppelin minutes"},
            {"from": "kim"},
            {"or": [{"to": "sam"}, {"cc": "sam"}]},
            {"body": "booked"},
            {"from": "Kim"},
            {"or": [{"to": "okafor"}, {"cc": "okafor"}]},
            {"seen": False},
        ]
    }
    with pytest.raises(older.NotSearchableError, match="at most 200 characters"):
        older.server_query("x" * 201, before=date(2026, 8, 20))
    with pytest.raises(older.NotSearchableError, match="too many words"):
        older.server_query(" ".join(f"w{n}" for n in range(25)), before=date(2026, 8, 20))


def test_given_uids_are_asked_for_as_runs() -> None:
    assert q_uids([7, 3, 4, 5, 9, 9]) == [{"uid": [3, 5]}, {"uid": [7, 7]}, {"uid": [9, 9]}]
    assert q_uids([]) == []


def test_a_message_that_is_kept_is_one_that_a_search_brought_in(setup: Setup) -> None:
    # What the sync fetched is not kept beyond its months because a search found it too.
    recent = setup.store.search("workshop", folder="Sent")[0].key
    setup.say("Find it.", Call("search_mail", {"to": "okafor", "older": True}), "Four.")
    kept = setup.store.kept("work", "Sent", setup.now)
    assert recent.uid not in kept
    assert kept == set(setup.old)  # type: ignore[attr-defined]
    assert isinstance(recent, MessageKey)
