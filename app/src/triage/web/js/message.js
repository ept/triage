// Message cards and the message viewer.
//
// A message is shown in a window of its own where the wrapper app opens such windows: the
// page `message.html` (see `window.js`), which the wrapper loads in a window that is confined
// like the main one. Elsewhere (an ordinary browser, an older wrapper) it is shown in the
// viewer at the side of the page.

import { api } from "./api.js";
import { byId, clear, el } from "./dom.js";
import { formatAddresses, formatSize, formatTime, shortSender } from "./format.js";
import { linkify, wrapperOpensLinks, wrapperOpensWindows } from "./links.js";
import { showError } from "./shared.js";

// Prepended to an email's HTML before it is put into its frame. The HTML has been sanitised by
// the backend, and the frame cannot run scripts; this policy is a third line of defence, which
// stops the frame from loading anything at all except images that are embedded in the message.
const FRAME_POLICY =
  '<!doctype html><meta charset="utf-8">' +
  '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; ' +
  "img-src data:; style-src 'unsafe-inline'\">" +
  '<meta name="referrer" content="no-referrer">';
// In an ordinary browser, links cannot be clicked: following one would only replace the message
// with a page that the frame is not allowed to show.
const LINKS_DEAD = "<style>a, area { pointer-events: none !important; }</style>";
// In the wrapper app, the links that the sanitiser has marked to open in a new window can be
// clicked. The frame is allowed to ask for a window (and nothing else); the wrapper never opens
// one, but asks the user whether to open the address in their browser (see `links.js`).
const LINKS_ASK =
  '<style>a:not([target="_blank"]), area { pointer-events: none !important; }</style>';

/** A compact summary of a message; pressing it shows the message. */
export function messageCard(card) {
  const markers = el("span", { class: "markers" });
  if (card.unread) markers.append(el("span", { class: "marker unread", title: "Unread", text: "●" }));
  if (card.flagged) markers.append(el("span", { class: "marker flagged", title: "Flagged", text: "⚑" }));
  if (card.has_attachments) {
    markers.append(el("span", { class: "marker attachment", title: "Has attachments", text: "attachment" }));
  }
  return el(
    "button",
    {
      type: "button",
      class: `message-card${card.unread ? " is-unread" : ""}`,
      dataset: { key: card.key, handle: card.handle || "" },
      on: { click: () => openMessage(card.key) },
    },
    el("span", { class: "card-line" },
      card.handle ? el("span", { class: "card-handle", text: card.handle }) : null,
      el("span", { class: "card-sender", text: shortSender(card.from) }),
      markers,
      el("span", { class: "card-date", text: formatTime(card.date) })),
    el("span", { class: "card-subject", text: card.subject || "(no subject)" }),
    el("span", { class: "card-preview", text: card.preview || "" }),
    el("span", { class: "card-folder", text: [card.account, card.folder].filter(Boolean).join(" · ") }),
  );
}

export function closeViewer() {
  const viewer = byId("viewer");
  viewer.hidden = true;
  clear(viewer);
  document.body.classList.remove("viewer-open");
}

function metaRow(label, value) {
  if (!value) return null;
  return el("div", { class: "meta-row" },
    el("span", { class: "meta-label", text: label }),
    el("span", { class: "meta-value", text: value }));
}

/**
 * Text of an email. In the wrapper app, the web addresses in it are links (which the wrapper
 * asks about before it opens them); elsewhere it is all text.
 */
function messageText(text) {
  if (!wrapperOpensLinks()) return el("div", { class: "message-text", text });
  return el("div", { class: "message-text" }, linkify(text).map((part) =>
    part.type === "link"
      ? el("a", { href: part.url, target: "_blank", rel: "noopener noreferrer", text: part.url })
      : part.text));
}

function collapsed(label, text) {
  if (!text || !text.trim()) return null;
  return el("details", { class: "collapsed" },
    el("summary", { text: label }),
    messageText(text));
}

