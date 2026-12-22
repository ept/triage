// The activity view: everything that was changed in the user's mailboxes, with undo, and
// above it what is still to come: things that the assistant has arranged to do to a message
// once something has happened.

import { api } from "./api.js";
import { byId, clear, el } from "./dom.js";
import { formatTime } from "./format.js";
import { wrapperOpensWindows } from "./links.js";
import { messageCard, openActivityMessage, openMessage } from "./message.js";
import { attempt } from "./shared.js";

/** What the list of an operation's messages says about those that could not be found. */
function missingText(missing, shown) {
  if (shown === 0 && missing === 1) {
    return "The message is no longer where this left it: it was moved or deleted since, " +
      "outside this app.";
  }
  const which = shown === 0 ? "These messages are" : `${missing} more ${missing === 1 ? "is" : "are"}`;
  return `${which} no longer where this left them: moved or deleted since, outside this app.`;
}

/**
 * Which message an operation was about, in a line: who it is from and what it is called.
 * Of several messages, the first, and how many more there are.
 */
function aboutLine(entry) {
  const about = entry.about;
  if (!about) return null;
  const more = (entry.messages || 1) - 1;
  return el("div", { class: "entry-about" },
    about.from ? el("span", { class: "entry-from", text: about.from }) : null,
    about.from ? " · " : null,
    el("span", { text: about.subject || "(no subject)" }),
    more > 0 ? el("span", { class: "hint", text: ` and ${more} more` }) : null);
}

/**
 * The control that shows the messages an operation was about, where they are now, and the
 * place for them. They are asked for when the user wants to see them, every time: a message
 * may have been moved on in between.
 *
 * Where the wrapper app opens windows, a single message is shown in a window of its own at
 * once, and has no place in the list. Several messages are listed, and each opens in a window.
 */
function affectedMessages(entry) {
  const count = entry.messages || 0;
  if (!(count > 0)) return [null, null];
  if (entry.note != null) {
    // A note of the app's own, about one message that it names: shown where a message is
    // shown, in a window of its own or at the side.
    if (typeof entry.key !== "string") return [null, null];
    const show = el("button", {
      type: "button",
      class: "link-button entry-show",
      text: "Show the message",
      on: { click: () => openMessage(entry.key) },
    });
    return [show, null];
  }
  const what = entry.op === "draft" ? "the draft" : count === 1 ? "the message" : `the ${count} messages`;
  if (count === 1 && wrapperOpensWindows()) {
    const show = el("button", {
      type: "button",
      class: "link-button entry-show",
      text: `Show ${what}`,
      on: { click: () => openActivityMessage(entry.seq) },
    });
    return [show, null];
  }
  const list = el("div", { class: "entry-messages card-list", hidden: true });
  const toggle = el("button", {
    type: "button",
    class: "link-button entry-show",
    text: `Show ${what}`,
    "aria-expanded": "false",
    on: {
      click: async () => {
        if (!list.hidden) {
          list.hidden = true;
          clear(list);
          toggle.textContent = `Show ${what}`;
          toggle.setAttribute("aria-expanded", "false");
          return;
        }
        toggle.disabled = true;
        await attempt(async () => {
          const { messages, missing } = await api.activityMessages(entry.seq);
          clear(list);
          for (const card of messages || []) list.append(messageCard(card));
          if (missing > 0) {
            list.append(el("p", { class: "hint", text: missingText(missing, (messages || []).length) }));
          }
          list.hidden = false;
          toggle.textContent = `Hide ${what}`;
          toggle.setAttribute("aria-expanded", "true");
        });
        toggle.disabled = false;
      },
    },
  });
  return [toggle, list];
}

