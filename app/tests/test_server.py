"""The app's HTTP API, with the fake gateway and a scripted model behind it."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from triage import server
from triage.agent import AUTOMATIC_TITLE
from triage.chats import encode_key
from triage.gateway import Recipient
from triage.llm import LlmLoadingError
from triage.server import KEEP_ALIVE_SECONDS, App
from triage.store import MessageKey
from triage.testing.fake_gateway import FakeGateway
from triage.testing.fake_llm import Call, Failure, ScriptedLlm
from triage.testing.samples import ALEX, KIM, make_message, make_pdf

NOW = datetime.now(UTC)


class Setup:
    def __init__(self, tmp_path: Path, fake: FakeGateway):
        self.fake = fake
        self.scripted = ScriptedLlm()
        fake.llm_handler = self.scripted.handler
        web = tmp_path / "web"
        web.mkdir(exist_ok=True)
        (web / "index.html").write_text("<!doctype html><title>Email Triage</title>")
        (web / "app.js").write_text("console.log('hi')")
        self.app = App(
            gateway_url="http://gateway.test",
            cache_dir=tmp_path / "cache",
            config_dir=tmp_path / "config",
            transport=fake.transport(),
            web_dir=web,
        )
        self.http = TestClient(self.app.asgi)

    def deliver(self, **kwargs: Any) -> int:
        kwargs.setdefault("date", NOW - timedelta(hours=5))
        flags = kwargs.pop("flags", ())
        return self.fake.add_message(
            "work", "INBOX", make_message(**kwargs), flags=flags, internal_date=kwargs["date"]
        )

    def chat(self, conversation: int, text: str, **more: Any) -> list[tuple[str, dict[str, Any]]]:
        response = self.http.post(
            f"/api/conversations/{conversation}/messages", json={"text": text, **more}
        )
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        events = []
        for block in response.text.strip().split("\n\n"):
            lines = dict(line.split(": ", 1) for line in block.split("\n"))
            events.append((lines["event"], json.loads(lines["data"])))
        return events


@pytest.fixture
def setup(tmp_path: Path, fake: FakeGateway) -> Iterator[Setup]:
    env = Setup(tmp_path, fake)
    env.deliver(sender=ALEX, subject="Invoice 1042", text="Please pay invoice 1042.\n")
    env.deliver(
        sender=KIM,
        subject="Newsletter",
        text="Plain version\n\nOn Monday, Robin wrote:\n> earlier text\n",
        html='<p>Hello <b>Robin</b></p><img src="https://tracker.example/p.gif"><script>alert(1)</script>',
        attachments=[("report.pdf", "application/pdf", b"%PDF-")],
    )
    assert env.app.sync.sync_all().errors == []
    yield env
    env.app.close()


def test_health_status_and_static_files(setup: Setup) -> None:
    assert setup.http.get("/healthz").json() == {"status": "ok"}
    status = setup.http.get("/api/status").json()
    assert status["accounts"] == [
        {"id": "work", "address": "robin@example.org", "display_name": "Robin Tester"}
    ]
    assert status["llm"] == {
        "available": True,
        "loading": False,
        "model": "scripted-test-model",
        "error": None,
    }
    assert status["sync"]["state"] == "idle"
    assert status["sync"]["messages_done"] == 2
    assert status["reading"] == {"done": 0, "total": 0, "waiting": None}
    assert status["policy"] == {"done": 0, "total": 0, "waiting": None}
    assert {"account": "work", "folder": "INBOX", "total": 2, "unread": 2} in status["counts"]
    assert status["pending_change_requests"] == 0
    assert status["notices"] == []

    page = setup.http.get("/")
    assert page.status_code == 200
    assert "Email Triage" in page.text
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["cache-control"] == "no-cache"
    assert setup.http.get("/app.js").status_code == 200
    assert setup.http.post("/api/sync").status_code == 202

    missing = setup.http.get("/api/nope")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


def test_the_app_keeps_idle_connections_longer_than_the_relay_does() -> None:
    # The gateway's relay gives up an unused connection after 90 seconds (its HTTP client's
    # setting). If the app closed it first, a request sent at that moment would be lost.
    assert KEEP_ALIVE_SECONDS > 90


def test_llm_unavailable_is_reported(setup: Setup) -> None:
    setup.fake.llm_handler = None
    status = setup.http.get("/api/status").json()
    assert status["llm"]["available"] is False
    assert status["llm"]["error"]


def test_a_model_that_is_still_loading_is_not_a_failure(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "LLM_STATUS_AGE_WAITING", 0.0)
    setup.scripted.loading = True
    loading = {"available": False, "loading": True, "model": None, "error": None}
    assert setup.http.get("/api/status").json()["llm"] == loading
    assert setup.http.get("/api/status").json()["llm"] == loading

    # A question asked meanwhile is answered with what is the matter.
    conversation = setup.http.post("/api/conversations").json()["id"]
    events = setup.chat(conversation, "What is new?")
    assert events[-2][0] == "error"
    assert "still loading" in events[-2][1]["message"]

    # Loading does not go on for ever: after the limit it is reported like any failure.
    monkeypatch.setattr(server, "LLM_LOADING_LIMIT", 0.0)
    stuck = setup.http.get("/api/status").json()["llm"]
    assert stuck["available"] is False
    assert stuck["loading"] is False
    assert "has been loading for more than" in stuck["error"]

    setup.scripted.loading = False
    ready = setup.http.get("/api/status").json()["llm"]
    assert ready["available"] is True
    assert ready["loading"] is False
    assert ready["model"] == "scripted-test-model"


def test_a_model_that_loads_a_second_time_gets_the_whole_time_again(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "LLM_STATUS_AGE", 0.0)
    monkeypatch.setattr(server, "LLM_STATUS_AGE_WAITING", 0.0)
    clock = [1000.0]
    monkeypatch.setattr(server, "_monotonic", lambda: clock[0])

    def llm() -> dict[str, Any]:
        return dict(setup.http.get("/api/status").json()["llm"])

    setup.scripted.loading = True
    assert llm()["loading"] is True
    clock[0] += server.LLM_LOADING_LIMIT - 1
    assert llm()["loading"] is True
    clock[0] += 2
    assert llm()["loading"] is False
    # It was restarted (with another model, say), and loads again.
    setup.scripted.loading = False
    assert llm()["available"] is True
    setup.scripted.loading = True
    clock[0] += 5
    assert llm()["loading"] is True


def test_chat_streams_events_and_stores_the_conversation(setup: Setup) -> None:
    conversation = setup.http.post("/api/conversations").json()["id"]
    setup.scripted.replies += [Call("search_mail", {"query": "invoice"}), "See [m1]."]
    events = setup.chat(conversation, "What should I pay?")
    # One message found here: the mail server is asked for older ones, and says where.
    assert [kind for kind, _ in events].count("progress") >= 1
    events = [(kind, data) for kind, data in events if kind != "progress"]
    assert [kind for kind, _ in events] == ["item", "item", "delta", "delta", "item", "done"]
    assert events[1][1]["tool"]["name"] == "search_mail"
    card = events[1][1]["messages"][0]
    assert card["handle"] == "m1"
    assert card["subject"] == "Invoice 1042"
    assert events[4][1]["text"] == "See [m1]."

    stored = setup.http.get(f"/api/conversations/{conversation}").json()
    assert stored["title"] == "What should I pay?"
    assert [item["role"] for item in stored["items"]] == ["user", "tool", "assistant"]
    assert all("llm" not in item for item in stored["items"])
    listed = setup.http.get("/api/conversations").json()["conversations"]
    assert [c["id"] for c in listed] == [conversation]

    # The card's key opens the message.
    message = setup.http.get(f"/api/messages/{card['key']}").json()
    assert message["subject"] == "Invoice 1042"
    assert message["from"] == [{"name": "Alex Sample", "address": "alex@example.com"}]
    assert message["text"]["body"].strip() == "Please pay invoice 1042."
    assert message["has_html"] is False

    for bad in [
        ("/api/conversations/999", "get", None),
        ("/api/conversations/999/messages", "post", {"text": "x"}),
        (f"/api/conversations/{conversation}/messages", "post", {"text": "  "}),
        (f"/api/conversations/{conversation}/messages", "post", {"text": "x" * 20_001}),
        (f"/api/conversations/{conversation}/messages", "post", ["not", "an", "object"]),
    ]:
        path, method, body = bad
        response = setup.http.request(method, path, json=body)
        assert response.status_code in (400, 404), path
        assert "error" in response.json()


def test_only_one_question_at_a_time(setup: Setup) -> None:
    conversation = setup.http.post("/api/conversations").json()["id"]
    assert setup.app._agent_lock.acquire(blocking=False)
    try:
        events = setup.chat(conversation, "Hello?")
    finally:
        setup.app._agent_lock.release()
    assert [kind for kind, _ in events] == ["error", "done"]
    assert "busy" in events[0][1]["message"]
    assert setup.http.get(f"/api/conversations/{conversation}").json()["items"] == []


def test_a_conversation_can_be_deleted(setup: Setup) -> None:
    kept = setup.http.post("/api/conversations").json()["id"]
    gone = setup.http.post("/api/conversations").json()["id"]
    setup.scripted.replies += [Call("search_mail", {"query": "invoice"}), "See [m1]."]
    setup.chat(gone, "What should I pay?")

    assert setup.http.post(f"/api/conversations/{gone}/delete").json() == {}

    listed = setup.http.get("/api/conversations").json()["conversations"]
    assert [c["id"] for c in listed] == [kept]
    assert setup.http.get(f"/api/conversations/{gone}").status_code == 404
    assert (
        setup.http.post(f"/api/conversations/{gone}/messages", json={"text": "x"}).status_code
        == 404
    )
    # Deleting it again, or one that never was, is an error that says so.
    for missing in (gone, 999):
        response = setup.http.post(f"/api/conversations/{missing}/delete")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
    # The mail that the conversation was about is still there.
    assert setup.app.store.search("invoice")


def test_a_conversation_in_which_the_assistant_works_is_not_deleted(setup: Setup) -> None:
    busy = setup.http.post("/api/conversations").json()["id"]
    other = setup.http.post("/api/conversations").json()["id"]
    automatic = setup.app.chats.find_or_create(AUTOMATIC_TITLE).id

    # While the assistant answers in one conversation, that one stays; others may go.
    assert setup.app._agent_lock.acquire(blocking=False)
    setup.app._answering = busy
    try:
        refused = setup.http.post(f"/api/conversations/{busy}/delete")
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "busy"
        assert setup.http.post(f"/api/conversations/{other}/delete").status_code == 200
        # While it works on its own (the policy on new mail), it writes to the automatic one.
        setup.app._answering = None
        assert setup.http.post(f"/api/conversations/{automatic}/delete").status_code == 409
        assert setup.http.post(f"/api/conversations/{busy}/delete").status_code == 200
    finally:
        setup.app._answering = None
        setup.app._agent_lock.release()
    listed = setup.http.get("/api/conversations").json()["conversations"]
    assert [c["id"] for c in listed] == [automatic]

    # Once it is free, the automatic conversation can be deleted too. The next automatic
    # action starts a new one.
    assert setup.http.post(f"/api/conversations/{automatic}/delete").status_code == 200
    assert setup.app.chats.find_or_create(AUTOMATIC_TITLE).id > automatic
    # And the lock was given back each time.
    assert not setup.app._agent_lock.locked()


def test_answering_is_known_only_while_it_lasts(setup: Setup) -> None:
    conversation = setup.http.post("/api/conversations").json()["id"]
    seen: list[int | None] = []
    reply = setup.app.agent.reply

    def watched(*args: Any, **kwargs: Any) -> Any:
        seen.append(setup.app._answering)
        return reply(*args, **kwargs)

    setup.app.agent.reply = watched  # type: ignore[method-assign]
    setup.scripted.replies += ["Hello."]
    setup.chat(conversation, "Hi")
    assert seen == [conversation]
    assert setup.app._answering is None


def test_html_messages_are_served_for_a_sandboxed_frame(setup: Setup) -> None:
    found = setup.http.get("/api/search", params={"q": "newsletter"}).json()["messages"]
    assert len(found) == 1
    key = found[0]["key"]
    message = setup.http.get(f"/api/messages/{key}").json()
    assert message["has_html"] is True
    assert message["blocked_remote_content"] == 1
    assert message["attachments"] == [
        {
            "number": 1,
            "filename": "report.pdf",
            "content_type": "application/pdf",
            "size": 5,
            "readable": True,
        }
    ]
    assert message["text"]["body"].strip() == "Plain version"
    assert "earlier text" in message["text"]["quoted"]

    html = setup.http.get(f"/api/messages/{key}/html")
    assert html.status_code == 200
    policy = html.headers["content-security-policy"]
    assert "default-src 'none'" in policy
    assert "sandbox" in policy
    assert "<b>Robin</b>" in html.text
    assert "tracker.example" not in html.text
    assert "alert(1)" not in html.text
    assert "<script" not in html.text.lower()

    plain = setup.http.get("/api/search", params={"q": "invoice"}).json()["messages"][0]["key"]
    assert setup.http.get(f"/api/messages/{plain}/html").status_code == 404
    assert setup.http.get("/api/messages/garbage").status_code == 404
    assert setup.http.get("/api/messages/garbage/html").status_code == 404
    assert setup.http.get("/api/search", params={"limit": "x"}).status_code == 400
    unread = setup.http.get("/api/search", params={"unread": "1", "limit": "1"}).json()["messages"]
    assert len(unread) == 1


def test_activity_and_undo(setup: Setup) -> None:
    conversation = setup.http.post("/api/conversations").json()["id"]
    setup.scripted.replies += [
        Call("search_mail", {"query": "invoice"}),
        Call("move_messages", {"ids": ["m1"], "destination": "trash"}),
        "Moved.",
    ]
    setup.chat(conversation, "Delete the invoice")
    trash = setup.fake.accounts["work"].folders["Trash"].messages
    assert len(trash) == 1

    entries = setup.http.get("/api/activity").json()["entries"]
    assert len(entries) == 1
    assert entries[0]["summary"] == "Moved 1 message from INBOX to Trash"
    assert entries[0]["undoable"] is True
    assert entries[0]["undone"] is False

    assert setup.http.post(f"/api/activity/{entries[0]['seq']}/undo").status_code == 200
    assert len(trash) == 0
    assert len(setup.fake.accounts["work"].folders["INBOX"].messages) == 2
    # The undo is shown at the entry that it undid. The move back is in the gateway's log
    # like everything else, and is not listed as something new that was done.
    after = setup.http.get("/api/activity").json()
    assert [(e["seq"], e["undone"]) for e in after["entries"]] == [(1, True)]
    assert after["last_seq"] == 2
    assert setup.app.chats.undoing() == {1: 2}
    # The message is back at once, in the local copy too, and "m1" still means it.
    assert [m.subject for m in setup.app.store.list_folder("work", "INBOX")].count(
        "Invoice 1042"
    ) == 1
    setup.scripted.replies += [Call("read_message", {"id": "m1"}), "It is the invoice."]
    events = setup.chat(conversation, "What does it say?")
    tools = [data["tool"] for kind, data in events if kind == "item" and data.get("tool")]
    assert [tool["ok"] for tool in tools] == [True], tools
    assert setup.http.post(f"/api/activity/{entries[0]['seq']}/undo").status_code == 400
    assert setup.http.post("/api/activity/99/undo").status_code == 404
    assert setup.http.get("/api/activity", params={"after": "x"}).status_code == 400


def _folders(found: dict[str, Any]) -> list[str]:
    return [card["folder"] for card in found["messages"]]


def test_the_messages_of_an_operation_are_found_where_they_are_now(setup: Setup) -> None:
    gateway = setup.app.gateway
    work = setup.fake.accounts["work"]
    uids = sorted(work.folders["INBOX"].messages)
    inbox = gateway.folder_status("work", "INBOX").uid_validity
    gateway.set_flags("work", "INBOX", inbox, uids, add=["\\Seen"])
    moved = gateway.move_messages("work", "INBOX", inbox, uids, "Archive")

    def messages(seq: int) -> dict[str, Any]:
        response = setup.http.get(f"/api/activity/{seq}/messages")
        assert response.status_code == 200, response.text
        return dict(response.json())

    entries = setup.http.get("/api/activity").json()["entries"]
    assert [entry["messages"] for entry in entries] == [2, 2]

    # The mail has not been fetched again yet: the app knows the messages at their old place.
    assert _folders(messages(2)) == ["INBOX", "INBOX"]
    assert setup.app.sync.sync_all().errors == []
    found = messages(2)
    assert _folders(found) == ["Archive", "Archive"]
    assert found["missing"] == 0
    assert [card["subject"] for card in found["messages"]] == ["Invoice 1042", "Newsletter"]
    assert found["messages"][0]["unread"] is False
    # A card is what the viewer needs in order to show the message.
    opened = setup.http.get(f"/api/messages/{found['messages'][0]['key']}").json()
    assert opened["subject"] == "Invoice 1042"
    # The messages that were marked as read before are followed to where they went.
    assert _folders(messages(1)) == ["Archive", "Archive"]

    # One is moved on through the app, and that move is undone: both are followed.
    archive = moved.destination_uid_validity
    assert archive is not None
    first = moved.moved[0].new_uid
    assert first is not None
    gateway.move_messages("work", "Archive", archive, [first], "Trash")
    assert setup.app.sync.sync_all().errors == []
    assert _folders(messages(2)) == ["Trash", "Archive"]
    assert _folders(messages(3)) == ["Trash"]
    assert setup.http.post("/api/activity/3/undo").status_code == 200
    assert setup.app.sync.sync_all().errors == []
    assert _folders(messages(2)) == ["Archive", "Archive"]
    assert _folders(messages(3)) == ["Archive"]
    assert _folders(messages(1)) == ["Archive", "Archive"]

    # What happens outside the app cannot be followed: the message is reported as missing.
    gone = max(work.folders["Archive"].messages)
    del work.folders["Archive"].messages[gone]
    assert setup.app.sync.sync_all().errors == []
    found = messages(2)
    assert len(found["messages"]) == 1
    assert found["missing"] == 1

    assert setup.http.get("/api/activity/99/messages").status_code == 404


def test_the_list_says_which_message_an_operation_was_about(setup: Setup) -> None:
    gateway = setup.app.gateway
    inbox = gateway.folder_status("work", "INBOX").uid_validity
    uids = sorted(setup.fake.accounts["work"].folders["INBOX"].messages)
    gateway.set_flags("work", "INBOX", inbox, uids, add=["\\Seen"])
    gateway.move_messages("work", "INBOX", inbox, uids[:1], "Archive")
    gateway.create_folder("work", "Projects")

    entries = setup.http.get("/api/activity").json()["entries"]
    assert [(e["op"], e["messages"], e["about"]) for e in entries] == [
        # Of several messages, the first.
        ("flags", 2, {"from": "Alex Sample", "subject": "Invoice 1042"}),
        ("move", 1, {"from": "Alex Sample", "subject": "Invoice 1042"}),
        ("create_folder", 0, None),
    ]


def test_a_message_that_was_moved_can_be_shown_however_old_it_is(setup: Setup) -> None:
    """Of the archive, the local copy keeps the last months only. A message from the inbox
    that is older than that used to be gone from the local copy once it had been moved
    there, and the list of what was done could not show it."""
    long_ago = datetime.now(UTC) - timedelta(days=200)
    for subject in ("Old minutes", "Old agenda"):
        setup.deliver(sender=KIM, subject=subject, text="From long ago.\n", date=long_ago)
    assert setup.app.sync.sync_all().errors == []
    minutes = setup.app.store.search("minutes")[0]
    agenda = setup.app.store.search("agenda")[0]

    # Moved by the assistant: the local copy follows the message, and keeps it.
    conversation = setup.http.post("/api/conversations").json()["id"]
    setup.scripted.replies += [
        Call("search_mail", {"query": "minutes"}),
        Call("move_messages", {"ids": ["m1"], "destination": "archive"}),
        "Archived.",
    ]
    setup.chat(conversation, "Archive the old minutes")
    assert setup.app.sync.sync_all().errors == []
    assert setup.app.sync.sync_all().errors == []
    found = setup.http.get("/api/activity/1/messages").json()
    assert [(c["folder"], c["subject"]) for c in found["messages"]] == [("Archive", "Old minutes")]
    assert found["missing"] == 0
    assert setup.http.get(f"/api/messages/{encode_key(minutes.key)}").json()["folder"] == "Archive"

    # Moved before the app did that (here: straight through the gateway), and fetched
    # again since: the local copy has it nowhere. It is fetched from the mail server.
    setup.app.gateway.move_messages(
        "work", "INBOX", agenda.key.uid_validity, [agenda.key.uid], "Archive"
    )
    assert setup.app.sync.sync_all().errors == []
    assert setup.app.store.search("agenda") == []
    listed = setup.http.get("/api/activity").json()
    assert [e["about"] for e in listed["entries"]] == [
        {"from": "Kim Placeholder", "subject": "Old minutes"},
        {"from": "Kim Placeholder", "subject": "Old agenda"},
    ]
    assert listed["more"] is False
    found = setup.http.get("/api/activity/2/messages").json()
    assert [(c["folder"], c["subject"]) for c in found["messages"]] == [("Archive", "Old agenda")]
    # It stays for a while, through the syncs that follow.
    assert setup.app.sync.sync_all().errors == []
    assert setup.http.get(f"/api/messages/{encode_key(agenda.key)}").json()["subject"] == (
        "Old agenda"
    )

    # What is gone from the server as well is asked for once, and then reported missing.
    archive = setup.fake.accounts["work"].folders["Archive"]
    for uid in list(archive.messages):
        del archive.messages[uid]
    assert setup.app.sync.sync_all().errors == []

    def fetches() -> int:
        return sum(path == "/v1/messages/fetch" for _, path in setup.fake.requests)

    before = fetches()
    for _ in range(2):
        assert setup.http.get("/api/activity/2/messages").json() == {"messages": [], "missing": 1}
        assert [e["about"] for e in setup.http.get("/api/activity").json()["entries"]] == [
            None,
            None,
        ]
    # Each of the two messages once, however often the list is asked for.
    assert fetches() - before == 2
    gone = setup.http.get(f"/api/messages/{encode_key(agenda.key)}")
    assert gone.status_code == 404
    assert "moved to Archive, and is no longer there" in gone.json()["error"]["message"]


def test_the_list_fetches_what_it_lacks_a_few_messages_at_a_time(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "ACTIVITY_FETCHED", 2)
    long_ago = datetime.now(UTC) - timedelta(days=200)
    for number in range(5):
        setup.deliver(sender=KIM, subject=f"Old note {number}", text="Long ago.\n", date=long_ago)
    assert setup.app.sync.sync_all().errors == []
    inbox = setup.app.gateway.folder_status("work", "INBOX").uid_validity
    for note in setup.app.store.search("note", limit=10):
        setup.app.gateway.move_messages("work", "INBOX", inbox, [note.key.uid], "Archive")
    assert setup.app.sync.sync_all().errors == []
    assert setup.app.store.search("note") == []

    def named() -> tuple[list[bool], bool]:
        listed = setup.http.get("/api/activity").json()
        return [e["about"] is not None for e in listed["entries"]], listed["more"]

    # The newest entries first; and it says for as long as there may be more to fetch.
    assert named() == ([False, False, False, True, True], True)
    assert named() == ([False, True, True, True, True], True)
    assert named() == ([True] * 5, False)
    # One that is gone from the server is asked for once, and then no longer counted.
    archive = setup.fake.accounts["work"].folders["Archive"]
    del archive.messages[min(archive.messages)]
    assert setup.app.sync.sync_all().errors == []
    assert named() == ([False, True, True, True, True], False)
    assert named() == ([False, True, True, True, True], False)


def test_the_draft_of_an_operation_and_operations_without_messages(setup: Setup) -> None:
    gateway = setup.app.gateway
    gateway.create_folder("work", "Projects")
    gateway.create_draft(
        "work", to=[Recipient(ALEX[1], "Alex Sample")], subject="Question", body="When?\n"
    )
    entries = setup.http.get("/api/activity").json()["entries"]
    assert [(entry["op"], entry["messages"]) for entry in entries] == [
        ("create_folder", 0),
        ("draft", 1),
    ]
    nothing = {"messages": [], "missing": 0}
    assert setup.http.get("/api/activity/1/messages").json() == nothing
    # Not fetched yet.
    assert setup.http.get("/api/activity/2/messages").json() == {"messages": [], "missing": 1}
    assert setup.app.sync.sync_all().errors == []
    found = setup.http.get("/api/activity/2/messages").json()
    assert found["missing"] == 0
    assert [(card["folder"], card["subject"]) for card in found["messages"]] == [
        ("Drafts", "Question")
    ]


def test_a_long_log_is_read_to_its_end_and_its_latest_part_is_shown(setup: Setup) -> None:
    for number in range(1, 1206):
        setup.fake._append_log({"account": "work", "op": "create_folder", "folder": f"F{number}"})
    listed = setup.http.get("/api/activity").json()
    assert listed["last_seq"] == 1205
    assert [entry["seq"] for entry in listed["entries"]] == list(range(706, 1206))
    assert listed["entries"][-1]["summary"] == "Created the folder F1205"

    # Later entries are added to what was read (the gateway is asked for those only).
    setup.fake._append_log({"account": "work", "op": "create_folder", "folder": "Latest"})
    asked: list[str] = []
    original = setup.fake._log

    def log(query: dict[str, str]) -> object:
        asked.append(query.get("after", "0"))
        return original(query)

    setup.fake._log = log  # type: ignore[method-assign]
    listed = setup.http.get("/api/activity", params={"after": "1204"}).json()
    assert [entry["seq"] for entry in listed["entries"]] == [1205, 1206]
    assert asked == ["1205"]

    # A log that has begun again (the gateway's data was removed) is read afresh.
    del setup.fake.log_entries[3:]
    listed = setup.http.get("/api/activity").json()
    assert listed["last_seq"] == 3
    assert [entry["seq"] for entry in listed["entries"]] == [1, 2, 3]


def test_policy_editing_history_and_proposals(setup: Setup) -> None:
    assert setup.http.get("/api/policy").json() == {"text": "", "updated": None, "proposals": []}
    assert setup.http.put("/api/policy", json={"text": "Archive newsletters."}).status_code == 200
    assert setup.http.put("/api/policy", json={"text": 5}).status_code == 400

    conversation = setup.http.post("/api/conversations").json()["id"]
    setup.scripted.replies += [
        Call("propose_policy_change", {"new_policy": "Archive newsletters.\nFlag invoices."}),
        "I proposed it.",
    ]
    events = setup.chat(conversation, "From now on flag invoices")
    proposal = events[1][1]["policy_proposal"]
    assert proposal["state"] == "pending"
    assert setup.http.get("/api/status").json()["pending_policy_proposals"] == 1

    policy = setup.http.get("/api/policy").json()
    assert policy["text"] == "Archive newsletters.\n"
    assert policy["proposals"][0]["id"] == proposal["id"]
    assert (
        setup.http.post(
            f"/api/policy/proposals/{proposal['id']}", json={"accept": "yes"}
        ).status_code
        == 400
    )
    assert (
        setup.http.post(
            f"/api/policy/proposals/{proposal['id']}", json={"accept": True}
        ).status_code
        == 200
    )
    assert (
        setup.http.post(
            f"/api/policy/proposals/{proposal['id']}", json={"accept": True}
        ).status_code
        == 400
    )
    assert setup.http.get("/api/policy").json()["text"] == "Archive newsletters.\nFlag invoices.\n"

    # The conversation shows the proposal with its current state.
    items = setup.http.get(f"/api/conversations/{conversation}").json()["items"]
    assert items[1]["policy_proposal"]["state"] == "accepted"

    versions = setup.http.get("/api/policy/history").json()["versions"]
    assert [v["summary"] for v in versions] == ["Suggested by the assistant", "Edited by the user"]
    old = setup.http.get(f"/api/policy/history/{versions[1]['id']}").json()
    assert old == {"text": "Archive newsletters.\n"}
    assert setup.http.get("/api/policy/history/zzz").status_code == 404


def test_change_requests_and_the_coding_agent(setup: Setup) -> None:
    conversation = setup.http.post("/api/conversations").json()["id"]
    setup.scripted.replies += [Call("request_app_change")]
    events = setup.chat(conversation, "Please add a dark mode")
    request = events[1][1]["change_request"]
    assert request["state"] == "pending"
    assert request["text"] == "Please add a dark mode"
    status = setup.http.get("/api/status").json()
    assert status["pending_change_requests"] == 1
    assert status["change_requests"] == [{"id": request["id"], "state": "pending"}]

    # A message typed for the coding agent directly goes the same way.
    direct = setup.http.post("/api/coding/requests", json={"kind": "reply", "text": "Yes, blue."})
    assert direct.status_code == 202
    assert (
        setup.http.post("/api/coding/requests", json={"kind": "bug", "text": "x"}).status_code
        == 400
    )
    hidden = setup.http.post("/api/coding/requests", json={"kind": "feature", "text": "a​b"})
    assert hidden.status_code == 403
    assert hidden.json()["error"]["code"] == "forbidden"

    coding = setup.http.get("/api/coding").json()
    assert [(r["kind"], r["state"], r["text"]) for r in coding["requests"]] == [
        ("feature", "pending", "Please add a dark mode"),
        ("reply", "pending", "Yes, blue."),
    ]
    assert coding["events"] == []

    # The user approves one in the wrapper app; the coding agent answers.
    setup.fake.decide_change_request(request["id"], approve=True)
    setup.fake.push_coding_event("status", "Edit: app.css", request["id"])
    setup.fake.push_coding_event("question", "<b>Which colour?</b>", request["id"])
    coding = setup.http.get("/api/coding", params={"after": "0", "wait": "0"}).json()
    assert [r["state"] for r in coding["requests"]] == ["approved", "pending"]
    assert [(e["kind"], e["text"]) for e in coding["events"]] == [
        ("status", "Edit: app.css"),
        ("question", "<b>Which colour?</b>"),
    ]
    assert coding["events"][0]["request_id"] == request["id"]
    assert coding["last_seq"] == 2
    assert setup.http.get("/api/coding", params={"after": "2"}).json()["events"] == []
    items = setup.http.get(f"/api/conversations/{conversation}").json()["items"]
    assert items[1]["change_request"]["state"] == "approved"
    # The status says what was decided, for the views that show a request.
    status = setup.http.get("/api/status").json()
    assert status["pending_change_requests"] == 1
    assert [r["state"] for r in status["change_requests"]] == ["approved", "pending"]
    assert status["change_requests"][0]["id"] == request["id"]
    assert setup.http.get("/api/coding", params={"after": "x"}).status_code == 400

    # The user may change the text in the window that asks for their approval (a gateway
    # that knows of it says so). What is shown from then on is what was sent.
    reply = coding["requests"][1]["id"]
    assert coding["requests"][1]["edited"] is False
    setup.fake.decide_change_request(reply, approve=True, text="Yes, a dark blue.")
    coding = setup.http.get("/api/coding").json()
    assert [(r["state"], r["text"], r["edited"]) for r in coding["requests"]] == [
        ("approved", "Please add a dark mode", False),
        ("approved", "Yes, a dark blue.", True),
    ]
    status = setup.http.get("/api/status").json()
    assert status["change_requests"] == [
        {"id": request["id"], "state": "approved"},
        {"id": reply, "state": "approved", "edited": True, "text": "Yes, a dark blue."},
    ]


def test_a_request_made_in_the_chat_shows_the_text_as_the_user_sent_it(setup: Setup) -> None:
    conversation = setup.http.post("/api/conversations").json()["id"]
    setup.scripted.route = {"about": "app"}
    events = setup.chat(conversation, "Please show the sender Kim Placeholder in bold")
    request = events[1][1]["change_request"]
    setup.fake.decide_change_request(request["id"], approve=True, text="Show senders in bold")
    # The notification comes without the text; the app asks for it.
    notification = {"id": request["id"], "state": "approved", "edited": True}
    setup.app._handle_event("change_request", datetime.now(UTC), notification)
    assert setup.app.chats.change_requests()[0]["text"] == "Show senders in bold"
    items = setup.http.get(f"/api/conversations/{conversation}").json()["items"]
    assert items[1]["change_request"] == {
        "id": request["id"],
        "kind": "feature",
        "state": "approved",
        "text": "Show senders in bold",
        "edited": True,
    }
    # One that is approved as it was says so.
    events = setup.chat(conversation, "And make the window wider")
    second = events[1][1]["change_request"]
    setup.fake.decide_change_request(second["id"], approve=True)
    items = setup.http.get(f"/api/conversations/{conversation}").json()["items"]
    assert items[-2]["change_request"]["text"] == "And make the window wider"
    assert items[-2]["change_request"]["edited"] is False


def test_what_was_arranged_for_later_is_listed_carried_out_and_can_be_cancelled(
    setup: Setup,
) -> None:
    assert setup.http.get("/api/arrangements").json() == {"arrangements": []}
    assert setup.app.carry_out_arrangements() == 0
    setup.deliver(sender=ALEX, subject="Reminder 77", date=NOW - timedelta(days=3))
    assert setup.app.sync.sync_all().errors == []

    # The user asks for two things to be done later.
    conversation = setup.http.post("/api/conversations").json()["id"]
    setup.scripted.replies += [
        Call("search_mail", {"query": "reminder"}),
        [
            Call("do_later", {"id": "m1", "when": "days_passed", "days": 1, "action": "flag"}),
            Call("do_later", {"id": "m1", "when": "days_passed", "days": 30, "action": "move",
                              "destination": "trash"}),
        ],
        "Both are arranged.",
    ]  # fmt: skip
    setup.chat(conversation, "Flag the reminder a day after it came, and bin it after a month.")
    listed = setup.http.get("/api/arrangements").json()["arrangements"]
    assert [(a["text"], a["origin"], a["paused"]) for a in listed] == [
        ("Flag 1 day after it arrived", "chat", False),
        ("Move to trash 30 days after it arrived", "chat", False),
    ]
    assert listed[0]["subject"] == "Reminder 77"
    assert listed[0]["message"]["subject"] == "Reminder 77"

    # One is cancelled; it cannot be cancelled twice.
    cancel = f"/api/arrangements/{listed[1]['id']}/cancel"
    assert setup.http.post(cancel, json={}).status_code == 200
    assert setup.http.post(cancel, json={}).status_code == 404
    assert setup.http.post("/api/arrangements/999/cancel", json={}).status_code == 404
    assert len(setup.http.get("/api/arrangements").json()["arrangements"]) == 1

    # The other is due: the message arrived three days ago. It is carried out when the mail
    # has been fetched, without a model.
    asked = len(setup.scripted.requests)
    assert setup.app.carry_out_arrangements() == 1
    assert len(setup.scripted.requests) == asked
    assert setup.http.get("/api/arrangements").json() == {"arrangements": []}
    (flagged,) = [
        m for m in setup.fake.folder("work", "INBOX").messages.values() if "\\Flagged" in m.flags
    ]
    assert b"Reminder 77" in flagged.raw


def test_what_the_policy_arranged_is_shown_as_paused_while_it_is_not_applied(
    setup: Setup,
) -> None:
    setup.http.put("/api/policy", json={"text": "Flag reminders a day after they arrive.\n"})
    setup.deliver(sender=ALEX, subject="Reminder 77", date=NOW - timedelta(days=3))
    assert setup.app.sync.sync_all().errors == []
    key = setup.app.store.search("reminder")[0].key
    setup.scripted.replies += [
        Call("do_later", {"id": "m1", "when": "days_passed", "days": 1, "action": "flag"}),
        "Arranged.",
    ]
    assert setup.app.agent.apply_policy(key) is True
    (listed,) = setup.http.get("/api/arrangements").json()["arrangements"]
    assert (listed["origin"], listed["paused"]) == ("policy", True)
    assert setup.app.carry_out_arrangements() == 0, "the policy is not applied automatically"

    setup.http.put("/api/settings", json={"apply_policy_automatically": True})
    (listed,) = setup.http.get("/api/arrangements").json()["arrangements"]
    assert listed["paused"] is False
    assert setup.app.carry_out_arrangements() == 1


def test_notifications_from_the_gateway(setup: Setup) -> None:
    when = datetime(2026, 11, 20, tzinfo=UTC)
    setup.app._handle_event(
        "deletion_rate", when, {"account": "work", "count": 23, "window_minutes": 60}
    )
    notices = setup.http.get("/api/status").json()["notices"]
    assert len(notices) == 1
    assert "23 messages were moved to the trash" in notices[0]["text"]


def test_the_assistant_can_be_stopped(setup: Setup) -> None:
    # Nothing is running: the request is accepted and has no effect on the next question.
    assert setup.http.post("/api/assistant/stop", json={}).status_code == 200
    assert not setup.app.agent.stopping
    conversation = setup.http.post("/api/conversations", json={}).json()["id"]
    setup.scripted.replies.append("Hello.")
    assert setup.chat(conversation, "Hi")[-2][1]["text"] == "Hello."

    # While it is answering, the request ends the answer.
    def stop_and_answer(request: Any) -> str:
        assert setup.http.post("/api/assistant/stop", json={}).status_code == 200
        return "This answer is not wanted any more."

    setup.scripted.replies.append(stop_and_answer)
    events = setup.chat(conversation, "Tell me everything")
    assert events[-2][1]["text"].startswith("Stopped, as you asked.")


def test_account_changes_reach_the_running_app(tmp_path: Path, fake: FakeGateway) -> None:
    """Adding or removing an account needs no restart: the gateway announces the change."""
    env = Setup(tmp_path, fake)
    env.deliver(sender=ALEX, subject="Invoice 1042", text="Please pay invoice 1042.\n")

    def wait_for(condition: Callable[[], bool], what: str) -> None:
        pause = threading.Event()
        for _ in range(100):
            if condition():
                return
            pause.wait(0.1)
        pytest.fail(what)

    def status_accounts() -> list[str]:
        return [a["id"] for a in env.http.get("/api/status").json()["accounts"]]

    env.app.start()
    try:
        wait_for(lambda: bool(env.app.store.search("invoice")), "the first sync did not happen")
        assert status_accounts() == ["work"]

        fake.add_account("home", "robin@home.example", "Robin Tester")
        fake.add_message(
            "home",
            "INBOX",
            make_message(sender=KIM, subject="Allotment rota", text="Your turn on Saturday.\n"),
            internal_date=NOW - timedelta(hours=2),
        )
        wait_for(
            lambda: bool(env.app.store.search("allotment")),
            "mail of the added account was not synced",
        )
        assert status_accounts() == ["work", "home"]

        fake.remove_account("work")
        wait_for(
            lambda: not env.app.store.search("invoice"),
            "mail of the removed account stayed in the cache",
        )
        assert status_accounts() == ["home"]
        assert env.app.store.search("allotment")
    finally:
        env.app.close()


def test_background_threads_sync_and_analyse(tmp_path: Path, fake: FakeGateway) -> None:
    env = Setup(tmp_path, fake)
    env.scripted.default = (
        '{"summary": "A message.", "category": "work", "needs_reply": true, '
        '"urgency": "normal", "deadline": null}'
    )
    env.deliver(sender=ALEX, subject="Question", text="Can you send the report?\n")
    env.app.start()
    try:
        deadline = threading.Event()
        for _ in range(100):
            found = env.app.store.search("report")
            if found and env.app.store.get_analysis(found[0].key):
                break
            deadline.wait(0.1)
        else:
            pytest.fail("the message was not synced and analysed in the background")
        analysis = env.app.store.get_analysis(found[0].key)
        assert analysis is not None
        assert analysis.result["needs_reply"] is True
    finally:
        env.app.close()


IDLE = {"done": 0, "total": 0, "waiting": None}
DESCRIBED = (
    '{"summary": "A message.", "category": "work", "needs_reply": false, '
    '"urgency": "normal", "deadline": null}'
)


def describes(request: Mapping[str, Any]) -> bool:
    """Whether a request to the model is the one that has it describe a message."""
    return "summary" in str(request.get("response_format"))


def progress(setup: Setup) -> tuple[dict[str, Any], dict[str, Any]]:
    """What the status says of the model's reading, and of the policy."""
    status = setup.http.get("/api/status").json()
    return status["reading"], status["policy"]