function textView(message) {
  const text = message.text || {};
  return el(
    "div",
    { class: "message-body", dataset: { view: "text" } },
    messageText(text.body || "(This message has no text.)"),
    collapsed("Show signature", text.signature),
    collapsed("Show quoted text", text.quoted),
  );
}

/**
 * The HTML view. The message's HTML is only ever displayed inside a sandboxed frame: no
 * scripts, no access to this page, no navigation of this page; and no pop-ups, except in the
 * wrapper app, where asking for one is how a link gets opened (see `links.js`). It is fetched by
 * this page and handed to the frame as `srcdoc`, because the policy that the gateway attaches
 * to every response forbids framing a response directly.
 */
function htmlView(message) {
  const container = el("div", { class: "message-body", dataset: { view: "html" } });
  if (message.blocked_remote_content > 0) {
    const count = message.blocked_remote_content;
    container.append(el("p", {
      class: "blocked-note",
      text: `${count} remote image${count === 1 ? " was" : "s were"} blocked.`,
    }));
  }
  const asks = wrapperOpensLinks();
  const frame = el("iframe", {
    class: "message-frame",
    sandbox: asks ? "allow-popups" : true,
    title: "Message content",
    referrerpolicy: "no-referrer",
  });
  container.append(frame);
  api.messageHtml(message.key).then(
    (html) => {
      frame.srcdoc = FRAME_POLICY + (asks ? LINKS_ASK : LINKS_DEAD) + html;
    },
    (error) => {
      frame.replaceWith(el("p", { class: "error-text", text: error.message }));
    },
  );
  return container;
}

function analysisView(analysis) {
  if (!analysis) return null;
  const facts = [];
  if (analysis.category) facts.push(String(analysis.category));
  if (analysis.needs_reply) facts.push("needs a reply");
  if (analysis.urgency && analysis.urgency !== "normal") facts.push(`${analysis.urgency} urgency`);
  if (analysis.deadline) facts.push(`deadline ${analysis.deadline}`);
  return el("div", { class: "analysis" },
    el("div", { class: "analysis-title", text: "Summary by the local model" }),
    analysis.summary ? el("p", { text: String(analysis.summary) }) : null,
    facts.length ? el("p", { class: "hint", text: facts.join(" · ") }) : null);
}

/**
 * The files of a message. A file itself never comes to this page: what it says is read in
 * the email sandbox, and arrives here as text, which is shown as text.
 */
function attachmentsView(key, attachments) {
  if (!attachments || attachments.length === 0) return null;
  const list = el("ul", { class: "plain-list attachments" });
  for (const attachment of attachments) {
    const item = el("li", {},
      el("span", { class: "attachment-name", text: attachment.filename || "(unnamed)" }),
      el("span", { class: "hint", text: ` ${attachment.content_type || ""} ${formatSize(attachment.size)}` }));
    if (attachment.readable) item.append(" ", attachmentText(key, attachment, item));
    list.append(item);
  }
  return list;
}

/** The button that shows what a file says, below the file's line, and hides it again. */
function attachmentText(key, attachment, item) {
  const button = el("button", { type: "button", class: "link-button attachment-show", text: "Show text" });
  let shown = null;
  button.addEventListener("click", async () => {
    if (shown) {
      shown.remove();
      shown = null;
      button.textContent = "Show text";
      return;
    }
    shown = el("div", { class: "attachment-text" }, el("p", { class: "hint", text: "Reading the file ..." }));
    item.append(shown);
    button.textContent = "Hide text";
    const box = shown;
    let content;
    try {
      const read = await api.attachmentText(key, attachment.number);
      content = read.ok
        ? [read.note ? el("p", { class: "hint", text: `Note: ${read.note}.` }) : null,
           el("pre", { class: "attachment-text-body", text: read.text })]
        : [el("p", { class: "hint", text: `This file could not be read: ${read.note}.` })];
    } catch (error) {
      content = [el("p", { class: "hint", text: `This file could not be read: ${error.message}` })];
    }
    clear(box).append(...content.filter(Boolean));
  });
  return button;
}

