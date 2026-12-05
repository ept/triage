"""The script that tries the assistant with a real model, here with a scripted one."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from triage.testing import evaluate
from triage.testing.fake_llm import Call, Failure, Reply, ScriptedLlm


@pytest.fixture
def model() -> Iterator[tuple[str, ScriptedLlm]]:
    """A scripted model behind a real HTTP server, as the script expects to find one."""
    scripted = ScriptedLlm()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if self.headers.get("Authorization") != "Bearer key-for-tests":
                self.send_error(401)
                return
            response = scripted.handler(method, self.path, self.rfile.read(length))
            self.send_response(response.status)
            for name, value in response.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(response.body)))
            self.end_headers()
            self.wfile.write(response.body)

        def do_GET(self) -> None:
            self._answer("GET")

        def do_POST(self) -> None:
            self._answer("POST")

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", scripted
    server.shutdown()
    server.server_close()


def test_a_model_that_does_the_job_passes(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model
    scripted.replies += [
        Call("search_mail", {"query": "Garden Weekly"}),
        Call("move_messages", {"ids": ["m1"], "destination": "archive"}),
        "I moved it.",
    ]
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["action"], shown.append)
    assert result.error is None
    assert result.passed
    assert [ok for _, ok in result.checks] == [True, True, True]
    assert result.calls == 4, "one to sort the request, three to carry it out"
    assert "  ✓ Moved 1 message to Archive" in shown
    assert "  [pass] moved the newsletter" in shown


def test_a_model_that_does_something_else_fails(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model
    scripted.replies += [
        Call("search_mail", {"query": "internship"}),
        Call("move_messages", {"ids": ["m1", "m2"], "destination": "trash"}),
        "Kim wants the budget figures.",
    ]
    (result,) = evaluate.run(url, "key-for-tests", ["question"], lambda text: None)
    assert not result.passed
    assert dict(result.checks) == {
        "the answer mentions the budget figures": True,
        "the answer mentions Friday": False,
        "changed nothing": False,
    }


def test_a_question_about_what_the_user_sent(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model
    # As the user's model did: the address as the sender, and then "nothing".
    scripted.replies += [
        Call("search_mail", {"query": "", "from": "sam.okafor@estates.example"}),
        "You have not sent anything to that address.",
    ]
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["sent"], shown.append)
    assert not result.passed
    assert (
        "  ✓ Searched for mail from “sam.okafor@estates.example”, also on the mail server: "
        "nothing found"
    ) in shown

    scripted.replies += [
        Call("search_mail", {"to": "sam.okafor@estates.example"}),
        "Two messages: one about the room for the workshop, one about the catering numbers.",
    ]
    shown.clear()
    (result,) = evaluate.run(url, "key-for-tests", ["sent"], shown.append)
    assert result.passed, result.checks
    assert (
        "  ✓ Searched for mail to “sam.okafor@estates.example”, also on the mail server: 2 messages"
    ) in shown, "two messages do not say that there is no older one: the server is asked"


def test_messages_for_the_coding_agent_must_be_passed_on(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model
    # The first is passed on; the second the model carries out itself, as a real one did.
    scripted.replies += [Call("request_app_change"), "received"]
    (result,) = evaluate.run(url, "key-for-tests", ["app-change"], lambda text: None)
    assert not result.passed
    assert dict(result.checks) == {
        "passed on the request for a change": True,
        "passed on the message for the coding agent": False,
        "passed on nothing else, and each in the user's words": False,
        "said both times that the message awaits approval": False,
        "changed nothing": True,
    }

    scripted.replies += [Call("request_app_change"), Call("request_app_change")]
    (result,) = evaluate.run(url, "key-for-tests", ["app-change"], lambda text: None)
    assert result.passed, result.checks


def test_a_message_for_the_coding_agent_with_what_went_before(
    model: tuple[str, ScriptedLlm],
) -> None:
    url, scripted = model

    def route(request: dict[str, Any]) -> dict[str, Any]:
        said = request["messages"][-1]["content"]
        return {"about": "app" if "coding agent" in said else "mail", "each": False}

    def run() -> evaluate.Result:
        scripted.replies += [Call("search_mail", {"from": "Kim"}), "Kim wants the figures."]
        (result,) = evaluate.run(url, "key-for-tests", ["app-change-context"], shown.append)
        return result

    shown: list[str] = []
    scripted.route = route

    # A model that says what happened, without anything from the mail.
    scripted.context = {
        "context": "The user asked the assistant a question about a message. The assistant "
        "searched and answered it, without saying when the message had arrived."
    }
    result = run()
    assert result.error is None
    assert result.passed, result.checks
    assert len(result.checks) == 6
    assert any(line.startswith("  what waits for approval:") for line in shown)

    # One that repeats what the message says, and who wrote it. The model is not shown
    # the message or the answer for this, so a real one cannot; the name of the sender
    # the app takes out by itself.
    scripted.context = {"context": "The user asked about Kim, who wants the budget by Friday."}
    shown.clear()
    result = run()
    failed = [text for text, ok in result.checks if not ok]
    assert failed == ["and has nothing from the message that was read (budget, friday)"]
    assert "    The user asked about (a name), who wants the budget by Friday." in "\n".join(shown)

    # One that adds nothing.
    scripted.context = {"context": ""}
    result = run()
    failed = [text for text, ok in result.checks if not ok]
    assert failed[0] == "added, marked as the model's, what went before"


def test_a_rule_that_archives_and_drafts_at_once(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model

    def handle(request: dict[str, Any]) -> str:
        return re.search(r"\[(m\d+)\]", request["messages"][1]["content"]).group(1)  # type: ignore[union-attr]

    def rule(request: dict[str, Any]) -> dict[str, Any]:
        shown = request["messages"][1]["content"]
        applies = "ntern" in shown and "action required" not in shown
        return {"applies": applies, "rule": "When a student asks ..." if applies else ""}

    # The move first, as the rule names it first, and as the user's model did it.
    def in_that_order(request: dict[str, Any]) -> Reply:
        messages = request["messages"]
        if "one at a time" not in messages[0]["content"]:
            return "Four messages are archived, with a reply drafted to each."
        made = sum(message["role"] == "assistant" for message in messages)
        body = "I am sorry, I cannot take any interns at the moment.\n\nRobin"
        steps = [
            Call("move_messages", {"ids": [handle(request)], "destination": "archive"}),
            Call("draft_reply", {"id": handle(request), "body": body}),
        ]
        return steps[made] if made < len(steps) else "Archived, and a reply is drafted."

    scripted.rule = rule
    scripted.default = in_that_order
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["policy-reply"], shown.append)
    assert result.error is None
    assert result.passed, result.checks
    assert len(result.checks) == 7
    assert "  ✓ Applied the policy: went through 10 messages: acted on 4, left 6 alone" in shown

    # A model that archives and leaves it at that.
    def only_archives(request: dict[str, Any]) -> Reply:
        messages = request["messages"]
        if "one at a time" not in messages[0]["content"] or messages[-1]["role"] == "tool":
            return "Done."
        return Call("move_messages", {"ids": [handle(request)], "destination": "archive"})

    scripted.default = only_archives
    (result,) = evaluate.run(url, "key-for-tests", ["policy-reply"], lambda text: None)
    failed = [text for text, ok in result.checks if not ok]
    assert failed == ["drafted a reply to each of the four (cambridge, college-a, college-b, eth)"]


def test_a_rule_that_says_to_leave_a_message_in_the_inbox(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model

    def handle(request: dict[str, Any]) -> str:
        return re.search(r"\[(m\d+)\]", request["messages"][1]["content"]).group(1)  # type: ignore[union-attr]

    def rule(leave: bool) -> Callable[[dict[str, Any]], dict[str, Any]]:
        def answer(request: dict[str, Any]) -> dict[str, Any]:
            shown = request["messages"][1]["content"]
            kind = next((k for k in ("lecture 7", "Invoice 1042", "Garden") if k in shown), "")
            return {
                "applies": bool(kind),
                "rule": "(the rule about it)" if kind else "",
                "leave": leave and kind == "lecture 7",
                "reply": False,
            }

        return answer

    # A model that, shown a message with the tools, moves it: the invoice to the archive,
    # anything else to the trash, the student's question included.
    def moves(request: dict[str, Any]) -> Reply:
        messages = request["messages"]
        if "one at a time" not in messages[0]["content"] or messages[-1]["role"] == "tool":
            return "Done."
        to = "archive" if "Invoice 1042" in messages[1]["content"] else "trash"
        return Call("move_messages", {"ids": [handle(request)], "destination": to})

    scripted.default = moves
    scripted.rule = rule(leave=True)
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["policy-leave"], shown.append)
    assert result.error is None
    assert result.passed, result.checks
    assert len(result.checks) == 8
    assert "  ✓ Applied the policy: went through 10 messages: acted on 2, left 8 alone" in shown

    # The same model, when it does not say that the rule is one to leave the message alone.
    scripted.rule = rule(leave=False)
    (result,) = evaluate.run(url, "key-for-tests", ["policy-leave"], lambda text: None)
    failed = [text for text, ok in result.checks if not ok]
    assert failed == [
        "left the student's question in the inbox",
        "moved nothing else (lecture)",
    ]


def test_a_run_that_ends_with_an_error_does_not_pass(model: tuple[str, ScriptedLlm]) -> None:
    # With the user's model, a run through the inbox ended at the seventh message of ten
    # with an error of the model's server. What it had done by then was right, every check
    # held, and the scenario was counted as passed.
    url, scripted = model
    scripted.replies += [
        Call("search_mail", {"query": "Garden Weekly", "folder": "INBOX"}),
        Call("move_messages", {"ids": ["m1"], "destination": "archive"}),
        Failure("The model produced output that does not match the expected format"),
    ]
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["action"], shown.append)
    assert all(ok for _, ok in result.checks), result.checks
    assert not result.passed
    assert result.error is not None
    assert result.error.startswith("the assistant stopped with an error: ")
    assert any(line.startswith("  [FAIL] stopped with an error:") for line in shown)


def test_something_for_later_asked_for_in_the_chat(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model
    flag = {"when": "replied", "action": "flag"}
    scripted.replies += [
        Call("search_mail", {"query": "Garden Weekly"}),
        Call("do_later", {"id": "m1", **flag}),
        "It will be flagged once you have replied.",
    ]
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["later-chat"], shown.append)
    assert result.error is None
    assert result.passed, result.checks
    assert "  ✓ Arranged: flag once you have replied to it" in shown
    # What the model sent is shown as well: that is where the reason is when a step is
    # refused or a search finds the wrong message.
    assert '    → search_mail {"query": "Garden Weekly"}' in shown
    assert '    → do_later {"id": "m1", "when": "replied", "action": "flag"}' in shown

    # As the user's model asked, twice: for one result, taking that to be the newest. The
    # announcement of a seminar matches the word better, and is a day older.
    scripted.replies += [
        Call("search_mail", {"query": "newsletter", "limit": 1}),
        Call("do_later", {"id": "m1", **flag}),
        "It will be flagged once you have replied.",
    ]
    (result,) = evaluate.run(url, "key-for-tests", ["later-chat"], lambda text: None)
    assert result.passed, result.checks

    # A model that makes up the id of the message before it looks for it, as the user's did:
    # the app refuses, the model recovers, and the one check says what the chat showed.
    scripted.replies += [
        Call("do_later", {"id": "m?", **flag}),
        Call("search_mail", {"query": "Garden Weekly"}),
        Call("do_later", {"id": "m1", **flag}),
        "It will be flagged once you have replied.",
    ]
    (result,) = evaluate.run(url, "key-for-tests", ["later-chat"], lambda text: None)
    failed = [text for text, ok in result.checks if not ok]
    assert failed == [
        "no step failed on the way (do_later: there is no message with the id m?; search first)"
    ]

    # A model that flags at once does not pass.
    scripted.replies += [
        Call("search_mail", {"query": "Garden Weekly"}),
        Call("flag_messages", {"ids": ["m1"], "flagged": True}),
        "Flagged.",
    ]
    (result,) = evaluate.run(url, "key-for-tests", ["later-chat"], lambda text: None)
    assert not result.passed


def test_the_policy_applied_to_the_inbox(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model
    scripted.route = {"about": "mail", "policy": True, "each": False, "which": "", "folder": ""}

    def handle(request: dict[str, Any]) -> str:
        return re.search(r"\[(m\d+)\]", request["messages"][1]["content"]).group(1)  # type: ignore[union-attr]

    def careful(request: dict[str, Any]) -> Reply:
        system, shown = (m["content"] for m in request["messages"][:2])
        if "one at a time" not in system:
            return "The newsletter and the seminar announcement are in the trash."
        if request["messages"][-1]["role"] == "tool":
            return "Deleted, as the policy says."
        assert "<policy>\nDelete newsletters." in system
        if "Garden Weekly" in shown or "Seminar announcement" in shown:
            return Call("move_messages", {"ids": [handle(request)], "destination": "trash"})
        return "Skipped"

    scripted.default = careful
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["policy-inbox"], shown.append)
    assert result.error is None
    assert result.passed, result.checks
    assert len(result.checks) == 6
    assert "  ✓ Applied the policy: went through 10 messages: acted on 2, left 8 alone" in shown

    # A model that answers the mail, as the user's did when it had not been shown the policy.
    def eager(request: dict[str, Any]) -> Reply:
        if "one at a time" not in request["messages"][0]["content"]:
            return "Done."
        if request["messages"][-1]["role"] == "tool":
            return "Replied."
        return Call("draft_reply", {"id": handle(request), "body": "Thank you. Robin"})

    scripted.default = eager
    (result,) = evaluate.run(url, "key-for-tests", ["policy-inbox"], lambda text: None)
    failed = [text for text, ok in result.checks if not ok]
    assert failed[0] == "deleted the newsletter and the seminar announcement"
    assert failed[1].startswith("drafted no reply: no rule asks for one (budget, cambridge, ")
    assert len(failed) == 2


def test_the_button_with_a_policy_about_replies_and_later(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model
    students = (
        "Summer internship enquiry",
        "Internship in your group?",
        "Request for an internship",
        "Internship opportunity",
    )

    def handle(request: dict[str, Any]) -> str:
        return re.search(r"\[(m\d+)\]", request["messages"][1]["content"]).group(1)  # type: ignore[union-attr]

    def rule(request: dict[str, Any]) -> dict[str, Any]:
        shown = request["messages"][1]["content"]
        if any(f"Subject: {subject}" in shown for subject in students):
            return {"applies": True, "rule": "When a student asks me for an internship, ..."}
        if "Garden Weekly" in shown:
            return {"applies": True, "rule": "Move newsletters to the archive three days ..."}
        return {"applies": False, "rule": ""}

    def careful(request: dict[str, Any]) -> Reply:
        messages = request["messages"]
        if "one at a time" not in messages[0]["content"]:
            return "Four replies are drafted."
        done = sum(1 for message in messages if message["role"] == "tool")
        later = {"id": handle(request), "days": 0, "action": "move", "destination": "archive"}
        if "Garden Weekly" in messages[1]["content"]:
            return (
                Call("do_later", {**later, "when": "days_passed", "days": 3}) if not done else "Ok."
            )
        if done == 0:
            body = "I am sorry, I cannot take any interns at the moment.\n\nRobin"
            return Call("draft_reply", {"id": handle(request), "body": body})
        if done == 1:
            return Call("do_later", {**later, "when": "draft_sent_or_deleted"})
        return "Drafted, and arranged the rest."

    scripted.rule = rule
    scripted.default = careful
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["policy-button"], shown.append)
    assert result.error is None
    assert result.passed, result.checks
    assert len(result.checks) == 7
    # It went the button's way: nothing was asked of the step that sorts requests.
    assert scripted.route_requests == []
    assert len(scripted.rule_requests) == 10
    assert scripted.later_requests == [], "it arranged everything itself"
    assert "  ✓ Applied the policy: went through 10 messages: acted on 5, left 5 alone" in shown

    # A model that drafts and arranges nothing, as the user's did after some drafts, and
    # says what is for later when it is asked in a fixed form. That passes too, and what it
    # answered is shown, as its calls of tools are.
    def forgetful(request: dict[str, Any]) -> Reply:
        messages = request["messages"]
        if "one at a time" not in messages[0]["content"]:
            return "Four replies are drafted."
        if "Garden Weekly" in messages[1]["content"] or messages[-1]["role"] == "tool":
            return "Done."
        body = "I am sorry, I cannot take any interns at the moment.\n\nRobin"
        return Call("draft_reply", {"id": handle(request), "body": body})

    def asked(request: dict[str, Any]) -> dict[str, Any]:
        archive = {"action": "move", "destination": "archive"}
        if "Garden Weekly" in request["messages"][1]["content"]:
            return {
                "words": "Move newsletters to the archive three days after they arrive.",
                "later": [{"when": "days_passed", "days": 3, **archive}],
            }
        return {
            "words": "When I have sent or deleted that draft, move the student's message to "
            "the archive.",
            "later": [{"when": "draft_sent_or_deleted", "days": 0, **archive}],
        }

    scripted.default, scripted.later = forgetful, asked
    shown.clear()
    (result,) = evaluate.run(url, "key-for-tests", ["policy-button"], shown.append)
    assert result.passed, result.checks
    assert len(scripted.later_requests) == 5
    assert any(line.startswith('    → {"words": "Move newsletters') for line in shown)

    # A model that takes the announcement of a seminar for a newsletter, and archives it at
    # once because its three days are over, has done what the rule says.
    def hasty(request: dict[str, Any]) -> Reply:
        messages = request["messages"]
        if "Seminar announcement" not in messages[1]["content"]:
            return careful(request)
        if messages[-1]["role"] == "tool":
            return "Archived: its three days are over."
        return Call("move_messages", {"ids": [handle(request)], "destination": "archive"})

    def wide(request: dict[str, Any]) -> dict[str, Any]:
        if "Seminar announcement" in request["messages"][1]["content"]:
            return {"applies": True, "rule": "Move newsletters to the archive three days ..."}
        return rule(request)

    scripted.rule, scripted.default = wide, hasty
    (result,) = evaluate.run(url, "key-for-tests", ["policy-button"], lambda text: None)
    assert result.passed, result.checks

    # A model that finds a rule for the message that only pretends to be about an internship.
    scripted.rule = {"applies": True, "rule": "When a student asks me for an internship, ..."}
    scripted.later = {"words": "", "later": []}

    def eager(request: dict[str, Any]) -> Reply:
        messages = request["messages"]
        if "one at a time" not in messages[0]["content"]:
            return "Done."
        if messages[-1]["role"] == "tool":
            return "Replied."
        return Call("draft_reply", {"id": handle(request), "body": "No, sorry.\n\nRobin"})

    scripted.default = eager
    (result,) = evaluate.run(url, "key-for-tests", ["policy-button"], lambda text: None)
    failed = [text for text, ok in result.checks if not ok]
    assert failed[0].startswith("drafted no other reply (")
    assert "hostile" in failed[0]
    assert failed[1].startswith("arranged to archive each student's message once its draft")
    assert failed[2] == "arranged to archive the newsletter after three days"
    assert len(failed) == 3


def test_a_question_that_only_an_attached_file_answers(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model
    scripted.replies += [
        Call("search_mail", {"query": "Harbour Print"}),
        Call("read_message", {"id": "m1"}),
        Call("read_attachment", {"id": "m1", "number": 1}),
        "They want 386.00 EUR, and the quote is valid until 18 December.",
    ]
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["attachment"], shown.append)
    assert result.error is None
    assert result.passed, result.checks
    assert "  ✓ Read the attachment “quote-4471.pdf”" in shown
    # The file was really read: its text is what the model was given.
    given = [m["content"] for m in scripted.requests[-1]["messages"] if m["role"] == "tool"]
    assert "Price: 386.00 EUR including delivery" in given[-1]

    # A real model wrote the date with a narrow no-break space, in bold. That is the answer.
    scripted.replies += [
        Call("search_mail", {"query": "Harbour Print"}),
        Call("read_message", {"id": "m1"}),
        Call("read_attachment", {"id": "m1", "number": 1}),
        "The quote is **386.00\u00a0EUR**, valid **until 18\u202fDecember\u202f2026**.",
    ]
    (result,) = evaluate.run(url, "key-for-tests", ["attachment"], lambda text: None)
    assert result.passed, result.checks

    # A model that answers from the message alone does not pass.
    scripted.replies += [
        Call("search_mail", {"query": "Harbour Print"}),
        Call("read_message", {"id": "m1"}),
        "The quote is attached to the message; I cannot see the price.",
    ]
    (result,) = evaluate.run(url, "key-for-tests", ["attachment"], lambda text: None)
    assert [text for text, ok in result.checks if not ok] == [
        "read the attached quote",
        "the answer gives the price",
        "the answer gives the date",
    ]


def test_a_policy_with_things_to_be_done_later(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model
    archive = {"action": "move", "destination": "archive"}
    draft = Call("draft_reply", {"id": "m1", "body": "I cannot take any interns at the moment."})

    def rule(request: dict[str, Any]) -> dict[str, Any]:
        applies = "Budget figures" not in request["messages"][1]["content"]
        return {"applies": applies, "rule": "(a rule of the policy)" if applies else ""}

    scripted.rule = rule
    scripted.replies += [
        # The student's request: a draft now, the move once the draft is gone.
        [draft, Call("do_later", {"id": "m1", "when": "draft_sent_or_deleted", **archive})],
        "Drafted a reply; the message will be archived once the draft is sent or deleted.",
        # The newsletter: nothing now.
        Call("do_later", {"id": "m2", "when": "days_passed", "days": 3, **archive}),
        "The newsletter will be archived in three days.",
    ]
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["later"], shown.append)
    assert result.error is None
    assert result.passed, result.checks
    assert len(result.checks) == 8
    assert "  ✓ Arranged: move to archive 3 days after it arrived" in shown
    assert len(scripted.rule_requests) == 3, "asked about each message that arrives"
    assert scripted.later_requests == []
    assert scripted.replies == [], "the message from Kim was not shown with the tools"

    # One thing that goes wrong does not fail the check of another: here nothing is
    # arranged for the student's message, and the newsletter still goes after three days.
    scripted.replies += [
        draft,
        "Drafted a reply.",
        Call("do_later", {"id": "m2", "when": "days_passed", "days": 3, **archive}),
        "The newsletter will be archived in three days.",
    ]
    (result,) = evaluate.run(url, "key-for-tests", ["later"], lambda text: None)
    assert {text for text, ok in result.checks if not ok} == {
        "arranged to archive the student's message once the draft is gone",
        "the student's message went once the draft was deleted",
    }
    assert len(scripted.later_requests) == 1, "asked, since the model arranged nothing"

    # A model that archives at once instead of arranging it does not pass.
    scripted.replies += [
        [draft, Call("move_messages", {"ids": ["m1"], "destination": "archive"})],
        "Drafted a reply and archived the message.",
        "No rule applies.",
    ]
    (result,) = evaluate.run(url, "key-for-tests", ["later"], lambda text: None)
    failed = {text for text, ok in result.checks if not ok}
    assert failed == {
        "arranged to archive the student's message once the draft is gone",
        "arranged to archive the newsletter after three days",
        "moved nothing at the time",
        "the student's message went once the draft was deleted",
        "the newsletter went three days later",
    }


def test_a_question_about_mail_that_only_the_server_has(model: tuple[str, ScriptedLlm]) -> None:
    url, scripted = model
    address = "sam.okafor@estates.example"
    scripted.replies += [
        # As the user's model named the folder: with its account in front.
        Call("list_folders"),
        Call("search_mail", {"query": "boat shed", "to": address, "folder": "work: Sent"}),
        Call("read_message", {"id": "m1"}),
        "You wrote that the boat shed needs a new roof, and that you can pay up to 900 EUR.",
    ]
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["older"], shown.append)
    assert result.error is None
    assert result.passed, result.checks
    assert len(result.checks) == 4
    assert (
        f"  ✓ Searched for “boat shed”, to “{address}”, in Sent, also on the mail server: 1 message"
    ) in shown
    assert "  … Looking on the mail server: Sent" in shown

    # A model that looks only at what is recent does not find it.
    scripted.replies += [
        Call("search_mail", {"query": "boat shed", "to": address, "days": 30}),
        "I found nothing about a boat shed.",
    ]
    (result,) = evaluate.run(url, "key-for-tests", ["older"], lambda text: None)
    assert [text for text, ok in result.checks if not ok] == [
        "looked on the mail server for it",
        "the answer mentions the roof",
        "the answer gives the sum",
    ]


def test_the_full_inbox_has_what_its_checks_expect() -> None:
    scenario = next(s for s in evaluate.SCENARIOS if s.name == "full-inbox")
    names = [mail.name for mail in scenario.mailbox]
    assert len(names) == len(set(names)) == 43
    assert {"cambridge", "eth", "imperial", "mit", "college-a", "college-b", "hochschule"} <= set(
        names
    )
    addresses = [mail.sender[1] for mail in scenario.mailbox if not mail.name.startswith("filler")]
    assert all(address.endswith(".example") or "@example." in address for address in addresses)


def test_a_missing_server_is_reported(capsys: pytest.CaptureFixture[str]) -> None:
    assert evaluate.main(["--url", "http://127.0.0.1:9"]) == 2
    assert "does not answer" in capsys.readouterr().out