def test_the_status_says_how_far_the_model_has_got_with_new_mail(setup: Setup) -> None:
    setup.http.put("/api/policy", json={"text": "Move invoices to the archive."})
    setup.http.put("/api/settings", json={"apply_policy_automatically": True})
    seen: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def answer(request: dict[str, Any]) -> str:
        seen.append(progress(setup))
        return DESCRIBED if describes(request) else "Nothing is to be done to it."

    def rule(request: dict[str, Any]) -> dict[str, Any]:
        seen.append(progress(setup))
        return {"applies": True, "rule": "(a rule of the policy)"}

    setup.scripted.default = answer
    setup.scripted.rule = rule
    assert progress(setup) == (IDLE, IDLE)
    assert setup.app.work_on_new_mail() == 4
    # The policy is applied to the two messages that have arrived, each counted when it is
    # done with (asked whether a rule applies, then given the tools); then the model reads
    # them. The two are counted apart.
    unread = {"done": 0, "total": 2, "waiting": None}
    assert seen == [
        (unread, {"done": 0, "total": 2, "waiting": None}),
        (unread, {"done": 0, "total": 2, "waiting": None}),
        (unread, {"done": 1, "total": 2, "waiting": None}),
        (unread, {"done": 1, "total": 2, "waiting": None}),
        ({"done": 0, "total": 2, "waiting": None}, IDLE),
        ({"done": 1, "total": 2, "waiting": None}, IDLE),
    ]
    assert progress(setup) == (IDLE, IDLE)
    assert setup.app.work_on_new_mail() == 0
    assert progress(setup) == (IDLE, IDLE)

    # While the assistant is busy with something else, nothing is done, and the status says
    # that what has arrived meanwhile waits.
    setup.deliver(sender=ALEX, subject="Another", text="One more.\n")
    setup.deliver(sender=ALEX, subject="And another", text="And one more.\n")
    setup.app.sync.sync_all()
    asked = len(setup.scripted.requests)
    with setup.app._agent_lock:
        assert setup.app.work_on_new_mail() is None
        assert progress(setup)[1] == {"done": 0, "total": 2, "waiting": "assistant"}
        # Unless it is busy applying the policy, for the user: then the count is its own.
        setup.app.agent.policy_in_hand = True
        setup.app.agent.policy_progress.working()
        assert setup.app.work_on_new_mail() is None
        assert progress(setup)[1] == {"done": 0, "total": 2, "waiting": None}
        setup.app.agent.policy_in_hand = False
    assert len(setup.scripted.requests) == asked
    # And then it goes on.
    seen.clear()
    assert setup.app.work_on_new_mail() == 4
    assert [policy["done"] for _, policy in seen] == [0, 0, 1, 1, 0, 0]
    assert progress(setup) == (IDLE, IDLE)


