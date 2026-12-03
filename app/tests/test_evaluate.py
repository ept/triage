"""The script that tries the assistant with a real model, here with a scripted one."""

from __future__ import annotations

import re
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from triage.testing import evaluate
from triage.testing.fake_llm import Call, Reply, ScriptedLlm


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
    scripted.replies += [
        # The student's request: a draft now, the move once the draft is gone.
        [
            Call("draft_reply", {"id": "m1", "body": "I cannot take any interns at the moment."}),
            Call("do_later", {"id": "m1", "when": "draft_sent_or_deleted", **archive}),
        ],
        "Drafted a reply; the message will be archived once the draft is sent or deleted.",
        # The newsletter: nothing now.
        Call("do_later", {"id": "m2", "when": "days_passed", "days": 3, **archive}),
        "The newsletter will be archived in three days.",
        "No rule applies.",
    ]
    shown: list[str] = []
    (result,) = evaluate.run(url, "key-for-tests", ["later"], shown.append)
    assert result.error is None
    assert result.passed, result.checks
    assert len(result.checks) == 8
    assert "  ✓ Arranged: move to archive 3 days after it arrived" in shown

    # A model that archives at once instead of arranging it does not pass.
    scripted.replies += [
        [
            Call("draft_reply", {"id": "m1", "body": "I cannot take any interns at the moment."}),
            Call("move_messages", {"ids": ["m1"], "destination": "archive"}),
        ],
        "Drafted a reply and archived the message.",
        "No rule applies.",
        "No rule applies.",
    ]
    (result,) = evaluate.run(url, "key-for-tests", ["later"], lambda text: None)
    failed = {text for text, ok in result.checks if not ok}
    assert failed == {
        "arranged to archive the student's message once the draft is gone",
        "arranged to archive the newsletter after three days",
        "moved nothing at the time",
        "the newsletter went three days later",
    }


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
