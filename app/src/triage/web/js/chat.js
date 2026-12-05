// The chat view: a conversation with the model that runs on this computer.

import { api } from "./api.js";
import { onCodingNews, outcomeOf, sentTextOf, stateOf } from "./coding.js";
import { byId, clear, el } from "./dom.js";
import { formatTime } from "./format.js";
import { renderMarkdown } from "./markdown.js";
import { messageCard, openMessage } from "./message.js";
import { attempt, changeRequestView, proposalView, showError } from "./shared.js";

let conversationId = null;
let busy = false;
// Message handle ("m3") -> card, for every message mentioned in this conversation.
const handles = new Map();
// Request id -> the request to the coding agent, for every one shown in this conversation.
const requests = new Map();
// How long after a request was made its silence is worth a line. The agent's output is kept
// only while everything runs: of an old request nothing may be known any more, and that is
// not the same as the agent not having said anything yet.
const AWAITED_FOR = 15 * 60 * 1000;
// Called when the conversation changes, so that the address bar and the sidebar can follow.
let onConversationChanged = () => {};

export function setConversationListener(listener) {
  onConversationChanged = listener;
}

export function currentConversation() {
  return conversationId;
}

const items = () => byId("chat-items");

function nearBottom() {
  const node = items();
  return node.scrollHeight - node.scrollTop - node.clientHeight < 120;
}

function scrollToBottom() {
  const node = items();
  node.scrollTop = node.scrollHeight;
}

function markdownOptions() {
  return { handles, onHandle: (card) => openMessage(card.key) };
}

// What the link to the message says, for the tools that do something to messages. The results
// of the other tools (a search, say) are lists to look through, not something that was done.
const ACTED_ON = {
  move_messages: "Show the message",
  flag_messages: "Show the message",
  mark_messages: "Show the message",
  draft_reply: "Show the message replied to",
};

/**
 * A link that opens a message in the viewer. The message may have been moved since (that is
 * often the very thing the line reports); the backend finds it where it is now.
 */
function messageLink(card, text) {
  return el("button", {
    type: "button",
    class: "link-button show-message",
    text,
    on: { click: () => openMessage(card.key) },
  });
}

/**
 * A request to the coding agent as it stands now: approved or not, and what the agent has
 * made of it. The conversation itself only knows how things stood when it was loaded.
 */
function requestCard(request) {
  const state = stateOf(request.id) ?? request.state;
  const awaited = Date.now() - new Date(request.time).getTime() < AWAITED_FOR;
  const outcome = outcomeOf(request.id) ?? (awaited ? null : undefined);
  // What was sent, if the user changed the text before they approved it.
  const sent = sentTextOf(request.id);
  const shown = sent === undefined ? request : { ...request, text: sent, edited: true };
  const card = changeRequestView({ ...shown, state }, outcome);
  card.dataset.shown = JSON.stringify([state, outcome, sent]);
  return card;
}

/** Brings the requests shown in the conversation up to date. */
function refreshRequests() {
  const stick = nearBottom();
  for (const card of items().querySelectorAll(".change-request")) {
    const request = requests.get(card.dataset.request);
    if (!request) continue;
    const current = requestCard(request);
    if (current.dataset.shown !== card.dataset.shown) card.replaceWith(current);
  }
  if (stick) scrollToBottom();
}

function cardList(cards) {
  const list = el("div", { class: "card-list" });
  for (const card of cards) list.append(messageCard(card));
  return list;
}

