// The status area in the sidebar, notices, and the badges on the navigation.

import { api } from "./api.js";
import { noteRequestStates } from "./coding.js";
import { byId, clear, el } from "./dom.js";
import { formatTime } from "./format.js";
import { attempt } from "./shared.js";

const IDLE_INTERVAL = 5000;
const SYNCING_INTERVAL = 1000;
// While the local model is going through mail that it has not read yet, or applying the
// policy. A message takes it several seconds at least.
const READING_INTERVAL = 2000;
// While the local model is not there (loading, or not reachable yet), so that it is seen to
// be ready soon after it is.
const WAITING_INTERVAL = 2000;
// A single request for the status can fail for reasons that are over a moment later (the
// relay in front of the app lost a connection, the app is being restarted after an update).
// What is shown stays as it is, and the request is repeated after this long; only when that
// fails too is the failure shown in place of the status.
const RETRY_INTERVAL = 1000;

// A routine check for new mail comes every few minutes, takes a second or two, and mostly
// finds nothing. Nothing is shown of one unless it takes longer than this, the user asked for
// it, or no check has finished yet; the status just says when mail was last checked.
const QUIET_CHECK = 4000;
// After the user asked for a check, the next one is shown from its start; it may begin a
// moment after the request, so the request is remembered for this long.
const ASKED_FOR = 10000;

// What the last check that has finished reported.
let lastIdleSync = null;
// When this page first saw the check that is running now.
let runningSince = null;
// When the user last asked for a check.
let askedAt = null;

// Notices the user has dismissed, by time and text.
const dismissed = new Set();
let timer = null;
// How many requests for the status have failed in a row.
let failures = 0;

/** What to show of the mail check: the one that is running, or still the last one. */
function shownSync(sync, now = Date.now()) {
  if (sync?.state !== "running") {
    if (runningSince !== null) askedAt = null;
    runningSince = null;
    lastIdleSync = sync || null;
    return sync;
  }
  runningSince ??= now;
  const asked = askedAt !== null && now - askedAt < ASKED_FOR;
  const quiet = Boolean(lastIdleSync?.finished) && !asked && now - runningSince < QUIET_CHECK;
  return quiet ? lastIdleSync : sync;
}

function accountsView(status, sync) {
  const list = el("ul", { class: "plain-list accounts" });
  for (const account of status.accounts || []) {
    const inbox = (status.counts || []).find(
      (c) => c.account === account.id && String(c.folder).toUpperCase() === "INBOX");
    const failure = (sync?.accounts || []).find((a) => a.account === account.id)?.error;
    list.append(el("li", { class: "account" },
      el("div", { class: "account-address", text: account.address || account.id }),
      inbox
        ? el("div", { class: "hint", text: `Inbox: ${inbox.total} messages, ${inbox.unread} unread` })
        : null,
      failure ? el("div", { class: "error-text", text: failure }) : null));
  }
  if ((status.accounts || []).length === 0) {
    list.append(el("li", { class: "hint", text: "No mail accounts are set up." }));
  }
  return list;
}

function syncView(sync) {
  const view = el("div", { class: "sync" });
  if (!sync) return view;
  if (sync.state === "running") {
    const total = sync.messages_total || 0;
    const done = Math.min(sync.messages_done || 0, total);
    view.append(
      el("div", { class: "hint", text: total ? `Fetching mail: ${done} of ${total}` : "Checking for mail…" }));
    // A bar only when there is something to measure. One without a value would be drawn by
    // the browser as a moving stripe, which is a lot of motion for "nothing new yet".
    if (total) {
      view.append(el("progress", {
        id: "sync-progress", max: total, value: done, "aria-label": "Mail download progress",
      }));
      const active = [];
      for (const account of sync.accounts || []) {
        for (const folder of account.folders || []) {
          if (folder.state === "fetching") active.push(folder.folder);
        }
      }
      if (active.length) view.append(el("div", { class: "hint", text: active.slice(0, 3).join(", ") }));
    }
  } else if (sync.finished) {
    view.append(el("div", { class: "hint", text: `Mail checked ${formatTime(sync.finished)}` }));
  } else {
    view.append(el("div", { class: "hint", text: "Mail has not been fetched yet." }));
  }
  for (const error of (sync.errors || []).slice(0, 5)) {
    view.append(el("div", { class: "error-text", text: error }));
  }
  return view;
}

