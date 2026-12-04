// The coding agent: the "App changes" view (requests to the agent and what the agent says),
// and what became of each request, for the chat, where most requests are made.
//
// The agent's output comes from a sandbox with internet access. It is shown as plain text only:
// no Markdown, no links, nothing interpreted.
//
// The agent is followed all the time, not only while its view is shown: a request is approved
// in a window outside this page, and whoever made it in the chat is looking at the chat when
// the answer comes.

import { api } from "./api.js";
import { byId, clear, el } from "./dom.js";
import { formatTime } from "./format.js";
import { attempt, changeRequestView } from "./shared.js";

const LONG_POLL_SECONDS = 25;

let lastSeq = 0;
let lastKind = null;
let polling = null; // AbortController of the running long poll
// Request id -> its state ("pending", "approved", ...), as far as the backend has said.
const states = new Map();
// Request id -> its text as the user sent it, for those that they changed before approving.
const sent = new Map();
// Request id -> what the agent has made of it so far (see `outcomeOf`).
const outcomes = new Map();
const listeners = new Set();

/** Has `listener` called whenever something about a request or from the agent is new. */
export function onCodingNews(listener) {
  listeners.add(listener);
}

/** The state of a request, or undefined if the backend has not mentioned it (yet). */
export function stateOf(id) {
  return states.get(id);
}

/**
 * The text of a request as it was sent, if the user changed it in the window that asked for
 * their approval; otherwise undefined, and what the app submitted is what was sent.
 */
export function sentTextOf(id) {
  return sent.get(id);
}

function noteRequest(request) {
  states.set(request.id, request.state);
  if (request.edited === true && typeof request.text === "string") sent.set(request.id, request.text);
}

/**
 * What the coding agent has made of a request: `{ finished, latest, question, answer, result }`,
 * or null if it has said nothing about it. `latest` is the last thing it said or did while
 * working, `question` what it asks, `answer` what it said at the end, and `result` what became
 * of the app afterwards (updated, or not). All of it is untrusted text.
 */
export function outcomeOf(id) {
  return outcomes.get(id) || null;
}

function note(event) {
  if (typeof event.request_id !== "string") return;
  const text = typeof event.text === "string" ? event.text : "";
  const outcome = outcomes.get(event.request_id)
    || { finished: false, latest: "", question: null, answer: null, result: null };
  if (event.kind === "done") {
    outcome.finished = true;
    outcome.answer = text;
    outcome.question = null;
  } else if (outcome.finished) {
    // After the end comes what happened to the app.
    if (event.kind === "status") outcome.result = text;
  } else if (event.kind === "question") {
    outcome.question = text;
  } else {
    outcome.latest = text;
    outcome.question = null;
  }
  outcomes.set(event.request_id, outcome);
}

function renderRequests(requests) {
  const list = clear(byId("coding-requests"));
  // Newest first.
  for (const request of [...(requests || [])].reverse()) {
    list.append(el("li", {}, changeRequestView(request)));
  }
  if ((requests || []).length === 0) {
    list.append(el("li", { class: "hint", text: "No requests yet." }));
  }
}

function appendEvent(event) {
  const output = byId("coding-output");
  byId("coding-empty")?.remove();
  const stick = output.scrollHeight - output.scrollTop - output.clientHeight < 80;
  const kind = ["text", "status", "question", "done"].includes(event.kind) ? event.kind : "text";
  const node = el("div", { class: `coding-event coding-kind-${kind}`, dataset: { seq: event.seq } });
  if (kind === "question") {
    node.append(el("div", { class: "coding-label", text: "The coding agent asks:" }));
  }
  if (kind === "done") {
    node.append(el("div", { class: "coding-label", text: `Finished · ${formatTime(event.time)}` }));
  }
  if (event.text) node.append(el("pre", { class: "coding-text", text: event.text }));
  output.append(node);
  if (stick) output.scrollTop = output.scrollHeight;
}

function updateForm() {
  const replying = lastKind === "question";
  byId("coding-label").textContent = replying
    ? "Reply to the coding agent"
    : "Ask for a change to the app";
  byId("coding-form").dataset.kind = replying ? "reply" : "feature";
}

function apply(result) {
  for (const event of result.events || []) {
    if (typeof event.seq === "number" && event.seq <= lastSeq) continue;
    appendEvent(event);
    note(event);
    lastKind = event.kind;
    if (typeof event.seq === "number") lastSeq = event.seq;
  }
  if (typeof result.last_seq === "number" && result.last_seq > lastSeq) lastSeq = result.last_seq;
  for (const request of result.requests || []) noteRequest(request);
  renderRequests(result.requests);
  updateForm();
  for (const listener of listeners) listener();
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function pollLoop(controller) {
  let wait = 0; // the first request returns at once, later ones wait for news
  while (!controller.signal.aborted) {
    const started = Date.now();
    try {
      apply(await api.coding(lastSeq, wait, controller.signal));
      wait = LONG_POLL_SECONDS;
      // A backend that answers early instead of waiting must not be asked in a tight loop.
      if (Date.now() - started < 1000) await sleep(1000);
    } catch (error) {
      if (error.name === "AbortError") return;
      await sleep(3000);
    }
  }
}

/** Asks for the news now instead of at the end of the request that is waiting for some. */
function refreshCoding() {
  polling?.abort();
  polling = new AbortController();
  pollLoop(polling);
}

/**
 * Takes note of the states of requests (`[{ id, state }]`) that the status reports. The
 * request for the agent's output waits until the agent says something, which it never does
 * about a request that was rejected, and not at once about one that was approved.
 */
export function noteRequestStates(requests) {
  let news = false;
  for (const request of requests || []) {
    if (states.get(request.id) !== request.state) news = true;
    noteRequest(request);
  }
  // The list of requests in the view comes with the agent's output.
  if (news) refreshCoding();
  for (const listener of news ? listeners : []) listener();
}

export function initCoding() {
  const form = byId("coding-form");
  const input = byId("coding-text");
  byId("coding-output").append(
    el("p", { class: "hint", id: "coding-empty", text: "Nothing from the coding agent yet." }));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (!text) return;
    const button = byId("coding-send");
    button.disabled = true;
    const ok = await attempt(() => api.codingRequest(form.dataset.kind || "feature", text));
    button.disabled = false;
    if (ok) {
      input.value = "";
      await attempt(async () => apply(await api.coding(lastSeq, 0)));
    }
  });
  updateForm();
  refreshCoding();
}