/** Builds the element for one item of the conversation. */
function renderItem(item) {
  for (const card of item.messages || []) {
    if (card.handle) handles.set(card.handle, card);
  }
  const cards = item.messages || [];
  const node = el("div", {
    class: `item item-${["user", "assistant", "tool", "notice"].includes(item.role) ? item.role : "notice"}`,
    dataset: { itemId: item.id ?? "" },
  });

  if (item.role === "user") {
    node.append(el("div", { class: "bubble", text: item.text || "" }));
  } else if (item.role === "assistant") {
    const bubble = el("div", { class: "bubble markdown" });
    bubble.append(renderMarkdown(item.text || "", markdownOptions()));
    node.append(bubble);
    if (cards.length) node.append(cardList(cards));
  } else if (item.role === "tool") {
    const tool = item.tool || {};
    const line = el("div", { class: `tool-line${tool.ok === false ? " failed" : ""}` },
      el("span", { class: "tool-mark", "aria-hidden": "true", text: tool.ok === false ? "✕" : "✓" }),
      el("span", { class: "tool-summary", text: tool.summary || tool.name || item.text || "" }),
      tool.ok === false ? el("span", { class: "tool-failed", text: " (failed)" }) : null);
    node.append(line);
    const label = Object.hasOwn(ACTED_ON, tool.name) ? ACTED_ON[tool.name] : null;
    if (label && cards.length === 1) {
      line.append(" · ", messageLink(cards[0], label));
    } else if (cards.length) {
      // Search results and the like stay out of the way until asked for.
      node.append(el("details", { class: "tool-cards" },
        el("summary", { text: `${cards.length} message${cards.length === 1 ? "" : "s"}` }),
        cardList(cards)));
    }
  } else {
    // A notice about a message (one that arrived, and that the policy was applied to).
    node.append(el("div", { class: "notice-line" },
      item.text || "",
      cards.length === 1 ? " · " : null,
      cards.length === 1 ? messageLink(cards[0], "Show the message") : null));
  }

  if (item.change_request) {
    const request = { ...item.change_request, time: item.time };
    requests.set(request.id, request);
    node.append(requestCard(request));
  }
  if (item.policy_proposal) node.append(proposalView(item.policy_proposal));
  if (item.time && item.role !== "tool" && item.role !== "notice") {
    node.append(el("div", { class: "item-time", text: formatTime(item.time) }));
  }
  return node;
}

function appendItem(item) {
  const stick = nearBottom();
  const existing = item.id === undefined || item.id === null
    ? null
    : [...items().children].find((node) => node.dataset.itemId === String(item.id));
  const node = renderItem(item);
  if (existing) existing.replaceWith(node);
  else items().append(node);
  if (stick) scrollToBottom();
}

function appendError(message) {
  items().append(el("div", { class: "item item-error", role: "alert" },
    el("div", { class: "notice-line error-text", text: message })));
  scrollToBottom();
}

function showEmpty() {
  clear(items()).append(el("div", { class: "empty", id: "chat-empty" },
    el("p", { text: "Ask a question about your email, for example:" }),
    el("ul", {},
      el("li", { text: "What do I need to reply to this week?" }),
      el("li", { text: "Summarise the unread messages in my inbox." }),
      el("li", { text: "Archive the newsletters from last month." }))));
}

/** Shows a conversation, or an empty one if `id` is null. */
export async function showConversation(id) {
  conversationId = id;
  handles.clear();
  requests.clear();
  if (id === null) {
    showEmpty();
    byId("chat-heading").textContent = "New conversation";
    return;
  }
  try {
    const conversation = await api.conversation(id);
    if (conversationId !== id) return; // the user moved on while it loaded
    byId("chat-heading").textContent = conversation.title || "Conversation";
    clear(items());
    for (const item of conversation.items || []) items().append(renderItem(item));
    if ((conversation.items || []).length === 0) showEmpty();
    scrollToBottom();
  } catch (error) {
    showError(error);
  }
}

function setBusy(value) {
  busy = value;
  // While the assistant works, the button stops it instead.
  const button = byId("composer-send");
  button.disabled = false;
  button.textContent = value ? "Stop" : "Send";
  button.classList.toggle("stop", value);
  items().setAttribute("aria-busy", String(value));
}

async function stop() {
  const button = byId("composer-send");
  button.disabled = true;
  button.textContent = "Stopping…";
  try {
    await api.stopAssistant();
  } catch (error) {
    if (busy) setBusy(true);
    showError(error);
  }
}

async function submit(text, { applyPolicy = false } = {}) {
  if (busy) return;
  setBusy(true);
  byId("chat-empty")?.remove();

  // Shown until the backend confirms the message as an item of the conversation.
  const pending = el("div", { class: "item item-user pending" }, el("div", { class: "bubble", text }));
  items().append(pending);
  scrollToBottom();

  // The assistant's reply while it is being written.
  let streaming = null;
  let streamed = "";
  const endStream = () => {
    streaming?.remove();
    streaming = null;
    streamed = "";
  };
  // One line that says how far a long job has got; each report replaces the last.
  let progress = null;
  const endProgress = () => {
    progress?.remove();
    progress = null;
  };

  try {
    if (conversationId === null) {
      const created = await api.newConversation();
      conversationId = created.id;
      byId("chat-heading").textContent = created.title || "Conversation";
      onConversationChanged(conversationId);
    }
    await api.sendMessage(conversationId, text, (event, data) => {
      if (event === "item") {
        if (data.role === "user") pending.remove();
        if (data.role === "assistant") endStream();
        endProgress();
        appendItem(data);
      } else if (event === "progress") {
        const stick = nearBottom();
        if (!progress) {
          progress = el("div", { class: "item item-progress", role: "status" });
          items().append(progress);
        }
        progress.textContent = typeof data.text === "string" ? data.text : "";
        if (stick) scrollToBottom();
      } else if (event === "delta") {
        const stick = nearBottom();
        if (!streaming) {
          streaming = el("div", { class: "item item-assistant streaming" },
            el("div", { class: "bubble markdown" }));
          items().append(streaming);
        }
        streamed += typeof data.text === "string" ? data.text : "";
        streaming.firstChild.replaceChildren(renderMarkdown(streamed, markdownOptions()));
        if (stick) scrollToBottom();
      } else if (event === "error") {
        endStream();
        appendError(data.message || "Something went wrong.");
      }
    }, { applyPolicy });
  } catch (error) {
    if (error.name !== "AbortError") appendError(error.message);
  } finally {
    endStream();
    endProgress();
    // If the message was never confirmed, keep it visible but marked.
    if (pending.isConnected) pending.classList.add("unconfirmed");
    setBusy(false);
    onConversationChanged(conversationId);
    byId("composer-text").focus();
  }
}