def test_the_status_says_that_mail_waits_for_a_model_that_is_not_there(
    tmp_path: Path, fake: FakeGateway
) -> None:
    env = Setup(tmp_path, fake)
    env.scripted.loading = True
    env.http.put("/api/policy", json={"text": "Move invoices to the archive."})
    env.http.put("/api/settings", json={"apply_policy_automatically": True})
    env.deliver(sender=ALEX, subject="Question", text="Can you send the report?\n")
    env.deliver(sender=KIM, subject="Another question", text="And the slides?\n")
    env.app.start()
    try:
        waits = {"done": 0, "total": 2, "waiting": "model"}
        pause = threading.Event()
        for _ in range(100):
            found = progress(env)
            if found == (waits, waits):
                break
            pause.wait(0.1)
        else:
            pytest.fail(f"the status does not say that two messages wait for the model: {found}")
        # Nothing was done to them, so they are still to be dealt with.
        assert env.app.store.policy_notes() == []
        assert env.app.store.policy_pending_count() == 2
    finally:
        env.app.close()


def test_what_the_policy_is_still_to_be_applied_to_is_taken_up_after_a_restart(
    tmp_path: Path, fake: FakeGateway
) -> None:
    env = Setup(tmp_path, fake)
    env.http.put("/api/policy", json={"text": "Move invoices to the archive."})
    env.http.put("/api/settings", json={"apply_policy_automatically": True})
    env.deliver(sender=ALEX, subject="Invoice 1042", text="Please pay invoice 1042.\n")
    env.deliver(sender=KIM, subject="Invoice 1043", text="Please pay invoice 1043.\n")
    env.deliver(sender=KIM, subject="Read already", text="Seen elsewhere.\n", flags=["\\Seen"])
    assert env.app.sync.sync_all().errors == []
    # The model is not there, and then the app is shut down.
    env.scripted.loading = True
    with pytest.raises(LlmLoadingError):
        env.app.work_on_new_mail()
    states = {m.subject: env.app.store.policy_state(m.key) for m in env.app.store.search("")}
    assert states == {
        "Invoice 1042": "pending",
        "Invoice 1043": "pending",
        "Read already": "passed",
    }
    env.app.close()

    # The app as it is started again, on what the one before left: the two messages are
    # still to be dealt with, although they are not new to it any more.
    again = Setup(tmp_path, fake)
    try:

        def model(request: Mapping[str, Any]) -> Any:
            if describes(request):
                return DESCRIBED
            if request["messages"][-1]["role"] == "tool":
                return "Moved, as the rule about invoices says."
            handle = re.findall(r"\[(m\d+)\]", request["messages"][-1]["content"])[0]
            return Call("move_messages", {"ids": [handle], "destination": "archive"})

        again.scripted.default = model
        assert progress(again) == (IDLE, IDLE)
        assert again.app.work_on_new_mail() == 5
        assert len(fake.folder("work", "Archive").messages) == 2
        assert len(fake.folder("work", "INBOX").messages) == 1
        assert again.app.store.policy_pending_count() == 0
        # Once: nothing is asked about them again.
        asked = len(again.scripted.requests) + len(again.scripted.rule_requests)
        assert again.app.work_on_new_mail() == 0
        assert len(again.scripted.requests) + len(again.scripted.rule_requests) == asked
    finally:
        again.app.close()