/**
 * Fills the viewer with a message. `close` is what the button "Close" does; in a window of
 * its own the message has no such button, since the window has one.
 */
export function render(message, close) {
  const viewer = clear(byId("viewer"));
  const body = el("div", { class: "viewer-body" });
  const show = (view) => {
    body.replaceChildren(view === "html" ? htmlView(message) : textView(message));
    for (const button of toggle.querySelectorAll("button")) {
      button.setAttribute("aria-pressed", String(button.dataset.view === view));
    }
  };
  const toggle = el("div", { class: "view-toggle", role: "group", "aria-label": "View" });
  if (message.has_html) {
    toggle.append(
      el("button", { type: "button", class: "small", dataset: { view: "text" }, text: "Plain text",
        on: { click: () => show("text") } }),
      el("button", { type: "button", class: "small", dataset: { view: "html" }, text: "Formatted",
        on: { click: () => show("html") } }),
    );
  }
  // analysisView and attachmentsView return null when there is nothing to show, and
  // Node.append would turn null into the text "null".
  const parts = [
    el("div", { class: "viewer-head" },
      el("h2", { class: "viewer-subject", text: message.subject || "(no subject)" }),
      close
        ? el("button", { type: "button", class: "small", id: "viewer-close", text: "Close",
            "aria-label": "Close message", on: { click: close } })
        : null),
    el("div", { class: "meta" },
      metaRow("From", formatAddresses(message.from)),
      metaRow("To", formatAddresses(message.to)),
      metaRow("Cc", formatAddresses(message.cc)),
      metaRow("Date", formatTime(message.date)),
      metaRow("Folder", [message.account, message.folder].filter(Boolean).join(" · "))),
    analysisView(message.analysis),
    attachmentsView(message.key, message.attachments),
    toggle,
    body,
  ];
  viewer.append(...parts.filter((part) => part !== null && part !== undefined));
  // Plain text is the default; the formatted view is the user's choice.
  show("text");
}

/**
 * Asks for a window on the page that shows one message, `message.html`, with `fragment`
 * saying which. The request is a link that asks for a new window and is followed at once:
 * the wrapper answers that with a window of its own. (Nothing waits for an answer here: the
 * page gets no window from its web view, and is not told what the wrapper did.)
 */
function openWindow(fragment) {
  const link = el("a", { href: `message.html#${fragment}`, target: "_blank", rel: "noopener" });
  document.body.append(link);
  link.click();
  link.remove();
}

/** What `message.html` is asked for: a message by its key, or the message of an operation. */
export const windowFragment = {
  message: (key) => `message/${encodeURIComponent(key)}`,
  activity: (seq) => `activity/${encodeURIComponent(seq)}`,
};

/** Shows a message: in a window of its own where the wrapper opens one, else in the viewer. */
export async function openMessage(key) {
  if (wrapperOpensWindows()) {
    openWindow(windowFragment.message(key));
    return;
  }
  const viewer = byId("viewer");
  viewer.hidden = false;
  document.body.classList.add("viewer-open");
  clear(viewer).append(el("p", { class: "hint", text: "Loading…" }));
  try {
    const message = await api.message(key);
    render(message, closeViewer);
    byId("viewer-close").focus();
  } catch (error) {
    closeViewer();
    showError(error);
  }
}

/**
 * Shows the one message that an operation in the Activity list was about, where it is now,
 * in a window of its own. Only where the wrapper opens such windows; the list itself shows
 * the messages elsewhere. Which message it is, is found out in the window: a window has to
 * be asked for at the moment of the click.
 */
export function openActivityMessage(seq) {
  openWindow(windowFragment.activity(seq));
}

document.addEventListener("keydown", (event) => {
  // Only the viewer inside the main page is closed this way: it is the one with the button.
  if (event.key === "Escape" && !byId("viewer").hidden && byId("viewer-close")) closeViewer();
});