// What the button of the policy view asks for, in the user's place.
const APPLY_POLICY = "Apply my policy to the messages in my inbox.";

/**
 * Applies the policy to the mail that is in the inbox, in a conversation of its own, where
 * the user can follow it and stop it. The conversation is made and shown before the address
 * changes, so that switching to the chat view does not load it a second time.
 */
export async function applyPolicyToInbox() {
  if (busy) throw new Error("The assistant is still busy with another question.");
  const created = await api.newConversation();
  await showConversation(created.id);
  location.hash = `#chat/${encodeURIComponent(created.id)}`;
  submit(APPLY_POLICY, { applyPolicy: true });
}

// The conversations in the sidebar, as the backend last listed them, and the one that the user
// is being asked about deleting, if any.
let listed = [];
let askingToDelete = null;

function conversationRow(conversation) {
  const current = conversation.id === conversationId;
  const title = conversation.title || "Conversation";
  if (conversation.id === askingToDelete) {
    // Deleting cannot be undone, so it takes a second click, here in the row.
    const cancel = () => {
      askingToDelete = null;
      renderConversations();
    };
    return el("li", { class: "conversation-row confirming" },
      el("span", { class: "conversation-question", title, text: `Delete “${title}”?` }),
      el("button", {
        type: "button", class: "small danger", text: "Delete",
        on: { click: () => deleteConversation(conversation.id) },
      }),
      el("button", { type: "button", class: "small", text: "Cancel", on: { click: cancel } }));
  }
  return el("li", { class: "conversation-row" },
    el("a", {
      class: `conversation${current ? " current" : ""}`,
      href: `#chat/${encodeURIComponent(conversation.id)}`,
      "aria-current": current ? "true" : null,
      title: formatTime(conversation.updated),
      text: title,
    }),
    el("button", {
      type: "button", class: "conversation-delete", text: "×",
      title: "Delete this conversation",
      "aria-label": `Delete the conversation “${title}”`,
      on: {
        click: () => {
          askingToDelete = conversation.id;
          renderConversations();
          byId("conversation-list").querySelector(".confirming button:last-child")?.focus();
        },
      },
    }));
}

function renderConversations() {
  const list = clear(byId("conversation-list"));
  for (const conversation of listed) list.append(conversationRow(conversation));
  if (listed.length === 0) {
    list.append(el("li", { class: "hint", text: "No conversations yet." }));
  }
}

async function deleteConversation(id) {
  askingToDelete = null;
  const deleted = await attempt(() => api.deleteConversation(id));
  if (deleted && id === conversationId) {
    // The one that is shown: an empty, new conversation takes its place.
    await showConversation(null);
    onConversationChanged(null);
  } else {
    await refreshConversations();
  }
}

/** Fills the list of conversations in the sidebar. */
export async function refreshConversations() {
  await attempt(async () => {
    const { conversations } = await api.conversations();
    listed = conversations || [];
    if (!listed.some((conversation) => conversation.id === askingToDelete)) askingToDelete = null;
    renderConversations();
  });
}

export function initChat() {
  const form = byId("composer");
  const input = byId("composer-text");
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (!text || busy) return;
    input.value = "";
    submit(text);
  });
  byId("composer-send").addEventListener("click", (event) => {
    if (!busy) return;
    event.preventDefault();
    stop();
  });
  input.addEventListener("keydown", (event) => {
    // Enter sends; Shift+Enter makes a new line. Not while composing with an input method.
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  onCodingNews(refreshRequests);
  showEmpty();
}
