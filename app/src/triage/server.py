"""The app's web server: the web interface and the API behind it.

It listens on plain HTTP inside the email sandbox. The only way in is the gateway's relay,
which requires the wrapper app's session and adds a strict Content-Security-Policy. All URLs
are relative.

Background work runs in three threads: keeping the local copy of the mail in sync, analysing
new messages with the local model, and listening for notifications from the gateway.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from triage import activity, older
from triage.agent import AUTOMATIC_TITLE, Agent
from triage.analysis import Analyser
from triage.attachments import AttachmentTexts, kind_of
from triage.chats import ChatStore, Item, decode_key, encode_key, message_card
from triage.gateway import GatewayClient, GatewayError, LogEntry, NotFoundError
from triage.later import LaterStore
from triage.llm import LlmClient, LlmError, LlmLoadingError, LlmUnavailableError
from triage.mime import attachment_content, split_quoted
from triage.policy import PolicyError, PolicyStore
from triage.progress import Progress
from triage.settings import SettingsStore
from triage.store import MessageKey, MessageSummary, Store, StoreError
from triage.sync import SyncEngine, SyncSnapshot

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent / "web"
SYNC_INTERVAL = 300.0
#: The policy is applied automatically only to mail that arrived this recently.
AUTOMATIC_MAX_AGE = timedelta(days=2)
MAX_CHAT_TEXT = 20_000
#: The activity view shows this many operations, the latest ones.
ACTIVITY_SHOWN = 500
#: How many notes about what went wrong with the policy the activity view shows.
POLICY_NOTES_SHOWN = 50
#: How many messages that the local copy lacks are fetched from the mail server at most
#: when the list of operations is asked for, so that the list can say what they were.
ACTIVITY_FETCHED = 20
#: The same, when the user asks to see the messages of one operation.
ENTRY_FETCHED = 50
#: How long the answer to "is the local model there?" is reused: while it is, and while it is
#: not (when the user is waiting for it, and it may be there a moment later).
LLM_STATUS_AGE = 10.0
LLM_STATUS_AGE_WAITING = 2.0
#: A model that has been loading for this long is reported as a failure, not as loading. A
#: model of some ten gigabytes is in memory within a minute or two.
LLM_LOADING_LIMIT = 300.0
_monotonic = time.monotonic

#: For the document that shows an HTML email inside a sandboxed frame: nothing is loaded from
#: anywhere, and no script runs, even if the document is opened on its own.
EMAIL_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox"

EMAIL_DOCUMENT = """<!doctype html>
<html><head><meta charset="utf-8">
<style>
body {{ font-family: -apple-system, system-ui, sans-serif; font-size: 14px; line-height: 1.45;
       color: #1b1b1b; background: #fff; margin: 12px; overflow-wrap: anywhere; }}
img {{ max-width: 100%; height: auto; }}
img[data-triage-blocked-src] {{ display: inline-block; min-width: 24px; min-height: 24px;
       border: 1px dashed #bbb; background: #f3f3f3; }}
blockquote {{ margin: 8px 0 8px 8px; padding-left: 10px; border-left: 2px solid #ccc;
       color: #555; }}
table {{ max-width: 100%; }}
</style></head><body>{body}</body></html>"""


class Problem(Exception):
    """An error to be reported to the interface."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _problem_response(problem: Problem) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": problem.code, "message": problem.message}}, status_code=problem.status
    )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _sync_json(snapshot: SyncSnapshot) -> dict[str, Any]:
    return {
        "state": snapshot.state,
        "started": _iso(snapshot.started_at),
        "finished": _iso(snapshot.finished_at),
        "messages_total": snapshot.messages_total,
        "messages_done": snapshot.messages_done,
        "errors": snapshot.errors,
        "accounts": [
            {
                "account": account.account,
                "error": account.error,
                "folders": [
                    {
                        "folder": folder.folder,
                        "state": folder.state,
                        "messages_total": folder.messages_total,
                        "messages_done": folder.messages_done,
                        "error": folder.error,
                    }
                    for folder in account.folders
                ],
            }
            for account in snapshot.accounts
        ],
    }


def _sender(message: MessageSummary) -> str:
    """Who a message is from, in a few words: the name, or the address if there is none."""
    first = message.from_[0] if message.from_ else None
    return "" if first is None else (first.name or first.address)


def _addresses(addresses: Any) -> list[dict[str, str]]:
    return [{"name": a.name, "address": a.address} for a in addresses]


class App:
    """Everything the app consists of, wired together."""

    def __init__(
        self,
        *,
        gateway_url: str | None = None,
        cache_dir: str | os.PathLike[str] | None = None,
        config_dir: str | os.PathLike[str] | None = None,
        transport: httpx.BaseTransport | None = None,
        web_dir: Path | None = None,
    ):
        self.gateway = GatewayClient(gateway_url, transport=transport)
        self.llm = LlmClient(gateway_url, transport=transport)
        self.store = Store(cache_dir)
        self.chats = ChatStore(cache_dir or self.store.cache_dir)
        self.later = LaterStore(cache_dir or self.store.cache_dir)
        self.texts = AttachmentTexts(cache_dir or self.store.cache_dir)
        self.policy = PolicyStore(config_dir)
        self.settings = SettingsStore(config_dir)
        self.sync = SyncEngine(self.gateway, self.store)
        self.analyser = Analyser(self.llm, self.store, user_name=self._user_name)
        #: How far the model has got with the mail that it has not read yet.
        self.reading = Progress()
        self._sync_wanted = threading.Event()
        self.agent = Agent(
            llm=self.llm,
            store=self.store,
            gateway=self.gateway,
            chats=self.chats,
            policy=self.policy,
            later=self.later,
            texts=self.texts,
            on_mail_changed=self._sync_wanted.set,
            time_zone=lambda: self.settings.get().time_zone,
        )
        self._agent_lock = threading.Lock()
        #: The conversation in which the assistant answers the user, while it does.
        self._answering: int | None = None
        # Places at which the mail server has no message, as far as it was asked.
        self._not_on_server: set[tuple[str, activity.Place]] = set()
        self._stopping = threading.Event()
        self._threads: list[threading.Thread] = []
        self._notices: deque[dict[str, str]] = deque(maxlen=20)
        self._cache_lock = threading.Lock()
        self._accounts_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._llm_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._llm_loading_since: float | None = None
        self._log_lock = threading.Lock()
        self._log_entries: list[LogEntry] = []
        self.web_dir = web_dir or WEB_DIR
        self.asgi = self._build()

    # -- background work -----------------------------------------------------------------

    def start(self) -> None:
        """Start the background threads."""
        self._sync_wanted.set()
        for target in (self._sync_loop, self._analysis_loop, self._events_loop):
            thread = threading.Thread(target=target, name=target.__name__, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stopping.set()
        self._sync_wanted.set()

    def close(self) -> None:
        self.stop()
        for thread in self._threads:
            thread.join(timeout=5)
        self.gateway.close()
        self.llm.close()
        self.chats.close()
        self.later.close()
        self.texts.close()
        self.store.close()

    def _sync_loop(self) -> None:
        while not self._stopping.is_set():
            self._sync_wanted.wait(timeout=SYNC_INTERVAL)
            self._sync_wanted.clear()
            if self._stopping.is_set():
                return
            try:
                self.sync.sync_all()
                # What was arranged for later is judged by the local copy of the mail, so
                # the moment to look is when that copy is fresh.
                self.carry_out_arrangements()
            except Exception:
                logger.exception("sync failed")
                self._stopping.wait(10)

    def carry_out_arrangements(self) -> int:
        """Do what was arranged for later and has become due. Returns how much was done."""
        if not self.later.waiting():
            return 0
        # Not across something that the assistant is doing for the user; the next sync will do.
        if not self._agent_lock.acquire(timeout=60):
            return 0
        try:
            automatic = self.settings.get().apply_policy_automatically
            return self.agent.carry_out_arrangements(policy_too=automatic)
        finally:
            self._agent_lock.release()

    def _analysis_loop(self) -> None:
        while not self._stopping.wait(2):
            try:
                done = self.work_on_new_mail()
            except LlmLoadingError:
                self._waiting_for_model()
                self._stopping.wait(5)
                continue
            except LlmError:
                self._waiting_for_model()
                self._stopping.wait(30)
                continue
            except Exception:
                logger.exception("the work on new mail failed")
                self._stopping.wait(60)
                continue
            if done == 0:
                self._stopping.wait(20)

    def _waiting_for_model(self) -> None:
        self.reading.waiting("model")
        self.agent.policy_progress.waiting("model")

    def work_on_new_mail(self) -> int | None:
        """One round of what the model does with mail by itself: apply the policy to a few of
        the messages that it is still to be applied to, and describe a few of the messages
        that it has not read yet.

        Returns how many messages were dealt with, or None if the assistant is busy. How far
        the two have got is kept for the status. Raises :class:`LlmError` if the model is
        not there.
        """
        if self._agent_lock.locked():
            # The user's question comes first.
            self.reading.waiting("assistant")
            if not self.agent.policy_in_hand:
                # What has arrived meanwhile is counted all the same, so that the user
                # sees that it waits. (If the assistant is applying the policy for the
                # user, the count is its own.)
                self._note_arrivals()
                self.agent.policy_counted()
                self.agent.policy_progress.waiting("assistant")
            return None
        self.reading.counted(self.analyser.pending())
        done = self.apply_pending_policy()
        return done + self.analyser.run_pending(
            limit=5, should_stop=self._agent_lock.locked, progress=self.reading
        )

    def _note_arrivals(self) -> bool:
        """Mark the inbox messages that have no mark yet. Returns whether the user wants
        the policy applied to new mail."""
        automatic = self.settings.get().apply_policy_automatically
        self.store.policy_note_arrivals(
            apply=automatic, since=datetime.now(UTC) - AUTOMATIC_MAX_AGE
        )
        return automatic

    def apply_pending_policy(self, limit: int = 5) -> int:
        """Apply the policy to messages that it is still to be applied to, the newest first.

        Those are the messages that have newly arrived, if the user wants the policy applied
        to new mail (see ``Store.policy_note_arrivals``), and the messages that the user
        asked for with "Apply to the inbox now" and that were not reached before the app
        stopped. Each has a mark in the cache, so this goes on after a restart where it
        was. A message is tried once: what goes wrong is noted for the Activity view.

        Returns how many messages were dealt with. Raises :class:`LlmUnavailableError` if
        the model is not there; the message that it was asked about then waits.
        """
        automatic = self._note_arrivals()
        agent = self.agent
        if self.store.policy_interrupted() and self._agent_lock.acquire(blocking=False):
            # Nothing is being dealt with now, so these are left from before.
            try:
                agent.policy_interrupted()
            finally:
                self._agent_lock.release()
        agent.policy_counted()
        done = 0
        for mark in self.store.policy_pending(limit):
            if self._stopping.is_set():
                break
            if mark.asked == "arrival" and not (automatic and mark.in_inbox):
                # The user has switched it off since, or has moved the message away.
                self.store.policy_finish(mark.account, mark.content_hash, "passed")
                agent.policy_counted()
                continue
            # The user's own questions come first; wait for the assistant to be free.
            if not self._agent_lock.acquire(blocking=False):
                agent.policy_progress.waiting("assistant")
                if not self._agent_lock.acquire(timeout=300):
                    break
            try:
                agent.carry_out_policy(mark.message.key, arrived=mark.asked == "arrival")
            except LlmUnavailableError:
                raise
            except Exception:
                # Once, like everything else that goes wrong with a message.
                logger.exception("applying the policy to a message failed")
                agent.policy_settled(
                    mark.message,
                    mark.content_hash,
                    ["Something went wrong inside the app while this message was dealt with"],
                )
            finally:
                self._agent_lock.release()
            done += 1
        return done

    def _events_loop(self) -> None:
        seq = 0
        while not self._stopping.is_set():
            try:
                page = self.gateway.events(after=seq, wait=25)
            except GatewayError:
                self._stopping.wait(5)
                continue
            except Exception:
                logger.exception("reading events failed")
                self._stopping.wait(30)
                continue
            seq = max(seq, page.last_seq)
            for event in page.events:
                self._handle_event(event.kind, event.time, event.data)

    def _handle_event(self, kind: str, when: datetime, data: Mapping[str, Any]) -> None:
        if kind == "deletion_rate":
            self._notices.append(
                {
                    "kind": kind,
                    "time": when.isoformat(),
                    "text": (
                        f"{data.get('count')} messages were moved to the trash in the account "
                        f"{data.get('account')} within {data.get('window_minutes')} minutes."
                    ),
                }
            )
        elif kind == "accounts_changed":
            with self._cache_lock:
                self._accounts_cache = (0.0, [])
            self._sync_wanted.set()
        elif kind == "change_request":
            request_id, state = data.get("id"), data.get("state")
            if isinstance(request_id, str) and isinstance(state, str):
                sent = None
                if data.get("edited") is True:
                    # The user changed the text before they approved it: show what was sent.
                    try:
                        sent = self.gateway.change_request(request_id).text
                    except GatewayError:
                        # It stays as it is noted here, and is asked about again, with
                        # its text, when it is next shown.
                        return
                self.chats.set_change_request_state(request_id, state, sent)

    # -- cached lookups ------------------------------------------------------------------

    def _accounts(self) -> list[dict[str, Any]]:
        with self._cache_lock:
            fetched, accounts = self._accounts_cache
        if time.monotonic() - fetched < 5:
            return accounts
        try:
            accounts = [
                {"id": a.id, "address": a.address, "display_name": a.display_name}
                for a in self.gateway.accounts()
            ]
        except GatewayError:
            return accounts
        with self._cache_lock:
            self._accounts_cache = (time.monotonic(), accounts)
        return accounts

    def _user_name(self) -> str:
        names = [a["display_name"] for a in self._accounts() if a["display_name"]]
        return names[0] if names else "the user"

    def _llm_status(self) -> dict[str, Any]:
        """Whether the local model can be used, for the status area.

        A model server that was just started answers, but refuses everything until the model
        is in memory. That is reported as ``loading``, not as an error, unless it goes on for
        longer than loading can take.
        """
        now = _monotonic()
        with self._cache_lock:
            fetched, status = self._llm_cache
            loading_since = self._llm_loading_since
        age = LLM_STATUS_AGE if status.get("available") else LLM_STATUS_AGE_WAITING
        if status and now - fetched < age:
            return status
        status = {"available": False, "loading": False, "model": None, "error": None}
        try:
            self.llm.forget_model()
            status.update(available=True, model=self.llm.model())
            loading_since = None
        except LlmLoadingError:
            loading_since = now if loading_since is None else loading_since
            if now - loading_since < LLM_LOADING_LIMIT:
                status["loading"] = True
            else:
                minutes = round(LLM_LOADING_LIMIT / 60)
                status["error"] = (
                    f"the local model has been loading for more than {minutes} minutes"
                )
        except LlmError as exc:
            status["error"] = str(exc)
            loading_since = None
        with self._cache_lock:
            self._llm_cache = (_monotonic(), status)
            self._llm_loading_since = loading_since
        return status

    def _refresh_change_requests(self) -> list[dict[str, Any]]:
        requests = self.chats.change_requests()
        for request in requests:
            if request["state"] != "pending":
                continue
            sent = None
            try:
                current = self.gateway.change_request(request["id"])
                state, sent = current.state, current.text
            except NotFoundError:
                state = "expired"  # the gateway was restarted and has forgotten it
            except GatewayError:
                continue
            if state != request["state"]:
                self.chats.set_change_request_state(request["id"], state, sent)
                request["state"] = state
                if sent is not None:
                    request["text"], request["edited"] = sent, True
        return requests

    def _item_json(self, item: Item, requests: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
        """An item as the interface sees it, with the current state of what it refers to."""
        data = item.to_json()
        change_request = data["change_request"]
        if change_request and change_request.get("id") in requests:
            # Its state now, and its text as it was sent, if the user changed it.
            now = requests[change_request["id"]]
            data["change_request"] = {
                **change_request,
                **{name: now[name] for name in ("state", "text", "edited")},
            }
        proposal = data["policy_proposal"]
        if proposal:
            current = self.policy.proposal(proposal.get("id", ""))
            if current is not None:
                data["policy_proposal"] = {**proposal, "state": current.state}
        return data

    # -- routes --------------------------------------------------------------------------

    def _build(self) -> Starlette:
        routes = [
            Route("/healthz", self.healthz),
            Route("/api/status", self.status),
            Route("/api/sync", self.start_sync, methods=["POST"]),
            Route("/api/assistant/stop", self.stop_assistant, methods=["POST"]),
            Route("/api/conversations", self.conversations, methods=["GET", "POST"]),
            Route("/api/conversations/{conversation_id:int}", self.conversation),
            Route(
                "/api/conversations/{conversation_id:int}/messages",
                self.post_message,
                methods=["POST"],
            ),
            Route(
                "/api/conversations/{conversation_id:int}/delete",
                self.delete_conversation,
                methods=["POST"],
            ),
            Route("/api/messages/{key}", self.message),
            Route("/api/messages/{key}/html", self.message_html),
            Route("/api/messages/{key}/attachments/{number:int}/text", self.attachment_text),
            Route("/api/search", self.search),
            Route("/api/activity", self.activity),
            Route("/api/activity/{seq:int}/messages", self.activity_messages),
            Route("/api/activity/{seq:int}/undo", self.undo, methods=["POST"]),
            Route("/api/arrangements", self.arrangements),
            Route("/api/arrangements/{id:int}/cancel", self.cancel_arrangement, methods=["POST"]),
            Route("/api/policy", self.policy_endpoint, methods=["GET", "PUT"]),
            Route("/api/policy/history", self.policy_history),
            Route("/api/policy/history/{version}", self.policy_version),
            Route("/api/policy/proposals/{proposal_id}", self.decide_proposal, methods=["POST"]),
            Route("/api/settings", self.settings_endpoint, methods=["GET", "PUT"]),
            Route("/api/coding", self.coding),
            Route("/api/coding/requests", self.coding_request, methods=["POST"]),
            Route("/api/{rest:path}", self.not_found, methods=["GET", "POST", "PUT", "DELETE"]),
            Mount("/", app=StaticFiles(directory=self.web_dir, html=True, check_dir=False)),
        ]
        app = Starlette(routes=routes)
        app.add_exception_handler(Problem, self._on_problem)
        app.add_exception_handler(GatewayError, self._on_gateway_error)
        app.add_exception_handler(PolicyError, self._on_policy_error)
        app.add_middleware(_HeadersMiddleware)
        return app

    @staticmethod
    async def _on_problem(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, Problem)
        return _problem_response(exc)

    @staticmethod
    async def _on_gateway_error(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, GatewayError)
        status = exc.status if exc.status and 400 <= exc.status < 600 else 502
        return _problem_response(Problem(status, exc.code, exc.message))

    @staticmethod
    async def _on_policy_error(request: Request, exc: Exception) -> JSONResponse:
        return _problem_response(Problem(400, "bad_request", str(exc)))

    @staticmethod
    async def _body(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except ValueError as exc:
            raise Problem(400, "bad_request", "The request body is not valid JSON.") from exc
        if not isinstance(body, dict):
            raise Problem(400, "bad_request", "The request body must be an object.")
        return body

    def not_found(self, request: Request) -> Response:
        raise Problem(404, "not_found", "There is no such endpoint.")

    def healthz(self, request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    def status(self, request: Request) -> Response:
        requests = self.chats.change_requests()
        return JSONResponse(
            {
                "accounts": self._accounts(),
                "sync": _sync_json(self.sync.progress.snapshot()),
                "llm": self._llm_status(),
                # How far the model has got with the mail that it has not read yet, and
                # with the messages that the policy is still to be applied to.
                "reading": self.reading.snapshot(),
                "policy": self.agent.policy_progress.snapshot(),
                "counts": [
                    {"account": c.account, "folder": c.folder, "total": c.total, "unread": c.unread}
                    for c in self.store.counts()
                ],
                "notices": list(self._notices),
                "pending_change_requests": sum(r["state"] == "pending" for r in requests),
                # So that a request shown in the chat can say what was decided about it.
                # With the text of those that the user changed before approving them, so
                # that a page which shows the request can show what was sent.
                "change_requests": [
                    {"id": r["id"], "state": r["state"]}
                    | ({"edited": True, "text": r["text"]} if r["edited"] else {})
                    for r in requests
                ],
                "pending_policy_proposals": sum(
                    p.state == "pending" for p in self.policy.proposals()
                ),
            }
        )

    def start_sync(self, request: Request) -> Response:
        self._sync_wanted.set()
        return JSONResponse({}, status_code=202)

    # -- conversations

    async def conversations(self, request: Request) -> Response:
        if request.method == "POST":
            return JSONResponse(self.chats.create().to_json())
        listed = [c.to_json() for c in self.chats.conversations()]
        return JSONResponse({"conversations": listed})

    def conversation(self, request: Request) -> Response:
        conversation_id = request.path_params["conversation_id"]
        conversation = self.chats.conversation(conversation_id)
        if conversation is None:
            raise Problem(404, "not_found", "There is no such conversation.")
        requests = {r["id"]: r for r in self._refresh_change_requests()}
        items = [self._item_json(item, requests) for item in self.chats.items(conversation_id)]
        return JSONResponse({**conversation.to_json(), "items": items})

    def delete_conversation(self, request: Request) -> Response:
        """Remove a conversation that the user no longer needs. It cannot be brought back.

        Not while the assistant is at work in it: what it writes next would have nowhere to
        go. Other conversations can be removed meanwhile.
        """
        conversation_id = request.path_params["conversation_id"]
        conversation = self.chats.conversation(conversation_id)
        if conversation is None:
            raise Problem(404, "not_found", "There is no such conversation.")
        free = self._agent_lock.acquire(blocking=False)
        try:
            if not free:
                answering = self._answering
                # Work that nobody asked for in a conversation (the policy applied to new
                # mail, things arranged for later) is recorded in the automatic one.
                in_use = (
                    conversation.title == AUTOMATIC_TITLE
                    if answering is None
                    else answering == conversation_id
                )
                if in_use:
                    raise Problem(
                        409,
                        "busy",
                        "The assistant is still at work in this conversation. Stop it, or "
                        "wait until it has finished, and then delete the conversation.",
                    )
            self.chats.delete(conversation_id)
        finally:
            if free:
                self._agent_lock.release()
        return JSONResponse({})

    async def post_message(self, request: Request) -> Response:
        conversation_id = request.path_params["conversation_id"]
        body = await self._body(request)
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise Problem(400, "bad_request", "The message is empty.")
        if len(text) > MAX_CHAT_TEXT:
            raise Problem(400, "bad_request", "The message is too long.")
        if self.chats.conversation(conversation_id) is None:
            raise Problem(404, "not_found", "There is no such conversation.")
        # The button "Apply to the inbox now" sends its request with this: then it is known
        # what is asked for, and the model is not asked to find out.
        apply_policy = body.get("apply_policy") is True
        return StreamingResponse(
            self._reply_stream(conversation_id, text, apply_policy=apply_policy),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    async def stop_assistant(self, request: Request) -> Response:
        """End what the assistant is doing for the user, as soon as it can be interrupted."""
        if self._agent_lock.locked():
            self.agent.stop()
        return JSONResponse({})

    def _reply_stream(
        self, conversation_id: int, text: str, *, apply_policy: bool = False
    ) -> Iterator[bytes]:
        def frame(kind: str, data: Mapping[str, Any]) -> bytes:
            return f"event: {kind}\ndata: {json.dumps(data)}\n\n".encode()

        if not self._agent_lock.acquire(blocking=False):
            yield frame("error", {"message": "The assistant is still busy with another question."})
            yield frame("done", {})
            return
        self._answering = conversation_id
        try:
            for event in self.agent.reply(conversation_id, text, apply_policy=apply_policy):
                yield frame(event.kind, event.data)
        except Exception:
            logger.exception("the assistant failed")
            yield frame("error", {"message": "Something went wrong inside the app."})
            yield frame("done", {})
        finally:
            self._answering = None
            self._agent_lock.release()

    # -- messages

    def _key(self, request: Request) -> MessageKey:
        key = decode_key(request.path_params["key"])
        if key is None:
            raise Problem(404, "not_found", "There is no such message.")
        return key

    def _locate(self, request: Request) -> MessageKey:
        """Where the message that a link names is now.

        A link names the place where a message was when the link was made. If the message
        has since been moved through this app (by the assistant, by the policy, or by an
        undo), the operation log says where it went.
        """
        key = self._key(request)
        if self.store.get_summary(key) is not None:
            return key
        try:
            log = self._log()
        except GatewayError:
            log = []
        place = activity.Place(key.folder, key.uid_validity, key.uid)
        trail = activity.follow(key.account, place, log)
        found = self._find(key.account, trail)
        if found is None and self._bring(key.account, trail[-1:]):
            # A message that is older than what is kept of the folder it was moved to.
            found = self._find(key.account, trail)
        if found is not None:
            return found.key
        if len(trail) > 1:
            # The mail is fetched a moment after it was changed; make sure that it will be.
            self._sync_wanted.set()
            raise Problem(
                404,
                "not_found",
                f"The message was moved to {trail[-1].folder}, and is no longer there: it "
                "was moved or deleted since, outside this app.",
            )
        raise Problem(404, "not_found", "The message is no longer in this folder.")

    def _find(self, account: str, trail: list[activity.Place]) -> MessageSummary | None:
        """The message at the latest place of its trail at which the local copy has it."""
        for place in reversed(trail):
            key = MessageKey(account, place.folder, place.uid_validity, place.uid)
            summary = self.store.get_summary(key)
            if summary is not None:
                return summary
        return None

    def _bring(self, account: str, places: list[activity.Place]) -> bool:
        """Fetch messages that the local copy lacks from the mail server (see ``older.bring``).

        Returns whether any came. What the server does not have either is remembered, so
        that it is not asked for again and again.
        """
        groups: dict[tuple[str, int], list[int]] = {}
        for place in places:
            if (account, place) not in self._not_on_server:
                groups.setdefault((place.folder, place.uid_validity), []).append(place.uid)
        came = False
        for (folder, uid_validity), uids in groups.items():
            try:
                there = older.bring(
                    self.gateway, self.store, account, folder, uid_validity, uids, datetime.now(UTC)
                )
            except (GatewayError, StoreError) as exc:
                logger.warning("could not fetch from %s/%s: %s", account, folder, exc)
                continue
            came = came or bool(there)
            if len(self._not_on_server) > 10_000:
                self._not_on_server.clear()
            for uid in uids:
                if uid not in there:
                    self._not_on_server.add((account, activity.Place(folder, uid_validity, uid)))
        return came

    def message(self, request: Request) -> Response:
        key = self._locate(request)
        message = self.store.get_message(key)
        if message is None:
            raise Problem(404, "not_found", "The message is no longer in this folder.")
        parsed = self.store.get_parsed(key)
        split = split_quoted(message.body)
        analysis = self.store.get_analysis(key)
        result = analysis.result if analysis and "summary" in analysis.result else None
        return JSONResponse(
            {
                # Where the message is now, which may not be where the link said.
                "key": encode_key(key),
                "account": key.account,
                "folder": key.folder,
                "subject": message.subject,
                "from": _addresses(message.from_),
                "to": _addresses(message.to),
                "cc": _addresses(message.cc),
                "date": message.timestamp.isoformat(),
                "flags": list(message.flags),
                "text": {"body": split.body, "signature": split.signature, "quoted": split.quoted},
                "has_html": bool(parsed and parsed.html),
                "blocked_remote_content": parsed.blocked_remote_content if parsed else 0,
                "attachments": [
                    {
                        # Its place among all the parts that are files, which is how it
                        # is asked for; pictures shown in the text are left out here.
                        "number": number,
                        "filename": a.filename or "",
                        "content_type": a.content_type,
                        "size": a.size,
                        "readable": kind_of(a.content_type, a.filename) is not None,
                    }
                    for number, a in enumerate(message.attachments, start=1)
                    if not a.inline
                ],
                "analysis": dict(result) if result else None,
            }
        )

    def attachment_text(self, request: Request) -> Response:
        """What an attachment says, as text. The file itself is never sent to the interface:
        it is read here, in the sandbox (see `attachments.py`)."""
        key = self._locate(request)
        message = self.store.get_message(key)
        if message is None:
            raise Problem(404, "not_found", "The message is no longer in this folder.")
        number = request.path_params["number"]
        if not 1 <= number <= len(message.attachments):
            raise Problem(404, "not_found", "The message has no such attachment.")
        listed = message.attachments[number - 1]
        raw = self.store.get_raw(key)
        found = attachment_content(raw, number - 1) if raw is not None else None
        if found is None or found[0] != listed:
            raise Problem(404, "not_found", "The attachment could not be found in the message.")
        extracted = self.texts.read(listed.content_type, listed.filename, found[1])
        return JSONResponse(
            {"ok": extracted.ok, "text": extracted.text, "note": extracted.note},
            headers={"Cache-Control": "no-store"},
        )

    def message_html(self, request: Request) -> Response:
        parsed = self.store.get_parsed(self._locate(request))
        if parsed is None or not parsed.html:
            raise Problem(404, "not_found", "The message has no HTML part.")
        return HTMLResponse(
            EMAIL_DOCUMENT.format(body=parsed.html),
            headers={"Content-Security-Policy": EMAIL_CSP, "Cache-Control": "no-store"},
        )

    def search(self, request: Request) -> Response:
        params = request.query_params
        try:
            limit = max(1, min(int(params.get("limit", "30")), 100))
        except ValueError as exc:
            raise Problem(400, "bad_request", "limit must be a number.") from exc
        query = params.get("q", "")
        found = self.store.search(
            query,
            account=params.get("account") or None,
            folder=params.get("folder") or None,
            unread=True if params.get("unread") in ("1", "true") else None,
            order="relevance" if query.strip() else "date",
            limit=limit,
        )
        return JSONResponse({"messages": [message_card(m) for m in found]})

    # -- activity

    def _log(self) -> list[LogEntry]:
        """The whole operation log, oldest first.

        The gateway only ever appends to it, so what was read once is kept, and each call
        asks only for what came after.
        """
        with self._log_lock:
            entries = self._log_entries
            while True:
                after = entries[-1].seq if entries else 0
                page = self.gateway.log(after=after, limit=1000)
                if page.last_seq < after:
                    # The gateway's log has begun again (its data was removed).
                    entries.clear()
                    continue
                entries.extend(page.entries)
                if not page.entries or entries[-1].seq >= page.last_seq:
                    return list(entries)

    def _about(
        self, entry: LogEntry, moves: activity.Onward, fetch: int
    ) -> tuple[list[MessageSummary | None], int]:
        """The messages that an operation was about, where they are now.

        ``None`` stands for one that cannot be found: moved or deleted since by something
        other than this app. Up to ``fetch`` messages that the local copy lacks are fetched
        from the mail server; the second value says how many of those were.
        """
        if entry.op == "draft":
            folder, message_id = entry.data.get("folder"), entry.data.get("message_id")
            if isinstance(folder, str) and isinstance(message_id, str):
                return [self.store.find_by_message_id(entry.account, folder, message_id)], 0
            return [], 0
        trails = activity.trails(entry, moves)
        found = [self._find(entry.account, trail) for trail in trails]
        lacking = [
            trail[-1]
            for trail, summary in zip(trails, found, strict=True)
            # What the server was asked for in vain does not use up what may be fetched.
            if summary is None and trail and (entry.account, trail[-1]) not in self._not_on_server
        ][: max(fetch, 0)]
        if lacking and self._bring(entry.account, lacking):
            found = [self._find(entry.account, trail) for trail in trails]
        return found, len(lacking)

    def activity(self, request: Request) -> Response:
        try:
            after = int(request.query_params.get("after", "0"))
        except ValueError as exc:
            raise Problem(400, "bad_request", "after must be a number.") from exc
        log = self._log()
        undone = self.chats.undone()
        # An undo is shown at the entry that it undid, and not as something new that was done.
        undoing = activity.reversals(log, undone, self.chats.undoing())
        moves = activity.onward(log)
        shown = [e for e in log if e.seq not in undoing][-ACTIVITY_SHOWN:]
        entries = []
        fetch = ACTIVITY_FETCHED
        # The newest first: if not all can be fetched, the ones at the top of the list are.
        for entry in reversed(shown):
            if entry.seq <= after:
                continue
            about = None
            if activity.message_count(entry) > 0:
                found, fetched = self._about(entry, moves, fetch)
                fetch -= fetched
                first = next((summary for summary in found if summary is not None), None)
                if first is not None:
                    about = {
                        # A draft is the user's own: what it is called says enough.
                        "from": "" if entry.op == "draft" else _sender(first),
                        "subject": first.subject,
                    }
            entries.append(
                {
                    "seq": entry.seq,
                    "time": entry.time.isoformat(),
                    "account": entry.account,
                    "op": entry.op,
                    "summary": activity.describe(entry),
                    "messages": activity.message_count(entry),
                    "about": about,
                    "undoable": activity.undoable(entry),
                    "undone": entry.seq in undone,
                    "error": entry.data.get("error"),
                }
            )
        entries.reverse()
        entries = self._with_policy_notes(entries)
        # ``more``: as many messages were fetched as may be at a time, and there may be
        # others that the list cannot name yet. Asked again, it fetches the next ones.
        return JSONResponse(
            {"entries": entries, "last_seq": log[-1].seq if log else 0, "more": fetch <= 0}
        )

    def _with_policy_notes(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The entries of the activity view, with what went wrong when the policy was
        applied to a message put among them by time.

        Those are the app's own notes: the record of what was done to the mailboxes is the
        gateway's, and has nothing about what was not done. They have no number (``seq``)
        and cannot be undone; ``note`` tells them apart, and ``key`` says where the message
        is now, if the cache has it.
        """
        notes = []
        for note in self.store.policy_notes()[-POLICY_NOTES_SHOWN:]:
            found = self.store.find_content(note.account, note.content_hash)
            notes.append(
                {
                    "seq": None,
                    "note": note.id,
                    "time": note.time.isoformat(),
                    "account": note.account,
                    "op": "policy",
                    "summary": "Applying your policy to a message",
                    "messages": 1 if found is not None else 0,
                    "about": {"from": note.sender, "subject": note.subject},
                    "key": None if found is None else encode_key(found.key),
                    "undoable": False,
                    "undone": False,
                    "error": note.text,
                }
            )
        if not notes:
            return entries
        # Both lists are in the order of time already; the sort keeps that where times are
        # equal, and an operation comes before the note about the message that it left.
        merged = entries + notes
        merged.sort(key=lambda entry: datetime.fromisoformat(entry["time"]))
        return merged

    def activity_messages(self, request: Request) -> Response:
        """The messages that an operation was about, where they are now.

        ``missing`` counts those that the app cannot find: moved or deleted since by
        something other than this app.
        """
        seq = request.path_params["seq"]
        log = self._log()
        entry = next((e for e in log if e.seq == seq), None)
        if entry is None:
            raise Problem(404, "not_found", "There is no such entry.")
        found, _ = self._about(entry, activity.onward(log), ENTRY_FETCHED)
        cards = [message_card(summary) for summary in found if summary is not None]
        return JSONResponse({"messages": cards, "missing": len(found) - len(cards)})

    def arrangements(self, request: Request) -> Response:
        """What is waiting to be done to a message once something has happened."""
        automatic = self.settings.get().apply_policy_automatically
        waiting = []
        for arrangement in self.later.waiting():
            summary = self.store.get_summary(arrangement.key)
            waiting.append(
                {
                    "id": arrangement.id,
                    "time": arrangement.created.isoformat(),
                    "text": f"{arrangement.what()} {arrangement.condition()}",
                    "origin": arrangement.origin,
                    # What the policy led to waits while the policy is not applied.
                    "paused": arrangement.origin == "policy" and not automatic,
                    "subject": arrangement.subject,
                    "message": None if summary is None else message_card(summary),
                }
            )
        return JSONResponse({"arrangements": waiting})

    def cancel_arrangement(self, request: Request) -> Response:
        if not self.later.close_one(request.path_params["id"], "cancelled", "cancelled by you"):
            raise Problem(404, "not_found", "Nothing of the kind is waiting any more.")
        return JSONResponse({})

    def undo(self, request: Request) -> Response:
        seq = request.path_params["seq"]
        page = self.gateway.log(after=seq - 1, limit=1)
        entry = next((e for e in page.entries if e.seq == seq), None)
        if entry is None:
            raise Problem(404, "not_found", "There is no such entry.")
        if seq in self.chats.undone():
            raise Problem(400, "bad_request", "This has already been undone.")
        try:
            result = activity.undo(self.gateway, entry)
        except activity.UndoError as exc:
            raise Problem(400, "bad_request", "This cannot be undone.") from exc
        by = None
        with contextlib.suppress(GatewayError):
            later = self.gateway.log(after=page.last_seq, limit=1000).entries
            by = activity.reversal_of(entry, later)
        self.chats.mark_undone(seq, by)
        if result is not None:
            # The local copy follows the messages back at once, and so do their ids.
            data = entry.data
            with contextlib.suppress(StoreError):
                went = activity.moved_in_store(
                    self.store,
                    entry.account,
                    data["destination"],
                    data["destination_uid_validity"],
                    data["folder"],
                    result,
                    datetime.now(UTC) + older.KEEP_FOR,
                )
                for old, new in went.items():
                    self.chats.message_moved(old, new)
        self._sync_wanted.set()
        return JSONResponse({})

    # -- policy

    async def policy_endpoint(self, request: Request) -> Response:
        if request.method == "PUT":
            body = await self._body(request)
            text = body.get("text")
            if not isinstance(text, str):
                raise Problem(400, "bad_request", "text is missing.")
            self.policy.save(text, author="user")
            return JSONResponse({})
        proposals = [
            {"id": p.id, "time": p.time, "text": p.text, "diff": p.diff, "state": p.state}
            for p in self.policy.proposals()
        ]
        return JSONResponse(
            {
                "text": self.policy.text(),
                "updated": _iso(self.policy.updated()),
                "proposals": proposals,
            }
        )

    def policy_history(self, request: Request) -> Response:
        versions = [
            {"id": v.id, "time": v.time.isoformat(), "summary": v.summary}
            for v in self.policy.history()
        ]
        return JSONResponse({"versions": versions})

    def policy_version(self, request: Request) -> Response:
        try:
            text = self.policy.version(request.path_params["version"])
        except PolicyError as exc:
            raise Problem(404, "not_found", "There is no such version.") from exc
        return JSONResponse({"text": text})

    async def decide_proposal(self, request: Request) -> Response:
        body = await self._body(request)
        accept = body.get("accept")
        if not isinstance(accept, bool):
            raise Problem(400, "bad_request", "accept must be true or false.")
        self.policy.decide(request.path_params["proposal_id"], accept)
        return JSONResponse({})

    async def settings_endpoint(self, request: Request) -> Response:
        if request.method == "PUT":
            try:
                self.settings.update(await self._body(request))
            except ValueError as exc:
                raise Problem(400, "bad_request", str(exc)) from exc
        current = self.settings.get()
        return JSONResponse(
            {
                "apply_policy_automatically": current.apply_policy_automatically,
                "time_zone": current.time_zone,
            }
        )

    # -- coding agent

    def coding(self, request: Request) -> Response:
        params = request.query_params
        try:
            after = int(params.get("after", "0"))
            wait = max(0.0, min(float(params.get("wait", "0")), 30.0))
        except ValueError as exc:
            raise Problem(400, "bad_request", "after and wait must be numbers.") from exc
        page = self.gateway.coding_events(after=after, wait=wait)
        events = [
            {
                "seq": event.seq,
                "time": event.time.isoformat(),
                "request_id": event.data.get("request_id"),
                "kind": event.kind,
                "text": event.text,
            }
            for event in page.events
        ]
        return JSONResponse(
            {
                "events": events,
                "last_seq": page.last_seq,
                "requests": self._refresh_change_requests(),
            }
        )

    async def coding_request(self, request: Request) -> Response:
        body = await self._body(request)
        kind, text = body.get("kind"), body.get("text")
        if kind not in ("feature", "reply") or not isinstance(text, str) or not text.strip():
            raise Problem(400, "bad_request", "kind must be feature or reply, with a text.")
        submitted = self.gateway.submit_change_request(kind, text.strip())
        self.chats.record_change_request(submitted.id, kind, text.strip(), submitted.state)
        return JSONResponse({"id": submitted.id, "state": submitted.state}, status_code=202)


class _HeadersMiddleware:
    """Adds headers that apply to every response."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                names = {name.lower() for name, _ in headers}
                headers.append((b"x-content-type-options", b"nosniff"))
                if b"cache-control" not in names:
                    # The app changes whenever the coding agent updates it.
                    headers.append((b"cache-control", b"no-cache"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


KEEP_ALIVE_SECONDS = 300
"""How long the server keeps a connection on which nothing is asked.

Every request reaches the app through the gateway's relay, which keeps connections for reuse
and gives up an unused one after 90 seconds. The app must not close a connection before the
relay does: a request that the relay sends at the moment the app closes the connection is
lost, and the interface shows the relay's error ("the request to the upstream server failed").
With the server's usual 5 seconds that happened now and then, because the interface asks for
the status every 5 seconds.
"""


SHUTDOWN_SECONDS = 2
"""How long the server waits, when it is told to stop, for requests that are under way.

An open page always has one request under way that waits for news of the coding agent, for
up to 25 seconds; without a limit the server would wait as long before it stops.
"""


def main() -> None:
    """Run the app as it runs inside the email sandbox."""
    import uvicorn

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # Request lines contain message identifiers, which name folders: keep them out of the log.
    app = App()
    app.start()
    with contextlib.suppress(KeyboardInterrupt):
        uvicorn.run(
            app.asgi,
            host="0.0.0.0",  # noqa: S104
            port=8080,
            access_log=False,
            log_level="warning",
            timeout_keep_alive=KEEP_ALIVE_SECONDS,
            timeout_graceful_shutdown=SHUTDOWN_SECONDS,
        )
    app.close()


__all__ = ["App", "Problem", "main"]
