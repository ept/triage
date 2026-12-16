// Entry point of `message.html`: one message in a window of its own.
//
// The wrapper app opens the window when the main page asks for it (see `message.js`). The
// fragment of the address says which message: `#message/<key>`, or `#activity/<number>` for
// the one message that an operation in the Activity list was about, where it is now.

import { api } from "./api.js";
import { byId, clear, el } from "./dom.js";
import { render } from "./message.js";
import { showError } from "./shared.js";

function say(text) {
  clear(byId("viewer")).append(el("p", { class: "hint", text }));
}

/** The key of the message that the address asks for, or null if there is none to show. */
async function wanted() {
  const [kind, argument] = location.hash.replace(/^#/, "").split("/");
  const value = argument ? decodeURIComponent(argument) : "";
  if (kind === "message" && value) return value;
  if (kind === "activity" && value) {
    const { messages } = await api.activityMessages(value);
    if (messages && messages.length > 0) return messages[0].key;
    say("The message is no longer where this left it: it was moved or deleted since, outside this app.");
    return null;
  }
  say("There is no message to show here.");
  return null;
}

let showing = 0; // counts the requests, so that an older answer does not replace a newer one

async function show() {
  const request = ++showing;
  byId("error-bar").hidden = true;
  say("Loading…");
  try {
    const key = await wanted();
    if (key === null || request !== showing) return;
    const message = await api.message(key);
    if (request !== showing) return;
    render(message, null);
    document.title = message.subject || "(no subject)";
  } catch (error) {
    if (request !== showing) return;
    clear(byId("viewer"));
    showError(error);
  }
}

// The wrapper shows another message in a window that is already open by changing the address.
window.addEventListener("hashchange", show);
show();