def test_a_message_that_the_policy_fails_on_is_noted_in_the_activity_and_done_with(
    setup: Setup,
) -> None:
    setup.http.put("/api/policy", json={"text": "Move invoices to the archive."})
    setup.http.put("/api/settings", json={"apply_policy_automatically": True})
    invoice = setup.app.store.search("invoice")[0]

    def model(request: Mapping[str, Any]) -> Any:
        if describes(request):
            return DESCRIBED
        if "Invoice 1042" in str(request["messages"]):
            return Failure("the server could not read what the model wrote")
        return "Nothing is to be done to it."

    setup.scripted.default = model
    assert setup.app.work_on_new_mail() == 4
    assert setup.app.store.policy_state(invoice.key) == "failed"
    assert setup.app.store.policy_pending_count() == 0

    # The activity view has it, among what was done to the mailboxes: which message, and
    # what went wrong. It is the app's own note, so there is nothing to undo.
    entries = setup.http.get("/api/activity").json()["entries"]
    (note,) = [e for e in entries if e.get("note") is not None]
    assert note["seq"] is None
    assert note["op"] == "policy"
    assert note["summary"] == "Applying your policy to a message"
    assert note["about"] == {"from": "Alex Sample", "subject": "Invoice 1042"}
    assert note["key"] == encode_key(invoice.key)
    assert note["messages"] == 1
    assert note["undoable"] is False
    assert note["error"].startswith("The model failed on this message: ")
    assert "could not read what the model wrote" in note["error"]
    # The conversation for what the app does by itself says so too.
    listed = setup.http.get("/api/conversations").json()["conversations"]
    automatic = next(c for c in listed if c["title"] == "Automatic actions")
    items = setup.http.get(f"/api/conversations/{automatic['id']}").json()["items"]
    assert [(i["role"], i["tool"] and i["tool"]["ok"]) for i in items][-1] == ("tool", False)

    # It is not tried again by itself.
    asked = len(setup.scripted.requests) + len(setup.scripted.rule_requests)
    assert setup.app.work_on_new_mail() == 0
    assert len(setup.scripted.requests) + len(setup.scripted.rule_requests) == asked

    # The button asks for every message of the inbox once more, this one too; what was
    # noted stays in the list, like everything else that has happened.
    setup.scripted.default = lambda request: (
        "Applied."
        if "one at a time" not in request["messages"][0]["content"]
        else "Skipped"
        if request["messages"][-1]["role"] == "tool" or "Invoice" not in str(request["messages"])
        else Call(
            "move_messages",
            {
                "ids": re.findall(r"\[(m\d+)\]", request["messages"][1]["content"])[:1],
                "destination": "archive",
            },
        )
    )
    conversation = setup.http.post("/api/conversations").json()["id"]
    setup.chat(conversation, "Apply my policy to the messages in my inbox.", apply_policy=True)
    moved = setup.app.store.search("invoice")[0]
    assert moved.key.folder == "Archive"
    assert setup.app.store.policy_state(moved.key) == "done"
    entries = setup.http.get("/api/activity").json()["entries"]
    assert [e["op"] for e in entries] == ["policy", "move"]
    # The note leads to the message where it is now.
    assert entries[0]["key"] == encode_key(moved.key)

    # A note whose message the app no longer has is still shown, without a message to open.
    setup.app.store.add_policy_note("work", b"gone", None, "Something went wrong")
    entries = setup.http.get("/api/activity").json()["entries"]
    assert [e["op"] for e in entries] == ["policy", "move", "policy"]
    assert (entries[-1]["key"], entries[-1]["messages"]) == (None, 0)
    assert entries[-1]["error"] == "Something went wrong"


