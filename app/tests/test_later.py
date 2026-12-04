"""Things arranged for later: the model arranges, the app carries out without a model."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_agent import NOW, Setup

from triage import later
from triage.gateway import GatewayClient
from triage.store import MessageKey, Store
from triage.testing.fake_gateway import FakeGateway, Fault
from triage.testing.fake_llm import Call
from triage.testing.samples import KIM, USER

POLICY = (
    "When someone asks me to lunch, draft a reply saying that I am away. When I have sent or "
    "deleted the draft, move their message to the archive.\n"
    "Archive newsletters a week after they arrive.\n"
)
LUNCH = "<lunch@example.net>"
ARCHIVE_ONCE_DRAFT_GONE = {
    "id": "m1",
    "when": "draft_sent_or_deleted",
    "action": "move",
    "destination": "archive",
}


@pytest.fixture
def setup(
    tmp_path: Path, fake: FakeGateway, client: GatewayClient, store: Store
) -> Iterator[Setup]:
    env = Setup(tmp_path, fake, client, store)
    env.deliver(sender=KIM, subject="Lunch on Thursday?", text="Are you free?\n", message_id=LUNCH)
    env.deliver(
        sender=("Garden Weekly", "news@example.org"),
        subject="Garden Weekly",
        text="This week: pruning.\n",
        message_id="<gw-1@example.org>",
    )
    env.deliver(sender=KIM, subject="No identifier", text="Hello.\n")
    env.sync()
    env.policy.save(POLICY, author="user")
    yield env
    env.chats.close()
    env.later.close()


def key_of(setup: Setup, word: str) -> MessageKey:
    return setup.store.search(word)[0].key


def folder(setup: Setup, name: str) -> dict[int, Any]:
    return setup.fake.accounts["work"].folders[name].messages


def automatic(setup: Setup) -> list[dict[str, Any]]:
    (conversation,) = [c for c in setup.chats.conversations() if c.title == "Automatic actions"]
    return [item.to_json() for item in setup.chats.items(conversation.id)]


def drafted_and_arranged(setup: Setup) -> MessageKey:
    """The policy is applied to the request for lunch: a draft, and an arrangement."""
    key = key_of(setup, "lunch")
    setup.scripted.replies += [
        [
            Call("draft_reply", {"id": "m1", "body": "I am away, sorry."}),
            Call("do_later", ARCHIVE_ONCE_DRAFT_GONE),
        ],
        "I drafted a reply and will archive the message once the draft is sent or deleted.",
    ]
    assert setup.agent.apply_policy(key) is True
    return key


def later_on(setup: Setup, **step: float) -> None:
    """Time passes, and the mail is fetched again."""
    setup.now += timedelta(**step)
    setup.sync()


# ----- arranging


def test_the_policy_leads_to_an_arrangement_and_nothing_is_done_yet(setup: Setup) -> None:
    key = drafted_and_arranged(setup)
    assert len(folder(setup, "Drafts")) == 1
    assert len(folder(setup, "Archive")) == 0, "the rule says later"

    (arrangement,) = setup.later.waiting()
    assert arrangement.key == key
    assert arrangement.message_id == LUNCH
    assert (arrangement.when, arrangement.action, arrangement.destination) == (
        "draft_done",
        "move",
        "archive",
    )
    assert arrangement.origin == "policy"
    assert arrangement.created == NOW

    # The model was offered the tool and told about rules of this kind.
    request = setup.scripted.requests[0]
    assert "do_later" in {t["function"]["name"] for t in request["tools"]}
    assert "Never do now what the rule says to do later" in request["messages"][0]["content"]
    # What was arranged is on record with the automatic actions, with the message.
    items = automatic(setup)
    assert [i["role"] for i in items] == ["notice", "tool", "tool", "assistant"]
    assert items[2]["tool"]["summary"] == (
        "Arranged: move to archive once the draft reply to it has been sent or deleted"
    )
    assert items[2]["messages"][0]["subject"] == "Lunch on Thursday?"


def test_an_arrangement_alone_is_worth_recording(setup: Setup) -> None:
    key = key_of(setup, "pruning")
    setup.scripted.replies += [
        Call(
            "do_later",
            {
                "id": "m1",
                "when": "days_passed",
                "days": 7,
                "action": "move",
                "destination": "Archive",
            },
        ),
        "I will archive the newsletter in a week.",
    ]
    assert setup.agent.apply_policy(key) is True
    assert setup.mail_changed == 0, "nothing in the mailbox has changed"
    (arrangement,) = setup.later.waiting()
    # "Archive" is taken as the role, so that it still means the archive if that is renamed.
    assert (arrangement.when, arrangement.days, arrangement.destination) == ("days", 7, "archive")
    assert f"{arrangement.what()} {arrangement.condition()}" == (
        "Move to archive 7 days after it arrived"
    )


def test_the_same_thing_is_arranged_once(setup: Setup) -> None:
    drafted_and_arranged(setup)
    events = setup.say(
        "Archive the lunch message once I have dealt with the draft.",
        Call("search_mail", {"query": "lunch"}),
        Call("do_later", ARCHIVE_ONCE_DRAFT_GONE),
        "That is arranged already.",
    )
    assert len(setup.later.waiting()) == 1
    summaries = [e.data["tool"]["summary"] for e in events if e.data.get("role") == "tool"]
    assert summaries[-1].startswith("Already arranged: move to archive")


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"when": "tomorrow"}, "when must be one of"),
        ({"action": "delete"}, "action must be one of"),
        ({"when": "days_passed"}, "a number from 1 to 365"),
        ({"when": "days_passed", "days": 0}, "a number from 1 to 365"),
        ({"when": "days_passed", "days": True}, "a number from 1 to 365"),
        ({"when": "days_passed", "days": 2.5}, "a number from 1 to 365"),
        ({"when": "days_passed", "days": "three"}, "a number from 1 to 365"),
        ({"when": "days_passed", "days": -1}, "It counts from the day the message arrived"),
        ({"when": "days_passed", "days": 3, "destination": ""}, "needs a destination"),
        ({"when": "days_passed", "days": 3, "destination": "Nowhere"}, "no folder called"),
        ({"when": "days_passed", "days": 3, "destination": "inbox"}, "already in INBOX"),
        ({"when": "draft_sent_or_deleted"}, "there is no draft reply to this message"),
        ({"id": "m9"}, "no message with the id"),
    ],
)
def test_what_cannot_be_arranged_is_refused(
    setup: Setup, arguments: dict[str, Any], error: str
) -> None:
    call = {"id": "m1", "when": "replied", "action": "move", "destination": "archive"}
    setup.say(
        "Do that later.",
        Call("search_mail", {"query": "lunch"}),
        Call("do_later", {**call, **arguments}),
        "I could not arrange that.",
    )
    result = setup.scripted.last_messages()[-1]["content"]
    assert result.startswith("Error:"), result
    assert error in result
    assert setup.later.waiting() == []


def test_a_reply_cannot_be_waited_for_without_an_identifier(setup: Setup) -> None:
    message = setup.store.get_message(key_of(setup, "identifier"))
    assert message is not None
    assert message.message_id is None
    setup.say(
        "Flag it once I have replied.",
        Call("search_mail", {"query": "identifier"}),
        Call("do_later", {"id": "m1", "when": "replied", "action": "flag"}),
        "I could not arrange that.",
    )
    assert "no identifier" in setup.scripted.last_messages()[-1]["content"]
    assert setup.later.waiting() == []


def test_applying_the_policy_can_only_arrange_for_the_message_that_arrived(setup: Setup) -> None:
    other = key_of(setup, "pruning")
    conversation = setup.chats.find_or_create("Automatic actions")
    assert setup.chats.handle_for(conversation.id, other) == "m1"
    setup.scripted.replies += [
        Call("do_later", {"id": "m1", "when": "days_passed", "days": 1, "action": "move",
                          "destination": "trash"}),
        "No rule applies.",
    ]  # fmt: skip
    assert setup.agent.apply_policy(key_of(setup, "lunch")) is False
    assert setup.later.waiting() == []
    assert "only the message that has just arrived" in setup.scripted.last_messages()[-1]["content"]


# ----- carrying out


def test_the_original_is_archived_once_the_draft_has_been_deleted(setup: Setup) -> None:
    key = drafted_and_arranged(setup)
    changes = setup.mail_changed
    # At once, nothing: the draft exists, though the local copy does not have it yet.
    assert setup.agent.carry_out_arrangements() == 0
    later_on(setup, minutes=5)
    assert setup.agent.carry_out_arrangements() == 0
    (arrangement,) = setup.later.waiting()
    assert arrangement.draft_seen
    assert len(folder(setup, "Archive")) == 0

    # The user deletes the draft in their mail program.
    (draft,) = folder(setup, "Drafts")
    setup.fake.delete_message("work", "Drafts", draft)
    assert setup.agent.carry_out_arrangements() == 0, "not before the mail was fetched again"
    later_on(setup, minutes=5)
    requests = len(setup.scripted.requests)
    assert setup.agent.carry_out_arrangements() == 1
    assert len(setup.scripted.requests) == requests, "no model is asked"
    assert len(folder(setup, "Archive")) == 1
    assert setup.store.get_summary(key) is None
    assert setup.mail_changed == changes + 1
    assert setup.later.waiting() == []
    done = setup.later.get(arrangement.id)
    assert done is not None
    assert (done.state, done.note) == ("done", "Moved 1 message to Archive")

    # What was done is on record with the automatic actions, with a way to the message.
    notice = automatic(setup)[-1]
    assert notice["role"] == "notice"
    assert notice["text"] == (
        "Moved 1 message to Archive, as arranged: the draft reply was sent or deleted"
    )
    assert notice["messages"][0]["folder"] == "Archive"
    # Once done, it is not done again.
    assert setup.agent.carry_out_arrangements() == 0


def test_a_draft_that_was_sent_counts_like_one_that_was_deleted(setup: Setup) -> None:
    drafted_and_arranged(setup)
    later_on(setup, minutes=5)
    assert setup.agent.carry_out_arrangements() == 0
    (draft,) = folder(setup, "Drafts")
    setup.fake.move_directly("work", "Drafts", draft, "Sent")
    later_on(setup, minutes=5)
    assert setup.agent.carry_out_arrangements() == 1
    assert automatic(setup)[-1]["text"].endswith("as arranged: the reply was sent")


def test_a_draft_that_the_user_edits_is_still_the_draft(setup: Setup) -> None:
    drafted_and_arranged(setup)
    later_on(setup, minutes=5)
    assert setup.agent.carry_out_arrangements() == 0
    # A mail program saves the edited draft as a new message and removes the old one.
    (draft,) = folder(setup, "Drafts")
    setup.fake.delete_message("work", "Drafts", draft)
    setup.deliver(
        "Drafts",
        sender=USER,
        to=[KIM],
        subject="Re: Lunch on Thursday?",
        text="I am away until Monday, sorry.\n",
        message_id="<edited@example.org>",
        in_reply_to=LUNCH,
    )
    later_on(setup, minutes=5)
    assert setup.agent.carry_out_arrangements() == 0
    assert len(setup.later.waiting()) == 1
    assert len(folder(setup, "Archive")) == 0


def test_a_draft_that_was_sent_before_the_app_ever_saw_it(setup: Setup) -> None:
    drafted_and_arranged(setup)
    (draft,) = folder(setup, "Drafts")
    setup.fake.move_directly("work", "Drafts", draft, "Sent")
    later_on(setup, seconds=10)
    assert setup.agent.carry_out_arrangements() == 1


def test_a_draft_that_was_deleted_before_the_app_ever_saw_it(setup: Setup) -> None:
    drafted_and_arranged(setup)
    (draft,) = folder(setup, "Drafts")
    setup.fake.delete_message("work", "Drafts", draft)
    # A look at the drafts folder that may have begun before the draft was written proves
    # nothing; one that was made well after it does.
    later_on(setup, seconds=10)
    assert setup.agent.carry_out_arrangements() == 0
    later_on(setup, minutes=5)
    assert setup.agent.carry_out_arrangements() == 1
    assert len(folder(setup, "Archive")) == 1


def arrange(setup: Setup, word: str, **arguments: Any) -> later.Arrangement:
    """The user asks for something to be done later to the message that a word finds."""
    setup.conversation = setup.chats.create().id  # so that the message found is m1
    setup.say(
        "Do that later.",
        Call("search_mail", {"query": word}),
        Call("do_later", {"id": "m1", **arguments}),
        "Arranged.",
    )
    arrangement = setup.later.waiting()[-1]
    assert arrangement.origin == "chat"
    return arrangement


@pytest.mark.parametrize("days", [3, 3.0, "3", " 3 "])
def test_a_number_of_days_is_taken_as_models_write_it(setup: Setup, days: object) -> None:
    arrangement = arrange(
        setup, "pruning", when="days_passed", days=days, action="move", destination="archive"
    )
    assert (arrangement.when, arrangement.days) == ("days", 3)


def test_what_is_arranged_for_a_time_that_is_over_is_done_at_the_next_look(setup: Setup) -> None:
    # "Three days after it arrives", for a message that has been there for longer: the
    # number is the rule's, and nothing has to be worked out from today's date.
    later_on(setup, days=10)
    arrange(setup, "pruning", when="days_passed", days=3, action="move", destination="archive")
    assert setup.agent.carry_out_arrangements() == 1


def test_days_are_counted_from_the_arrival_of_the_message(setup: Setup) -> None:
    arrange(setup, "pruning", when="days_passed", days=7, action="move", destination="archive")
    # The newsletter arrived a day before the test's "now".
    later_on(setup, days=5, hours=23)
    assert setup.agent.carry_out_arrangements() == 0
    later_on(setup, hours=2)
    assert setup.agent.carry_out_arrangements() == 1
    assert automatic(setup)[-1]["text"] == (
        "Moved 1 message to Archive, as arranged: 7 days have passed"
    )


def test_a_reply_is_known_by_the_sent_folder_or_by_the_mark_on_the_message(setup: Setup) -> None:
    lunch = arrange(setup, "lunch", when="replied", action="mark_read")
    news = arrange(setup, "pruning", when="replied", action="flag")
    later_on(setup, minutes=5)
    assert setup.agent.carry_out_arrangements() == 0

    setup.deliver(
        "Sent",
        sender=USER,
        to=[KIM],
        subject="Re: Lunch on Thursday?",
        text="Yes!\n",
        references=["<earlier@example.net>", LUNCH],
    )
    setup.fake.set_flags_directly("work", "INBOX", news.key.uid, ["\\Answered"])
    later_on(setup, minutes=5)
    assert setup.agent.carry_out_arrangements() == 2
    lunch_now = setup.store.get_summary(lunch.key)
    news_now = setup.store.get_summary(news.key)
    assert lunch_now is not None
    assert news_now is not None
    assert (lunch_now.seen, news_now.flagged) == (True, True)
    texts = [item["text"] for item in automatic(setup)]
    assert texts == [
        "Marked 1 message as read, as arranged: you have replied",
        "Marked 1 message as flagged, as arranged: you have replied",
    ]


def test_what_is_already_so_is_not_reported_as_done(setup: Setup) -> None:
    arrangement = arrange(setup, "pruning", when="days_passed", days=1, action="flag")
    setup.fake.set_flags_directly("work", "INBOX", arrangement.key.uid, ["\\Flagged"])
    later_on(setup, days=1)
    assert setup.agent.carry_out_arrangements() == 0
    assert setup.later.waiting() == []
    assert [c for c in setup.chats.conversations() if c.title == "Automatic actions"] == []


def test_an_arrangement_lapses_when_the_user_has_dealt_with_the_message(setup: Setup) -> None:
    arrangement = arrange(
        setup, "pruning", when="days_passed", days=7, action="move", destination="archive"
    )
    setup.fake.move_directly("work", "INBOX", arrangement.key.uid, "Trash")
    later_on(setup, days=8)
    assert setup.agent.carry_out_arrangements() == 0
    assert setup.later.waiting() == []
    lapsed = setup.later.get(arrangement.id)
    assert lapsed is not None
    assert (lapsed.state, lapsed.note) == ("lapsed", "the message is no longer in INBOX")
    assert len(folder(setup, "Archive")) == 0


def test_a_folder_that_was_numbered_afresh_does_not_end_what_was_arranged(setup: Setup) -> None:
    arrangement = arrange(
        setup, "pruning", when="days_passed", days=7, action="move", destination="archive"
    )
    # An earlier message goes, so that the numbers of the later ones really change.
    earlier = min(folder(setup, "INBOX"))
    assert earlier < arrangement.key.uid
    setup.fake.delete_message("work", "INBOX", earlier)
    setup.fake.reset_uid_validity("work", "INBOX")
    later_on(setup, days=1)
    assert setup.store.get_summary(arrangement.key) is None
    assert setup.agent.carry_out_arrangements() == 0
    (waiting,) = setup.later.waiting()
    assert waiting.key.uid_validity != arrangement.key.uid_validity
    assert waiting.key.uid != arrangement.key.uid
    later_on(setup, days=6)
    assert setup.agent.carry_out_arrangements() == 1
    (archived,) = folder(setup, "Archive").values()
    assert b"Garden Weekly" in archived.raw


def test_an_arrangement_does_not_wait_for_ever(setup: Setup) -> None:
    replied = arrange(setup, "lunch", when="replied", action="flag")
    later_on(setup, days=179)
    assert setup.agent.carry_out_arrangements() == 0
    assert len(setup.later.waiting()) == 1
    later_on(setup, days=2)
    assert setup.agent.carry_out_arrangements() == 0
    lapsed = setup.later.get(replied.id)
    assert lapsed is not None
    assert (lapsed.state, lapsed.note) == ("lapsed", "no reply was sent in half a year")


def test_a_failure_of_the_mail_server_is_tried_again(setup: Setup) -> None:
    arrangement = arrange(
        setup, "pruning", when="days_passed", days=1, action="move", destination="archive"
    )
    fault = setup.fake.add_fault(Fault(op="messages/move", remaining=2))
    later_on(setup, days=1)
    assert setup.agent.carry_out_arrangements() == 0
    assert setup.agent.carry_out_arrangements() == 0
    assert len(setup.later.waiting()) == 1
    assert fault.remaining == 0
    assert setup.agent.carry_out_arrangements() == 1
    assert len(folder(setup, "Archive")) == 1

    # One that keeps failing is given up, and says so.
    again = arrange(setup, "lunch", when="days_passed", days=1, action="move", destination="trash")
    setup.fake.add_fault(Fault(op="messages/move"))
    for _ in range(later.MAX_ATTEMPTS):
        assert setup.agent.carry_out_arrangements() == 0
    assert setup.later.waiting() == []
    given_up = setup.later.get(again.id)
    assert given_up is not None
    assert given_up.state == "lapsed"
    assert given_up.note.startswith("it kept failing")
    assert arrangement.id != again.id


def test_a_folder_that_has_gone_ends_the_arrangement(setup: Setup) -> None:
    setup.fake.add_folder("work", "Reading")
    setup.sync()
    arrangement = arrange(
        setup, "pruning", when="days_passed", days=1, action="move", destination="Reading"
    )
    setup.fake.remove_folder("work", "Reading")
    later_on(setup, days=1)
    assert setup.agent.carry_out_arrangements() == 0
    lapsed = setup.later.get(arrangement.id)
    assert lapsed is not None
    assert lapsed.state == "lapsed"
    assert "no folder called Reading" in lapsed.note


def test_what_the_policy_led_to_waits_while_the_policy_is_not_applied(setup: Setup) -> None:
    drafted_and_arranged(setup)
    arrange(setup, "pruning", when="days_passed", days=1, action="flag")
    (draft,) = folder(setup, "Drafts")
    setup.fake.move_directly("work", "Drafts", draft, "Sent")
    later_on(setup, days=1)
    # Only what the user asked for themselves.
    assert setup.agent.carry_out_arrangements(policy_too=False) == 1
    (waiting,) = setup.later.waiting()
    assert waiting.origin == "policy"
    assert setup.agent.carry_out_arrangements() == 1


def test_only_so_many_things_may_wait(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(later, "MAX_WAITING", 1)
    arrange(setup, "pruning", when="days_passed", days=1, action="flag")
    setup.say(
        "And this.",
        Call("search_mail", {"query": "pruning"}),
        Call("do_later", {"id": "m1", "when": "days_passed", "days": 2, "action": "flag"}),
        "I could not.",
    )
    assert "too many things are waiting" in setup.scripted.last_messages()[-1]["content"]
    assert len(setup.later.waiting()) == 1


def test_arrangements_survive_a_restart(setup: Setup, tmp_path: Path) -> None:
    arrangement = arrange(setup, "pruning", when="days_passed", days=3, action="unflag")
    reopened = later.LaterStore(tmp_path / "cache")
    assert reopened.waiting() == [arrangement]
    assert reopened.close_one(arrangement.id, "cancelled", "cancelled by you") is True
    assert reopened.close_one(arrangement.id, "cancelled") is False
    reopened.close()
    assert setup.later.waiting() == []


def test_replies_and_drafts_are_found_by_what_they_refer_to(setup: Setup) -> None:
    for where, identifier in (("Sent", "<reply@example.org>"), ("Drafts", "<draft@example.org>")):
        setup.deliver(
            where,
            sender=USER,
            to=[KIM],
            subject="Re: Lunch on Thursday?",
            message_id=identifier,
            in_reply_to=LUNCH,
        )
    # A message that refers to it from elsewhere, and its own copy in the sent folder.
    setup.deliver("Archive", sender=KIM, subject="Re: Lunch", in_reply_to=LUNCH)
    setup.deliver("Sent", sender=KIM, subject="Lunch on Thursday?", message_id=LUNCH)
    setup.sync()
    sent = setup.store.referring("work", LUNCH, "sent")
    drafts = setup.store.referring("work", LUNCH, "drafts")
    assert [m.message_id for m in sent] == ["<reply@example.org>"]
    assert [m.message_id for m in drafts] == ["<draft@example.org>"]
    assert setup.store.referring("work", "<unknown@example.org>", "sent") == []
    assert setup.store.referring("other", LUNCH, "sent") == []