function llmView(llm) {
  if (llm?.available) {
    return el("div", { class: "llm ok" },
      el("span", { class: "dot ok", "aria-hidden": "true" }),
      el("span", { text: `Local model ready${llm.model ? `: ${llm.model}` : ""}` }));
  }
  // Its server has been started and is reading the model into memory: not a failure.
  if (llm?.loading) {
    return el("div", { class: "llm loading" },
      el("span", { class: "dot wait", "aria-hidden": "true" }),
      el("span", { text: "Local model loading…" }));
  }
  return el("div", { class: "llm" },
    el("span", { class: "dot bad", "aria-hidden": "true" }),
    el("span", { text: "Local model not available" }),
    llm?.error ? el("div", { class: "error-text", text: llm.error }) : null);
}

const WAITING_FOR = {
  model: "Waiting for the local model",
  assistant: "Waiting until the assistant is free",
};

// The two things that the local model does with mail by itself, each counted on its own.
// It describes every message once, for the search and the summaries ("reading"). And the
// policy is applied to each message that has newly arrived, if the user has switched that
// on, and to each message of the inbox after "Apply to the inbox now" ("policy").
const WORK = {
  reading: {
    many: "Reading mail",
    one: "Reading a new message…",
    waiting: "A new message to read",
    label: "Progress of the local model reading mail",
  },
  policy: {
    many: "Applying your policy",
    one: "Applying your policy to a message…",
    waiting: "A message to apply your policy to",
    label: "Progress of applying your policy",
  },
};

/** How far one of these has got: a line, a bar if there is something to measure. */
function workView(kind, work) {
  const view = el("div", { class: `work work-${kind}` });
  const total = Math.max(Number(work?.total) || 0, 0);
  if (total === 0) return view;
  const done = Math.min(Math.max(Number(work.done) || 0, 0), total);
  const texts = WORK[kind];
  const waiting = Object.hasOwn(WAITING_FOR, work.waiting) ? WAITING_FOR[work.waiting] : null;
  if (total === 1) {
    // Nothing to measure: say what is being done to the one message.
    view.append(el("div", { class: "hint", text: waiting ? texts.waiting : texts.one }));
  } else {
    view.append(
      el("div", { class: "hint", text: `${texts.many}: ${done} of ${total}` }),
      el("progress", {
        id: `${kind}-progress`,
        max: total,
        value: done,
        "aria-label": texts.label,
      }));
  }
  if (waiting) view.append(el("div", { class: "hint", text: waiting }));
  return view;
}

function renderNotices(notices) {
  const container = clear(byId("notices"));
  for (const notice of notices || []) {
    const id = `${notice.time}|${notice.text}`;
    if (dismissed.has(id)) continue;
    container.append(el("div", { class: `notice notice-${notice.kind === "deletion_rate" ? "warning" : "info"}` },
      el("span", { class: "notice-text", text: notice.text || "" }),
      el("span", { class: "hint", text: formatTime(notice.time) }),
      el("button", {
        type: "button",
        class: "small",
        text: "Dismiss",
        on: {
          click: () => {
            dismissed.add(id);
            renderNotices(notices);
          },
        },
      })));
  }
}

function setBadge(id, count) {
  const badge = byId(id);
  badge.hidden = !(count > 0);
  badge.textContent = count > 0 ? String(count) : "";
  if (count > 0) badge.setAttribute("aria-label", `${count} waiting`);
}

function render(status) {
  // A request is decided in the window outside this page. The views that show requests hear
  // of it here, and not only when the coding agent next says something.
  noteRequestStates(status.change_requests);
  const sync = shownSync(status.sync);
  clear(byId("status-body")).append(
    accountsView(status, sync),
    syncView(sync),
    llmView(status.llm),
    workView("policy", status.policy),
    workView("reading", status.reading));
  byId("sync-now").disabled = sync?.state === "running";
  renderNotices(status.notices);
  setBadge("badge-coding", status.pending_change_requests);
  setBadge("badge-policy", status.pending_policy_proposals);
}

async function poll() {
  let interval = IDLE_INTERVAL;
  try {
    const status = await api.status();
    failures = 0;
    render(status);
    if (status.sync?.state === "running") interval = SYNCING_INTERVAL;
    else if (status.llm && !status.llm.available) interval = WAITING_INTERVAL;
    else if (status.reading?.total > 0 || status.policy?.total > 0) interval = READING_INTERVAL;
  } catch (error) {
    failures += 1;
    // A session that has ended does not come back by asking again.
    if (failures === 1 && error.code !== "session_ended") {
      interval = RETRY_INTERVAL;
    } else {
      clear(byId("status-body")).append(el("div", { class: "error-text", text: error.message }));
    }
  }
  timer = setTimeout(poll, interval);
}

export function refreshStatus() {
  clearTimeout(timer);
  return poll();
}

export function initStatus() {
  byId("sync-now").addEventListener("click", async () => {
    askedAt = Date.now();
    await attempt(() => api.sync());
    refreshStatus();
  });
  poll();
}