def test_a_link_to_a_message_still_works_after_the_message_was_moved(setup: Setup) -> None:
    setup.http.put("/api/policy", json={"text": "Move newsletters to the trash."})
    setup.http.put("/api/settings", json={"apply_policy_automatically": True})
    newsletter = setup.app.store.search("newsletter")[0]
    setup.scripted.replies += [
        Call("move_messages", {"ids": ["m1"], "destination": "trash"}),
        "Moved [m1] to the trash, as the rule about newsletters says.",
    ]
    assert setup.app.agent.apply_policy(newsletter.key) is True

    # Every line of the record is about the message at the place where it arrived.
    conversation = setup.http.get("/api/conversations").json()["conversations"][0]
    items = setup.http.get(f"/api/conversations/{conversation['id']}").json()["items"]
    assert [i["role"] for i in items] == ["notice", "tool", "assistant"]
    old = encode_key(newsletter.key)
    assert [[c["key"] for c in i["messages"]] for i in items[:2]] == [[old], [old]]

    # The local copy has followed the message, so it can be shown before the mail has been
    # fetched again, and afterwards.
    early = setup.http.get(f"/api/messages/{old}")
    assert early.status_code == 200, early.text
    assert early.json()["folder"] == "Trash"

    assert setup.app.sync.sync_all().errors == []
    shown = setup.http.get(f"/api/messages/{old}")
    assert shown.status_code == 200, shown.text
    body = shown.json()
    assert (body["subject"], body["folder"]) == ("Newsletter", "Trash")
    # The answer names the message where it is now, and both names lead to its HTML.
    assert body["key"] != old
    assert setup.http.get(f"/api/messages/{body['key']}").json()["folder"] == "Trash"
    for key in (old, body["key"]):
        assert "<b>Robin</b>" in setup.http.get(f"/api/messages/{key}/html").text

    # Moved back by an undo, it is followed there too, from either of its earlier places.
    assert setup.http.post("/api/activity/1/undo").status_code == 200
    assert setup.app.sync.sync_all().errors == []
    for key in (old, body["key"]):
        assert setup.http.get(f"/api/messages/{key}").json()["folder"] == "INBOX"

    # A message that was never there, or that went away outside the app, is simply not found.
    gone = encode_key(MessageKey("work", "INBOX", newsletter.key.uid_validity, 999))
    missing = setup.http.get(f"/api/messages/{gone}")
    assert missing.status_code == 404
    assert missing.json()["error"]["message"] == "The message is no longer in this folder."
    assert setup.http.get(f"/api/messages/{gone}/html").status_code == 404


