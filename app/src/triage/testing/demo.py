"""Runs the app on this machine with made-up mail and a pretend model, to try the interface.

    uv run python -m triage.testing.demo --port 8765

Nothing here touches a mail server or a real model: the gateway is the in-memory fake with a
few synthetic messages, and the "model" follows a handful of fixed rules (applying the policy
to the inbox, whatever the policy says, moves the newsletter to the archive). There is no wrapper
app and no coding agent either: a request for a change to the app is approved by itself after
a few seconds (or refused, if it contains the word "refuse"), and answered by a few fixed
lines.
"""

from __future__ import annotations

import argparse
import tempfile
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from triage.server import SHUTDOWN_SECONDS, App
from triage.testing.fake_gateway import FakeGateway
from triage.testing.fake_llm import Call, Reply, ScriptedLlm
from triage.testing.samples import demo_gateway

#: Words in a request that make the pretend model move what it found, and where to.
_MOVES = {"archive": "archive", "delete": "trash", "trash": "trash"}


def _asked(messages: Sequence[Mapping[str, Any]]) -> str:
    """The user's latest message, in lower case."""
    for message in reversed(messages):
        if message.get("role") == "user":
            return str(message.get("content", "")).lower()
    return ""


def pretend_model(request: Mapping[str, Any]) -> Reply:
    """Decide what the pretend model does next, from the last message it was shown."""
    messages = request["messages"]
    last = messages[-1]
    if "one at a time" in str(messages[0].get("content", "")):
        # Many messages are gone through, each on its own (a request about every message of
        # a kind, or the policy applied to the inbox): newsletters go to the archive.
        shown = str(messages[1].get("content", ""))
        if last["role"] == "tool" or "newsletter" not in shown.lower():
            return "Skipped"
        handle = shown.split("[", 1)[1].split("]", 1)[0]
        return Call("move_messages", {"ids": [handle], "destination": "archive"})
    if request.get("response_format"):
        return (
            '{"summary": "A synthetic message for the demonstration.", "category": "work", '
            '"needs_reply": true, "urgency": "normal", "deadline": null}'
        )
    if last["role"] == "tool":
        content = str(last["content"])
        if content.startswith("Looked at "):
            # The report on a job that went through many messages.
            return "Done. " + " ".join(content.split("<search-results>")[0].split())
        if "<search-results>" in content:
            handles = [part.split("]")[0] for part in content.split("[")[1:4]]
            asked = _asked(messages)
            if "once i have replied" in asked and handles:
                # Something for later: it shows up in the Activity view.
                return Call(
                    "do_later",
                    {
                        "id": handles[0],
                        "when": "replied",
                        "action": "move",
                        "destination": "archive",
                    },
                )
            for word, destination in _MOVES.items():
                if word in asked and handles:
                    return Call("move_messages", {"ids": handles, "destination": destination})
            listed = ", ".join(f"[{handle}]" for handle in handles)
            return f"Here is what I found: {listed}. Open one to read it, or ask me about it."
        return f"Done. {content.splitlines()[0][:200]}"
    text = str(last.get("content", "")).lower()
    if any(word in text for word in ("dark mode", "feature", "the app", "button")):
        return Call("request_app_change")
    if "from now on" in text or "policy" in text:
        return Call(
            "propose_policy_change",
            {"new_policy": "Archive newsletters after a week.\nFlag anything from Alex Sample."},
        )
    if "folder" in text:
        return Call("list_folders")
    # Search for the longest word of the question, which tends to be the most specific.
    words = sorted(text.replace("?", " ").split(), key=len, reverse=True)[:1]
    return Call("search_mail", {"query": " ".join(words), "limit": 5})


#: What the pretend coding agent says and does, as (kind, text), one step at a time.
_CODING_AGENT = (
    ("status", "Read: /workspace/SPEC.md"),
    ("text", "This is the demonstration, so there is nothing that I could change."),
    ("done", "Nothing was changed: the demonstration has no coding agent."),
    ("status", "The app is up to date."),
)


def pretend_wrapper(fake: FakeGateway, stop: threading.Event, pace: float = 1.5) -> None:
    """Play the user at the wrapper's window, and the coding agent, until ``stop`` is set.

    Each request to the coding agent is decided after two steps of ``pace`` seconds, and an
    approved one is then answered a step at a time.
    """
    decided: set[str] = set()
    while not stop.wait(0.2):
        waiting = [
            request
            for request in list(fake.change_requests.values())
            if request.state == "pending" and request.id not in decided
        ]
        for request in waiting:
            decided.add(request.id)
            if stop.wait(2 * pace):
                return
            approve = "refuse" not in request.text.lower()
            fake.decide_change_request(request.id, approve=approve)
            for kind, text in _CODING_AGENT if approve else ():
                if stop.wait(pace):
                    return
                fake.push_coding_event(kind, text, request.id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8765)
    arguments = parser.parse_args()

    import uvicorn

    fake = demo_gateway()
    fake.llm_handler = ScriptedLlm(default=pretend_model).handler
    with tempfile.TemporaryDirectory(prefix="triage-demo-") as directory:
        app = App(
            gateway_url="http://gateway.invalid",
            cache_dir=f"{directory}/cache",
            config_dir=f"{directory}/config",
            transport=fake.transport(),
        )
        app.start()
        stop = threading.Event()
        threading.Thread(target=pretend_wrapper, args=(fake, stop), daemon=True).start()
        print(f"Email Triage demo on http://127.0.0.1:{arguments.port}/ (synthetic data)")
        try:
            uvicorn.run(
                app.asgi,
                host="127.0.0.1",
                port=arguments.port,
                log_level="warning",
                timeout_graceful_shutdown=SHUTDOWN_SECONDS,
            )
        finally:
            stop.set()
            app.close()


if __name__ == "__main__":
    main()