function entryView(entry) {
  const [toggle, messages] = affectedMessages(entry);
  const actions = el("span", { class: "entry-actions" });
  if (entry.undone) {
    actions.append(el("span", { class: "state state-rejected", text: "undone" }));
  } else if (entry.undoable) {
    const button = el("button", {
      type: "button",
      class: "small",
      text: "Undo",
      "aria-label": `Undo: ${entry.summary || entry.op}`,
      on: {
        click: async () => {
          button.disabled = true;
          const ok = await attempt(() => api.undo(entry.seq));
          if (ok) await loadActivity();
          else button.disabled = false;
        },
      },
    });
    actions.append(button);
  }
  // What went wrong when the policy was applied to a message is a note of the app's, not an
  // operation on a mailbox: it has no number of its own.
  const dataset = entry.note != null ? { note: entry.note } : { seq: entry.seq };
  return el("li", { class: `entry${entry.error ? " has-error" : ""}`, dataset },
    el("div", { class: "entry-main" },
      el("span", { class: "entry-summary", text: entry.summary || entry.op || "" }),
      actions),
    aboutLine(entry),
    el("div", { class: "hint entry-meta" },
      [formatTime(entry.time), entry.account].filter(Boolean).join(" · "),
      toggle ? " · " : null,
      toggle),
    entry.error ? el("div", { class: "error-text", text: `Failed: ${entry.error}` }) : null,
    messages);
}

const ORIGINS = {
  policy: "from your policy",
  chat: "asked for in a conversation",
};

function arrangedView(arrangement) {
  const cancel = el("button", {
    type: "button",
    class: "small",
    text: "Cancel",
    "aria-label": `Cancel: ${arrangement.text || ""}`,
    on: {
      click: async () => {
        cancel.disabled = true;
        const ok = await attempt(() => api.cancelArrangement(arrangement.id));
        if (ok) await loadArrangements();
        else cancel.disabled = false;
      },
    },
  });
  const meta = [
    formatTime(arrangement.time),
    Object.hasOwn(ORIGINS, arrangement.origin) ? ORIGINS[arrangement.origin] : null,
    arrangement.paused ? "waits while the policy is not applied automatically" : null,
  ];
  return el("li", { class: "entry", dataset: { arrangement: arrangement.id } },
    el("div", { class: "entry-main" },
      el("span", { class: "entry-summary", text: arrangement.text || "" }),
      el("span", { class: "entry-actions" },
        arrangement.paused ? el("span", { class: "state state-pending", text: "paused" }) : null,
        cancel)),
    el("div", { class: "hint entry-meta", text: meta.filter(Boolean).join(" · ") }),
    arrangement.message
      ? el("div", { class: "entry-messages card-list" }, messageCard(arrangement.message))
      : el("p", { class: "hint", text: `${arrangement.subject || "The message"}: no longer where it was.` }));
}

async function loadArrangements() {
  await attempt(async () => {
    const { arrangements } = await api.arrangements();
    const list = clear(byId("arranged-list"));
    for (const arrangement of arrangements || []) list.append(arrangedView(arrangement));
    byId("arranged").hidden = (arrangements || []).length === 0;
  });
}

// How often the list is asked again for the messages that it could not name at first.
const FILL_ROUNDS = 30;
let filling = 0; // counts the loads, so that an older one stops filling in

/**
 * Adds the lines that say which message an entry was about, for entries that have none yet.
 * Messages that this computer no longer has are fetched from the mail server a few at a
 * time, so the list is asked again until it has them, without being drawn anew: what the
 * user has opened in it stays open.
 */
async function fillIn(load, round) {
  if (load !== filling || round > FILL_ROUNDS || byId("view-activity").hidden) return;
  let more = false;
  try {
    const result = await api.activity(0);
    if (load !== filling) return;
    more = result.more === true;
    for (const entry of result.entries || []) {
      if (!entry.about || entry.note != null) continue;
      const item = byId("activity-list").querySelector(`.entry[data-seq="${Number(entry.seq)}"]`);
      if (item && !item.querySelector(".entry-about")) {
        item.querySelector(".entry-main").after(aboutLine(entry));
      }
    }
  } catch {
    return; // the list is as good as it was; the next load tries again
  }
  if (more) setTimeout(() => fillIn(load, round + 1), 400);
}

export async function loadActivity() {
  await loadArrangements();
  const load = ++filling;
  await attempt(async () => {
    const { entries, more } = await api.activity(0);
    const list = clear(byId("activity-list"));
    // Newest first.
    for (const entry of [...(entries || [])].reverse()) list.append(entryView(entry));
    if ((entries || []).length === 0) {
      list.append(el("li", { class: "hint", text: "Nothing has been changed yet." }));
    }
    if (more === true) setTimeout(() => fillIn(load, 1), 400);
  });
}

export function initActivity() {
  byId("activity-refresh").addEventListener("click", loadActivity);
}