def test_settings(setup: Setup) -> None:
    unset = {"apply_policy_automatically": False, "time_zone": ""}
    assert setup.http.get("/api/settings").json() == unset
    changed = setup.http.put("/api/settings", json={"apply_policy_automatically": True})
    assert changed.json() == {"apply_policy_automatically": True, "time_zone": ""}
    assert setup.http.get("/api/settings").json() == changed.json()
    for bad in [
        {"apply_policy_automatically": "yes"},
        {"unknown": True},
        {"time_zone": "Nowhere/Special"},
        {"time_zone": "../../etc/passwd"},
        {"time_zone": 3},
    ]:
        assert setup.http.put("/api/settings", json=bad).status_code == 400
    assert setup.http.get("/api/settings").json() == changed.json()
    zone = setup.http.put("/api/settings", json={"time_zone": "Europe/London"})
    assert zone.json() == {"apply_policy_automatically": True, "time_zone": "Europe/London"}


def test_the_policy_is_applied_to_the_inbox_when_the_button_asks_for_it(setup: Setup) -> None:
    # The request comes with apply_policy: nothing is asked of the step that sorts requests,
    # every message of the inbox is put before the model with the policy, and it does not
    # matter that the policy is not applied to new mail automatically.
    assert setup.app.settings.get().apply_policy_automatically is False
    setup.app.policy.save("Delete invoices.\n", author="user")
    conversation = setup.http.post("/api/conversations").json()["id"]
    inbox = len(setup.app.store.search("", folder="INBOX", limit=50))
    assert inbox >= 1

    def model(request: Mapping[str, Any]) -> Any:
        messages = request["messages"]
        system = messages[0]["content"]
        if "one at a time" not in system:
            return "The invoice is in the trash."
        assert "<policy>\nDelete invoices.\n</policy>" in system
        shown = messages[1]["content"]
        if messages[-1]["role"] == "tool" or "Invoice" not in shown:
            return "Skipped"
        handle = re.search(r"\[(m\d+)\]", shown).group(1)  # type: ignore[union-attr]
        return Call("move_messages", {"ids": [handle], "destination": "trash"})

    setup.scripted.default = model
    setup.scripted.route = {"about": "app"}
    request = "Apply my policy to the messages in my inbox."
    events = setup.chat(conversation, request, apply_policy=True)
    assert setup.scripted.route_requests == []
    tools = [data["tool"]["summary"] for kind, data in events if kind == "item" and data["tool"]]
    assert tools[-1].startswith(f"Applied the policy: went through {inbox} message")
    assert len(setup.fake.folder("work", "Trash").messages) == 1
    assert len(setup.fake.folder("work", "INBOX").messages) == inbox - 1
    assert events[-1][0] == "done"
    # Only the value true asks for it.
    setup.scripted.route = {"each": False}
    setup.chat(conversation, request, apply_policy="yes")
    assert len(setup.scripted.route_requests) == 1


