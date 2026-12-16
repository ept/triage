// Unit tests for finding web addresses in the text of an email.
// Run with: node --test tests/ui/

import assert from "node:assert/strict";
import { test } from "node:test";

import { linkify, wrapperOpensLinks, wrapperOpensWindows } from "../../src/triage/web/js/links.js";

const text = (value) => ({ type: "text", text: value });
const link = (url) => ({ type: "link", url });
const joined = (parts) => parts.map((part) => (part.type === "link" ? part.url : part.text)).join("");

test("addresses are found and the text around them is kept", () => {
  assert.deepEqual(linkify("See https://example.org/a?b=1&c=2#d for details."), [
    text("See "),
    link("https://example.org/a?b=1&c=2#d"),
    text(" for details."),
  ]);
  assert.deepEqual(linkify("http://example.org"), [link("http://example.org")]);
  assert.deepEqual(linkify("one https://a.example/ two\nhttps://b.example/x\n"), [
    text("one "),
    link("https://a.example/"),
    text(" two\n"),
    link("https://b.example/x"),
    text("\n"),
  ]);
  assert.deepEqual(linkify("no address here"), [text("no address here")]);
  assert.deepEqual(linkify(""), []);
  assert.deepEqual(linkify(null), []);
});

test("punctuation of the sentence is not part of the address", () => {
  assert.deepEqual(linkify("Is it https://example.org/a.html?"), [
    text("Is it "), link("https://example.org/a.html"), text("?"),
  ]);
  assert.deepEqual(linkify("(see https://example.org/a)."), [
    text("(see "), link("https://example.org/a"), text(")."),
  ]);
  assert.deepEqual(linkify("https://example.org/wiki/A_(b), and"), [
    link("https://example.org/wiki/A_(b)"), text(", and"),
  ]);
  assert.deepEqual(linkify("<https://example.org/a>"), [
    text("<"), link("https://example.org/a"), text(">"),
  ]);
  assert.deepEqual(linkify("*https://example.org/a*"), [
    text("*"), link("https://example.org/a"), text("*"),
  ]);
  assert.deepEqual(linkify('"https://example.org/a",'), [
    text('"'), link("https://example.org/a"), text('",'),
  ]);
});

test("only web addresses written out in full", () => {
  for (const sample of [
    "www.example.org",
    "example.org/a",
    "mailto:kim@example.org",
    "javascript:alert(1)",
    "ftp://example.org/",
    "file:///etc/passwd",
    "https://",
    "https:// example.org",
    "https:///example.org",
    "http://.",
  ]) {
    assert.deepEqual(linkify(sample), [text(sample)], sample);
  }
});

test("an address ends where anything unusual begins", () => {
  assert.deepEqual(linkify("https://example.org/a‮gpj"), [
    link("https://example.org/a"), text("‮gpj"),
  ]);
  assert.deepEqual(linkify("https://example.org/café"), [
    link("https://example.org/caf"), text("é"),
  ]);
  assert.deepEqual(linkify("https://example.org/a\\b"), [
    link("https://example.org/a"), text("\\b"),
  ]);
  // Too long for the wrapper: left as text.
  const long = "https://example.org/" + "a".repeat(2000);
  assert.deepEqual(linkify(long), [text(long)]);
});

test("the parts always give the text again", () => {
  for (const sample of [
    "a https://example.org/x. b (https://example.org/y) c https://example.org/z",
    "https://example.org/)))",
    "https://https://example.org",
    "x".repeat(1000) + " https://example.org/",
    "HTTPS://EXAMPLE.ORG/A",
  ]) {
    assert.equal(joined(linkify(sample)), sample);
  }
  const huge = "https://example.org/ ".repeat(30_000);
  assert.deepEqual(linkify(huge), [text(huge)]);
});

test("only the wrapper's own announcement counts", () => {
  assert.equal(wrapperOpensLinks(), false);
  for (const value of [true, {}, { opensLinks: "yes" }, { opensLinks: 1 }]) {
    globalThis.emailTriageWrapper = value;
    assert.equal(wrapperOpensLinks(), false);
  }
  globalThis.emailTriageWrapper = { opensLinks: true };
  assert.equal(wrapperOpensLinks(), true);
  delete globalThis.emailTriageWrapper;
});

test("a wrapper that opens links does not thereby open windows on the app", () => {
  assert.equal(wrapperOpensWindows(), false);
  // A wrapper from before it opened windows, and things that are not its announcement.
  for (const value of [true, {}, { opensLinks: true }, { opensWindows: "yes" }, { opensWindows: 1 }]) {
    globalThis.emailTriageWrapper = value;
    assert.equal(wrapperOpensWindows(), false);
  }
  globalThis.emailTriageWrapper = { opensLinks: true, opensWindows: true };
  assert.equal(wrapperOpensWindows(), true);
  assert.equal(wrapperOpensLinks(), true);
  delete globalThis.emailTriageWrapper;
});
