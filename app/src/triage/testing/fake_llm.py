"""A scripted stand-in for the local LLM server, for tests and for trying out the interface.

It plugs into the fake gateway (``fake.llm_handler = scripted.handler``) and answers each chat
completion request with the next reply from its script, in the server's streaming format.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from triage.testing.fake_gateway import FakeResponse


@dataclass(frozen=True, slots=True)
class Call:
    """A tool call that the scripted model makes."""

    name: str
    arguments: Mapping[str, Any] | str = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Failure:
    """An error that the model's server answers with, in place of a reply."""

    message: str
    status: int = 500


Reply = str | Call | Failure | Sequence[Call] | Callable[[Mapping[str, Any]], "Reply"]


def _events(reply: str | Sequence[Call]) -> list[dict[str, Any]]:
    if isinstance(reply, str):
        # Split the text, so that clients see more than one piece.
        middle = len(reply) // 2
        pieces = [p for p in (reply[:middle], reply[middle:]) if p]
        events: list[dict[str, Any]] = [
            {"choices": [{"delta": {"content": piece}}]} for piece in pieces
        ]
        events.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        return events
    calls = []
    for index, call in enumerate(reply):
        arguments = (
            call.arguments if isinstance(call.arguments, str) else json.dumps(call.arguments)
        )
        calls.append(
            {
                "index": index,
                "id": f"call_{index}",
                "type": "function",
                "function": {"name": call.name, "arguments": arguments},
            }
        )
    return [
        {"choices": [{"delta": {"tool_calls": calls}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]


def _asks_for(request: Mapping[str, Any], field: str) -> bool:
    """Whether a request wants an answer in a fixed form that has this field."""
    try:
        properties = request["response_format"]["json_schema"]["schema"]["properties"]
    except (KeyError, TypeError):
        return False
    return field in properties


def _is_routing(request: Mapping[str, Any]) -> bool:
    """Whether a request is the assistant's question about what kind of request it has."""
    return _asks_for(request, "each")


def _is_rule_question(request: Mapping[str, Any]) -> bool:
    """Whether a request is the question which rule of the policy applies to a message."""
    return _asks_for(request, "applies")


def _is_later_question(request: Mapping[str, Any]) -> bool:
    """Whether a request is the question what the policy says is to happen to a message later."""
    return _asks_for(request, "later")


def _is_context_question(request: Mapping[str, Any]) -> bool:
    """Whether a request asks what the coding agent needs to know of a conversation."""
    return _asks_for(request, "context")


class ScriptedLlm:
    """Answers chat completion requests from a list of prepared replies.

    A reply is a text, a :class:`Call` (or several), or a function that is given the request
    body and returns one of those. When the script runs out, ``default`` is used.
    """

    def __init__(self, replies: Sequence[Reply] = (), *, default: Reply = "(no more replies)"):
        self.replies: list[Reply] = list(replies)
        self.default = default
        self.requests: list[dict[str, Any]] = []
        self.model = "scripted-test-model"
        self.fail_with: tuple[int, str] | None = None
        self.loading = False
        """Answer everything the way llama-server does until it has loaded its model."""
        # Before anything else, the assistant asks whether a request is about doing something
        # to every message of a kind. That question is answered from here, not from the
        # script: "no" unless a test says otherwise.
        self.route: Mapping[str, Any] | str | Callable[[dict[str, Any]], Any] = {"each": False}
        self.route_requests: list[dict[str, Any]] = []
        # When the policy is applied to mail that is already there, the assistant first asks
        # whether a rule applies to the message at all. Answered from here too: "yes", so
        # that what happens to a message is decided by the script, unless a test says
        # otherwise (an answer, or a function that is given the request and returns one).
        self.rule: Mapping[str, Any] | str | Callable[[dict[str, Any]], Any] = {
            "applies": True,
            "rule": "(a rule of the policy)",
        }
        self.rule_requests: list[dict[str, Any]] = []
        # After a message has been dealt with under the policy, the assistant asks what the
        # policy says is to happen to it later. Answered from here as well: "nothing",
        # unless a test says otherwise.
        self.later: Mapping[str, Any] | str | Callable[[dict[str, Any]], Any] = {
            "words": "",
            "later": [],
        }
        self.later_requests: list[dict[str, Any]] = []
        # Before a message for the coding agent is passed on from a conversation that went
        # on before it, the assistant asks what of that conversation the coding agent needs
        # to know. Answered from here: "nothing", unless a test says otherwise.
        self.context: Mapping[str, Any] | str = {"context": ""}
        self.context_requests: list[dict[str, Any]] = []

    def handler(self, method: str, path: str, body: bytes) -> FakeResponse:
        if self.loading:
            error = {"code": 503, "message": "Loading model", "type": "unavailable_error"}
            return FakeResponse.json({"error": error}, 503)
        if method == "GET" and path == "/v1/models":
            return FakeResponse.json({"data": [{"id": self.model}]})
        if method == "POST" and path == "/v1/chat/completions":
            if self.fail_with is not None:
                status, message = self.fail_with
                return FakeResponse.json({"error": {"message": message}}, status)
            request = json.loads(body)
            if _is_routing(request):
                self.route_requests.append(request)
                route = self.route(request) if callable(self.route) else self.route
                route = route if isinstance(route, str) else json.dumps(route)
                lines = [f"data: {json.dumps(event)}\n\n" for event in _events(route)]
                lines.append("data: [DONE]\n\n")
                return FakeResponse(
                    200, {"content-type": "text/event-stream"}, "".join(lines).encode()
                )
            if _is_rule_question(request):
                self.rule_requests.append(request)
                rule = self.rule(request) if callable(self.rule) else self.rule
                rule = rule if isinstance(rule, str) else json.dumps(rule)
                lines = [f"data: {json.dumps(event)}\n\n" for event in _events(rule)]
                lines.append("data: [DONE]\n\n")
                return FakeResponse(
                    200, {"content-type": "text/event-stream"}, "".join(lines).encode()
                )
            if _is_later_question(request):
                self.later_requests.append(request)
                later = self.later(request) if callable(self.later) else self.later
                later = later if isinstance(later, str) else json.dumps(later)
                lines = [f"data: {json.dumps(event)}\n\n" for event in _events(later)]
                lines.append("data: [DONE]\n\n")
                return FakeResponse(
                    200, {"content-type": "text/event-stream"}, "".join(lines).encode()
                )
            if _is_context_question(request):
                self.context_requests.append(request)
                context = (
                    self.context if isinstance(self.context, str) else json.dumps(self.context)
                )
                lines = [f"data: {json.dumps(event)}\n\n" for event in _events(context)]
                lines.append("data: [DONE]\n\n")
                return FakeResponse(
                    200, {"content-type": "text/event-stream"}, "".join(lines).encode()
                )
            self.requests.append(request)
            reply = self.replies.pop(0) if self.replies else self.default
            while callable(reply):
                reply = reply(request)
            if isinstance(reply, Failure):
                return FakeResponse.json({"error": {"message": reply.message}}, reply.status)
            if isinstance(reply, Call):
                reply = [reply]
            lines = [f"data: {json.dumps(event)}\n\n" for event in _events(reply)]
            lines.append("data: [DONE]\n\n")
            return FakeResponse(200, {"content-type": "text/event-stream"}, "".join(lines).encode())
        return FakeResponse.json({"error": {"message": "not found"}}, 404)

    def last_messages(self) -> list[dict[str, Any]]:
        """The messages of the most recent request."""
        return list(self.requests[-1]["messages"])