def test_policy_is_applied_automatically_only_when_switched_on(setup: Setup) -> None:
    setup.http.put("/api/policy", json={"text": "Move invoices to the archive."})
    invoice = setup.app.store.search("invoice")[0]
    setup.scripted.default = "No rule applies."
    store = setup.app.store

    # Off by default: the model is not asked. The mail that is there is passed over, and
    # stays so when the box is ticked.
    assert setup.app.apply_pending_policy() == 0
    assert setup.scripted.requests == setup.scripted.rule_requests == []
    assert store.policy_state(invoice.key) == "passed"
    setup.http.put("/api/settings", json={"apply_policy_automatically": True})
    assert setup.app.apply_pending_policy() == 0
    assert setup.scripted.requests == setup.scripted.rule_requests == []

    # A message that arrives now is dealt with.
    setup.deliver(sender=ALEX, subject="Invoice 1043", text="Please pay invoice 1043.\n")
    setup.app.sync.sync_all()
    setup.scripted.replies += [
        Call("move_messages", {"ids": ["m1"], "destination": "archive"}),
        "Moved, as the rule about invoices says.",
    ]
    assert setup.app.apply_pending_policy() == 1
    assert len(setup.fake.accounts["work"].folders["Archive"].messages) == 1
    assert store.policy_state(store.search("invoice 1043")[0].key) == "done"
    listed = setup.http.get("/api/conversations").json()["conversations"]
    assert [c["title"] for c in listed] == ["Automatic actions"]
    activity_entries = setup.http.get("/api/activity").json()["entries"]
    assert activity_entries[0]["summary"] == "Moved 1 message from INBOX to Archive"

    # Mail that is old or already read when it comes is left alone, and so is mail that
    # has been dealt with once, wherever it is.
    asked = len(setup.scripted.requests) + len(setup.scripted.rule_requests)
    setup.deliver(sender=ALEX, subject="Old invoice", text="x", date=NOW - timedelta(days=9))
    setup.deliver(sender=ALEX, subject="Read invoice", text="y", flags=["\\Seen"])
    setup.app.sync.sync_all()
    assert setup.app.apply_pending_policy() == 0
    assert store.policy_state(store.search("old invoice")[0].key) == "passed"
    assert store.policy_state(store.search("read invoice")[0].key) == "passed"
    assert len(setup.scripted.requests) + len(setup.scripted.rule_requests) == asked

    # A message that arrived while the box was ticked, and whose turn comes after it has
    # been unticked, or after the user has moved it out of the inbox, is passed over.
    setup.deliver(sender=ALEX, subject="Invoice 1044", text="Please pay invoice 1044.\n")
    setup.deliver(sender=ALEX, subject="Invoice 1045", text="Please pay invoice 1045.\n")
    setup.app.sync.sync_all()
    assert store.policy_note_arrivals(apply=True, since=NOW - timedelta(days=2)) == 2
    filed = store.search("invoice 1045")[0]
    setup.app.gateway.move_messages(
        "work", "INBOX", filed.key.uid_validity, [filed.key.uid], "Archive"
    )
    setup.app.sync.sync_all()
    assert setup.app.apply_pending_policy(limit=1) == 0
    assert store.policy_state(store.search("invoice 1045")[0].key) == "passed"
    setup.http.put("/api/settings", json={"apply_policy_automatically": False})
    assert setup.app.apply_pending_policy() == 0
    assert store.policy_state(store.search("invoice 1044")[0].key) == "passed"
    assert len(setup.scripted.requests) + len(setup.scripted.rule_requests) == asked


