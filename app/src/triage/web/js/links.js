// Links to other sites.
//
// The app never opens one itself. In an ordinary browser, links in emails are dead. The wrapper
// app announces itself (`emailTriageWrapper`), and there a link is an ordinary one that asks for
// a new window: the wrapper stops that, shows the address in a window of its own, and opens it
// in the user's browser only if they agree there. So what a link says it is does not matter;
// the user decides with the real address before them.
//
// Only links in emails are made clickable. Text from the model and from the coding agent stays
// text (see `markdown.js`).

/** Whether this page is shown by the wrapper app, which asks before it opens a link. */
export function wrapperOpensLinks() {
  const wrapper = globalThis.emailTriageWrapper;
  return Boolean(wrapper && wrapper.opensLinks === true);
}

const MAX_LINKIFIED = 500_000;
const MAX_URL = 2000;
const WEB_ADDRESS = /https?:\/\/[^\s<>"'`\\^{}|\u0000- \u007f-￿]+/gi;
const TRAILING = /[.,;:!?'*_~]+$/;
const BRACKETS = { ")": "(", "]": "[" };

/** Removes punctuation at the end that belongs to the sentence rather than to the address. */
function trimmed(url) {
  for (;;) {
    const before = url;
    url = url.replace(TRAILING, "");
    const open = BRACKETS[url.at(-1)];
    // A closing bracket belongs to the address only if it closes one inside it.
    if (open && url.split(url.at(-1)).length > url.split(open).length) url = url.slice(0, -1);
    if (url === before) return url;
  }
}

/**
 * Splits plain text into text and web addresses: a list of `{ type: "text", text }` and
 * `{ type: "link", url }`, which put together give the text again. Only `http` and `https`
 * addresses written out in full count.
 */
export function linkify(text) {
  text = String(text ?? "");
  if (text.length > MAX_LINKIFIED) return [{ type: "text", text }];
  const parts = [];
  let end = 0;
  const push = (piece) => {
    if (piece) parts.push({ type: "text", text: piece });
  };
  for (const match of text.matchAll(WEB_ADDRESS)) {
    const url = trimmed(match[0]);
    // Something must follow the two slashes, and the wrapper takes no longer addresses.
    if (url.length > MAX_URL || !/^https?:\/\/[a-z0-9]/i.test(url)) continue;
    push(text.slice(end, match.index));
    parts.push({ type: "link", url });
    end = match.index + url.length;
  }
  push(text.slice(end));
  return parts;
}