def test_the_text_of_an_attachment_is_served_and_never_the_file(setup: Setup) -> None:
    setup.deliver(
        sender=KIM,
        subject="Three files",
        text="Attached.\n",
        html='<p>Attached. <img src="cid:logo"></p>',
        attachments=[
            ("invoice.pdf", "application/pdf", make_pdf(["Total due: 1,240 EUR"])),
            ("photo.png", "image/png", b"\x89PNG not really"),
            ("page.html", "text/html", b"<p>Offer</p><script>steal()</script>"),
        ],
    )
    assert setup.app.sync.sync_all().errors == []
    key = setup.http.get("/api/search", params={"q": "Three files"}).json()["messages"][0]["key"]
    listed = setup.http.get(f"/api/messages/{key}").json()["attachments"]
    assert [(a["number"], a["filename"], a["readable"]) for a in listed] == [
        (1, "invoice.pdf", True),
        (2, "photo.png", False),
        (3, "page.html", True),
    ]
    response = setup.http.get(f"/api/messages/{key}/attachments/1/text")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"ok": True, "text": "[page 1]\nTotal due: 1,240 EUR", "note": ""}
    # A picture is not read, and an HTML file comes as its text, without its scripts.
    assert setup.http.get(f"/api/messages/{key}/attachments/2/text").json() == {
        "ok": False,
        "text": "",
        "note": "files of this kind cannot be read",
    }
    page = setup.http.get(f"/api/messages/{key}/attachments/3/text").json()
    assert page["text"] == "Offer"
    # What is not there.
    for number in ("0", "4", "999999999999"):
        response = setup.http.get(f"/api/messages/{key}/attachments/{number}/text")
        assert response.status_code == 404, number
    assert setup.http.get(f"/api/messages/{key}/attachments/x/text").status_code == 404
    # There is no address under which the file itself can be had.
    for path in ("", "/raw", "/download", "/content"):
        response = setup.http.get(f"/api/messages/{key}/attachments/1{path}")
        assert response.status_code in (404, 405), path
