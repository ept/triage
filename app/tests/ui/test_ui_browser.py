"""The web interface in a real browser, against the stub backend."""

from __future__ import annotations

import re

from conftest import Session
from playwright.sync_api import Route, expect
from stub_server import WEB_DIR


def test_static_files_have_nothing_inline() -> None:
    """The Content-Security-Policy forbids inline scripts; do not rely on the browser to say so."""
    for name, entry in (("index.html", "js/main.js"), ("message.html", "js/window.js")):
        html = (WEB_DIR / name).read_text()
        scripts = re.findall(r"<script\b[^>]*>", html)
        assert scripts == [f'<script type="module" src="{entry}">']
        assert not re.search(r"\son[a-z]+\s*=", html), "inline event handler"
        assert "javascript:" not in html
        assert not re.search(r"<style|\sstyle\s*=", html), "inline style"
        assert not re.search(r"""(?:src|href)=["'](?:https?:)?//""", html), "external resource"
    for script in (WEB_DIR / "js").glob("*.js"):
        source = script.read_text()
        for forbidden in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
        ):
            assert forbidden not in source, f"{script.name} uses {forbidden}"
        assert not re.search(r"""['"`]https?://""", source), f"{script.name} has an absolute URL"
    css = (WEB_DIR / "app.css").read_text()
    assert "url(" not in css
    assert "@import" not in css


def test_page_loads_cleanly(ui: Session) -> None:
    page = ui.open()
    expect(page.locator("#nav .nav-item[aria-current=page]")).to_have_text("Chat")
    expect(page.locator("#status-body")).to_contain_text("robin@example.org")
    expect(page.locator("#status-body")).to_contain_text("Inbox: 240 messages, 12 unread")
    expect(page.locator("#status-body")).to_contain_text("Local model ready: stub-model")
    expect(page.locator("#status-body")).to_contain_text("the IMAP server did not answer in time")
    expect(page.locator("#conversation-list a")).to_have_text(["This week's deadlines"])
    expect(page.locator(".hint", has_text="model running on this computer")).to_be_visible()
    # Things waiting for the user are counted on the navigation.
    expect(page.locator("#badge-coding")).to_have_text("1")
    expect(page.locator("#badge-policy")).to_have_text("1")
    assert ("GET", "/api/status", None) in ui.backend.requests
    ui.assert_clean()


def test_conversation_shows_every_kind_of_item(ui: Session) -> None:
    page = ui.open("#chat/1")
    items = page.locator("#chat-items")
    expect(page.locator("#chat-heading")).to_have_text("This week's deadlines")
    expect(items.locator(".item-user .bubble")).to_have_text(
        "What do I need to reply to this week?"
    )

    # Tool calls are one-line notes; failed ones are marked; results stay folded away.
    expect(items.locator(".tool-line").first).to_contain_text("Searched mail that needs a reply")
    expect(items.locator(".tool-line.failed")).to_contain_text("(failed)")
    expect(items.locator(".tool-cards .message-card").first).to_be_hidden()
    items.locator(".tool-cards summary").click()
    cards = items.locator(".tool-cards .message-card")
    expect(cards).to_have_count(3)
    expect(cards.first).to_contain_text("Alex Sample")
    expect(cards.first).to_contain_text("Budget figures")
    expect(cards.first.locator(".marker.unread")).to_be_visible()
    expect(cards.first.locator(".marker.attachment")).to_be_visible()

    # The assistant's reply is rendered as Markdown.
    reply = items.locator(".item-assistant .markdown").first
    expect(reply.locator("strong")).to_have_text("two")
    expect(reply.locator("em")).to_have_text("budget")
    expect(reply.locator("code")).to_have_text("Archive")
    expect(reply.locator("ol > li")).to_have_count(2)
    expect(reply.locator("button.handle")).to_have_text(["[m1]", "[m3]", "[m2]"])
    expect(reply).to_contain_text("Unknown handle: [m99].")

    # A change request says where it must be approved, and shows its exact text.
    request = items.locator(".change-request")
    expect(request).to_contain_text("Bug report")
    expect(request.locator(".state")).to_have_text("waiting for approval")
    expect(request.locator(".request-text")).to_have_text(
        "Parsing fails for a message with an empty Date header."
    )
    expect(request).to_contain_text("Email Triage window outside this page")
    expect(request).to_contain_text("remote model only once you approve")

    expect(items.locator(".proposal .diff-add")).to_have_text("+Always flag mail from Kim.")
    expect(items.locator(".proposal .diff-remove")).to_have_text("-Flag nothing.")
    expect(items.locator(".notice-line", has_text="The policy").last).to_have_text(
        "The policy was applied to 4 new messages."
    )
    ui.assert_clean()


def test_sending_a_message_streams_the_reply(ui: Session) -> None:
    page = ui.open()
    box = page.locator("#composer-text")
    box.fill("What is new?")
    box.press("Enter")

    # While the reply is being written it is shown as it arrives ...
    streaming = page.locator(".item.streaming")
    expect(streaming).to_be_visible()
    expect(page.locator("#composer-send")).to_have_text("Stop")
    expect(streaming).to_contain_text("You have")
    # ... and is then replaced by the finished item.
    final = page.locator(".item-assistant:not(.streaming) .markdown")
    expect(final).to_have_text("You have two messages to answer: [m1] and [m3].")
    expect(streaming).to_have_count(0)
    expect(page.locator(".item-user .bubble")).to_have_text("What is new?")
    expect(page.locator(".item-user.pending")).to_have_count(0)
    expect(page.locator(".tool-line")).to_contain_text("Searched mail")
    expect(page.locator("#composer-send")).to_be_enabled()
    expect(page.locator("#composer-send")).to_have_text("Send")
    expect(box).to_have_value("")

    # A conversation was created for the first message, and has its own address now.
    assert ui.backend.seen("POST", "/api/conversations") == [{}]
    assert ui.backend.seen("POST", "/api/conversations/2/messages") == [{"text": "What is new?"}]
    assert page.url.endswith("#chat/2")
    expect(page.locator("#conversation-list a")).to_have_count(2)

    # The handles in the reply open the messages found by the tool call before it.
    final.locator("button.handle", has_text="[m3]").click()
    expect(page.locator("#viewer .viewer-subject")).to_have_text("Lunch on Thursday?")

    # A second message goes to the same conversation.
    box.fill("And again")
    page.locator("#composer-send").click()
    expect(page.locator(".item-assistant:not(.streaming)")).to_have_count(2)
    assert len(ui.backend.seen("POST", "/api/conversations/2/messages")) == 2
    assert len(ui.backend.seen("POST", "/api/conversations")) == 1
    ui.assert_clean()


def test_a_conversation_is_deleted_from_the_sidebar(ui: Session) -> None:
    page = ui.open("#chat/1")
    # A second conversation, so that there is one to keep.
    page.locator("#new-conversation").click()
    page.locator("#composer-text").fill("What is new?")
    page.locator("#composer-text").press("Enter")
    expect(page.locator(".item-assistant:not(.streaming)")).to_have_count(1)
    rows = page.locator("#conversation-list li")
    expect(rows).to_have_count(2)
    assert page.url.endswith("#chat/2")

    # The button asks first, in the row; "Cancel" leaves everything as it was.
    first = rows.filter(has_text="This week's deadlines")
    first.hover()
    first.get_by_role("button", name="Delete the conversation “This week's deadlines”").click()
    expect(first).to_contain_text("Delete “This week's deadlines”?")
    first.get_by_role("button", name="Cancel").click()
    expect(page.locator("#conversation-list a")).to_have_count(2)
    assert ui.backend.seen("POST", "/api/conversations/1/delete") == []

    # Deleting a conversation other than the one shown leaves the shown one alone.
    first.hover()
    first.locator(".conversation-delete").click()
    first.get_by_role("button", name="Delete", exact=True).click()
    expect(page.locator("#conversation-list a")).to_have_count(1)
    assert ui.backend.seen("POST", "/api/conversations/1/delete") == [{}]
    assert 1 not in ui.backend.conversations
    assert page.url.endswith("#chat/2")
    expect(page.locator(".item-user .bubble")).to_have_text("What is new?")

    # Deleting the one that is shown leaves an empty, new conversation, at its address.
    last = rows.first
    last.hover()
    last.locator(".conversation-delete").click()
    last.get_by_role("button", name="Delete", exact=True).click()
    expect(page.locator("#conversation-list")).to_have_text("No conversations yet.")
    expect(page.locator("#chat-heading")).to_have_text("New conversation")
    expect(page.locator(".item-user")).to_have_count(0)
    assert page.url.endswith("#chat")
    assert ui.backend.conversations == {}
    ui.assert_clean()


def test_a_refused_deletion_is_reported_and_nothing_is_lost(ui: Session) -> None:
    page = ui.open("#chat/1")
    ui.backend.fail_next(
        "POST", "/api/conversations/1/delete", 409, "busy", "The assistant is still at work."
    )
    row = page.locator("#conversation-list li")
    row.hover()
    row.locator(".conversation-delete").click()
    row.get_by_role("button", name="Delete", exact=True).click()
    expect(page.locator("#error-text")).to_have_text("The assistant is still at work.")
    expect(page.locator("#conversation-list a")).to_have_text(["This week's deadlines"])
    expect(page.locator("#chat-heading")).to_have_text("This week's deadlines")
    assert page.url.endswith("#chat/1")


def test_shift_enter_starts_a_new_line(ui: Session) -> None:
    page = ui.open()
    box = page.locator("#composer-text")
    box.fill("first")
    box.press("Shift+Enter")
    box.press_sequentially("second")
    expect(box).to_have_value("first\nsecond")
    assert ui.backend.seen("POST", "/api/conversations") == []
    # An empty message is not sent.
    box.fill("   ")
    box.press("Enter")
    assert ui.backend.seen("POST", "/api/conversations") == []


def test_errors_during_a_reply_are_shown(ui: Session) -> None:
    page = ui.open("#chat/1")
    box = page.locator("#composer-text")
    box.fill("please fail")
    box.press("Enter")
    expect(page.locator(".item-error")).to_have_text("The local model is not available.")
    expect(page.locator("#composer-send")).to_have_text("Send")

    # A request that fails outright is reported in the conversation too.
    ui.backend.fail_next("POST", "/api/conversations/1/messages", 503, "unavailable", "Try later.")
    box.fill("hello")
    box.press("Enter")
    expect(page.locator(".item-error").last).to_have_text("Try later.")
    expect(page.locator(".item-user.unconfirmed")).to_have_count(1)


def test_a_long_job_reports_progress_and_can_be_stopped(ui: Session) -> None:
    page = ui.open()
    box = page.locator("#composer-text")
    box.fill("Flag every message from students")
    box.press("Enter")

    # One line says how far the job has got, and is replaced as it goes on.
    progress = page.locator(".item-progress")
    expect(progress).to_contain_text("of 40")
    expect(progress).to_have_count(1)
    # What was done to a message stays in the conversation.
    expect(page.locator(".tool-line").first).to_contain_text("Message 10: flagged")

    # The button that sends a message stops the assistant while it is working.
    button = page.locator("#composer-send")
    expect(button).to_have_text("Stop")
    # It shows that something is going on, by fading to a lighter shade and back.
    assert button.evaluate("b => getComputedStyle(b).animationName") == "working"
    assert button.evaluate("b => getComputedStyle(b).animationIterationCount") == "infinite"
    button.click()
    expect(page.locator(".item-assistant").last).to_contain_text("Stopped, as you asked.")
    assert ("POST", "/api/assistant/stop") in [(m, p) for m, p, _ in ui.backend.requests]
    expect(progress).to_have_count(0)
    expect(button).to_have_text("Send")
    expect(button).to_be_enabled()
    assert button.evaluate("b => getComputedStyle(b).animationName") == "none"
    expect(page.locator(".item-assistant")).not_to_contain_text("All 40 messages are done.")
    ui.assert_clean()


def test_what_an_attachment_says_is_shown_as_text(ui: Session) -> None:
    page = ui.open("#chat/1")
    page.locator(".item-assistant button.handle", has_text="[m1]").click()
    files = page.locator("#viewer .attachments li")
    expect(files).to_have_count(3)
    # A file that can be read has a button for it; a picture has none.
    expect(files.nth(0).locator(".attachment-show")).to_have_text("Show text")
    expect(files.nth(1)).to_contain_text("photo.png")
    expect(files.nth(1).locator(".attachment-show")).to_have_count(0)
    assert ui.backend.attachment_reads == []

    files.nth(0).locator(".attachment-show").click()
    text = files.nth(0).locator(".attachment-text-body")
    expect(text).to_have_text("[page 1]\nQuarter 3\nRevenue: 1,240\n<b>not bold</b>")
    expect(text.locator("b")).to_have_count(0)
    expect(files.nth(0).locator(".attachment-text .hint")).to_have_text("Note: pages 1 to 1 of 2.")
    expect(files.nth(0).locator(".attachment-show")).to_have_text("Hide text")
    # It is asked for by the file's number in the message, which is not its place in the list.
    files.nth(2).locator(".attachment-show").click()
    expect(files.nth(2).locator(".attachment-text")).to_have_text(
        "This file could not be read: there is no text in it (it may be a scan, or pictures only)."
    )
    assert ui.backend.attachment_reads == [1, 4]
    # Hiding takes the text away again; the other file's stays.
    files.nth(0).locator(".attachment-show").click()
    expect(files.nth(0).locator(".attachment-text")).to_have_count(0)
    expect(files.nth(0).locator(".attachment-show")).to_have_text("Show text")
    expect(files.nth(2).locator(".attachment-text")).to_have_count(1)


def test_message_viewer(ui: Session) -> None:
    page = ui.open("#chat/1")
    page.locator(".item-assistant button.handle", has_text="[m1]").click()
    viewer = page.locator("#viewer")
    expect(viewer.locator(".viewer-subject")).to_have_text("Budget figures")
    expect(viewer.locator(".meta")).to_contain_text("Alex Sample <alex@example.com>")
    expect(viewer.locator(".meta")).to_contain_text("Robin Tester <robin@example.org>")
    expect(viewer.locator(".meta")).to_contain_text("lee@example.com")
    expect(viewer.locator(".analysis")).to_contain_text("asks for a reply")
    expect(viewer.locator(".analysis")).to_contain_text("needs a reply · high urgency")
    expect(viewer.locator(".attachments")).to_contain_text("figures.pdf")

    # Plain text is the default; signature and quoted text are folded away.
    expect(viewer.locator("iframe")).to_have_count(0)
    expect(viewer.locator(".message-body > .message-text")).to_contain_text(
        "please find the figures"
    )
    # In a browser, an address in the text is text.
    expect(viewer.locator(".message-body > .message-text")).to_contain_text(
        "The report is at https://example.com/report."
    )
    expect(viewer.locator(".message-text a")).to_have_count(0)
    quoted = viewer.locator("details", has_text="Show quoted text")
    expect(quoted.locator(".message-text")).to_be_hidden()
    quoted.locator("summary").click()
    expect(quoted.locator(".message-text")).to_contain_text("Could you send the figures?")
    expect(viewer.locator("details", has_text="Show signature")).to_have_count(1)

    # The formatted view is a frame that can do nothing.
    viewer.get_by_role("button", name="Formatted").click()
    frame = viewer.locator("iframe.message-frame")
    expect(frame).to_have_count(1)
    assert frame.get_attribute("sandbox") == ""
    assert frame.get_attribute("src") is None
    assert not any(a.startswith("allow") for a in frame.evaluate("e => e.getAttributeNames()"))
    expect(viewer.locator(".blocked-note")).to_have_text("2 remote images were blocked.")
    expect(page.frame_locator("iframe.message-frame").locator("body")).to_contain_text(
        "please find the figures attached"
    )
    assert ui.backend.seen("GET", "/api/messages/key-m1/html") == [None]

    viewer.get_by_role("button", name="Plain text").click()
    expect(viewer.locator("iframe")).to_have_count(0)
    page.keyboard.press("Escape")
    expect(viewer).to_be_hidden()

    # A message without an HTML part offers no formatted view.
    page.locator(".tool-cards summary").click()
    page.locator(".message-card", has_text="Lunch on Thursday?").click()
    expect(viewer.locator(".viewer-subject")).to_have_text("Lunch on Thursday?")
    expect(viewer.get_by_role("button", name="Formatted")).to_have_count(0)
    viewer.get_by_role("button", name="Close message").click()
    expect(viewer).to_be_hidden()
    ui.assert_clean()


def test_what_was_done_to_a_message_links_to_the_message(ui: Session) -> None:
    page = ui.open("#chat/1")
    viewer = page.locator("#viewer")

    # The line that says what was done has a link, not a folded list of one.
    moved = page.locator(".item-tool", has_text="Moved 1 message to Trash")
    expect(moved.locator(".tool-cards")).to_have_count(0)
    moved.get_by_role("button", name="Show the message").click()
    expect(viewer.locator(".viewer-subject")).to_contain_text("Lunch on Thursday?")
    page.keyboard.press("Escape")
    expect(viewer).to_be_hidden()

    # So has the line that says which message arrived.
    arrived = page.locator(".item-notice", has_text="New message: Lunch on Thursday?")
    arrived.get_by_role("button", name="Show the message").click()
    expect(viewer.locator(".viewer-subject")).to_contain_text("Lunch on Thursday?")

    # A notice that is not about a message has none.
    other = page.locator(".item-notice", has_text="The policy was applied")
    expect(other.get_by_role("button")).to_have_count(0)


def test_in_the_wrapper_links_in_emails_ask_for_a_window(ui: Session) -> None:
    """The wrapper stops the window and asks the user; here the browser's window stands for it."""
    ui.as_in_the_wrapper()
    elsewhere: list[str] = []

    def answer(route: Route) -> None:
        elsewhere.append(route.request.url)
        route.fulfill(status=200, content_type="text/plain", body="elsewhere")

    ui.page.context.route("https://example.com/**", answer)
    page = ui.open("#chat/1")
    page.locator(".item-assistant button.handle", has_text="[m1]").click()
    viewer = page.locator("#viewer")

    # Plain text: the address is a link, and the full stop after it is not part of it.
    body = viewer.locator(".message-body > .message-text")
    expect(body).to_have_text(
        "Hello Robin,\n\nplease find the figures attached.\n"
        "The report is at https://example.com/report.\n"
    )
    link = body.locator("a")
    expect(link).to_have_count(1)
    expect(link).to_have_text("https://example.com/report")
    assert link.get_attribute("href") == "https://example.com/report"
    assert link.get_attribute("target") == "_blank"
    assert link.get_attribute("rel") == "noopener noreferrer"
    assert elsewhere == [], "nothing is requested before a click"
    with page.expect_popup() as popup:
        link.click()
    popup.value.wait_for_load_state()
    assert popup.value.url == "https://example.com/report"
    assert popup.value.evaluate("window.opener") is None
    popup.value.close()

    # Formatted: the frame may ask for a window, and still do nothing else.
    viewer.get_by_role("button", name="Formatted").click()
    frame = viewer.locator("iframe.message-frame")
    assert frame.get_attribute("sandbox") == "allow-popups"
    assert frame.get_attribute("src") is None
    with page.expect_popup() as popup:
        page.frame_locator("iframe.message-frame").get_by_role("link", name="The report").click()
    popup.value.wait_for_load_state()
    assert popup.value.url == "https://example.com/report"
    popup.value.close()

    # The app itself went nowhere, and the message is still shown.
    assert elsewhere == ["https://example.com/report"] * 2
    assert page.url.endswith("#chat/1")
    expect(page.frame_locator("iframe.message-frame").locator("body")).to_contain_text(
        "please find the figures attached"
    )
    ui.assert_clean()


def test_where_the_wrapper_opens_windows_a_message_gets_one_of_its_own(ui: Session) -> None:
    """The wrapper opens the window that is asked for; here the browser's stands for it."""
    ui.as_in_the_wrapper(windows=True)
    page = ui.open("#chat/1")

    # From a card, a reference in an answer and a line that says what was done: all the same.
    with page.expect_popup() as popup:
        page.locator(".item-assistant button.handle", has_text="[m1]").click()
    window = popup.value
    assert window.url == f"{ui.url}/message.html#message/key-m1"
    assert window.evaluate("window.opener") is None
    viewer = window.locator("#viewer")
    expect(viewer.locator(".viewer-subject")).to_have_text("Budget figures")
    expect(viewer.locator(".meta")).to_contain_text("Alex Sample <alex@example.com>")
    expect(viewer.locator(".analysis")).to_contain_text("asks for a reply")
    expect(viewer.locator(".attachments")).to_contain_text("figures.pdf")
    expect(viewer.locator(".message-body > .message-text")).to_contain_text(
        "please find the figures attached"
    )
    # The window has its own way of being closed, so the message has no button for it; and
    # its subject is the name of the page.
    expect(viewer.get_by_role("button", name="Close message")).to_have_count(0)
    assert window.title() == "Budget figures"
    # Links in the message ask the wrapper, as in the main window.
    link = viewer.locator(".message-text a")
    expect(link).to_have_text("https://example.com/report")
    assert link.get_attribute("target") == "_blank"
    viewer.get_by_role("button", name="Formatted").click()
    frame = viewer.locator("iframe.message-frame")
    assert frame.get_attribute("sandbox") == "allow-popups"
    expect(window.frame_locator("iframe.message-frame").locator("body")).to_contain_text(
        "please find the figures attached"
    )
    # Nothing was shown inside the main page.
    expect(page.locator("#viewer")).to_be_hidden()

    # The wrapper shows another message in a window that is open by changing its address.
    window.evaluate("location.hash = '#message/key-m3'")
    expect(viewer.locator(".viewer-subject")).to_have_text("Lunch on Thursday?")
    expect(viewer.get_by_role("button", name="Formatted")).to_have_count(0)
    window.close()

    moved = page.locator(".item-tool", has_text="Moved 1 message to Trash")
    with page.expect_popup() as popup:
        moved.get_by_role("button", name="Show the message").click()
    assert popup.value.url == f"{ui.url}/message.html#message/key-m3"
    expect(popup.value.locator(".viewer-subject")).to_have_text("Lunch on Thursday?")
    popup.value.close()

    arrived = page.locator(".item-notice", has_text="New message: Lunch on Thursday?")
    with page.expect_popup() as popup:
        arrived.get_by_role("button", name="Show the message").click()
    expect(popup.value.locator(".viewer-subject")).to_have_text("Lunch on Thursday?")
    popup.value.close()

    with page.expect_popup() as popup:
        page.locator(".item-assistant .message-card", has_text="Budget figures").first.click()
    assert popup.value.url == f"{ui.url}/message.html#message/key-m1"
    popup.value.close()
    expect(page.locator("#viewer")).to_be_hidden()
    assert page.url.endswith("#chat/1")
    ui.assert_clean()


def test_a_window_that_has_no_message_to_show_says_so(ui: Session) -> None:
    ui.as_in_the_wrapper(windows=True)
    page = ui.page
    page.goto(f"{ui.url}/message.html")
    expect(page.locator("#viewer")).to_have_text("There is no message to show here.")
    page.goto(f"{ui.url}/message.html#message/")
    expect(page.locator("#viewer")).to_have_text("There is no message to show here.")
    # A message that is not there: the backend's answer is shown, and nothing else.
    page.goto(f"{ui.url}/message.html#message/nothing")
    expect(page.locator("#error-bar")).to_be_visible()
    expect(page.locator("#viewer")).to_be_empty()
    assert ui.policy_violations() == []


def test_policy_proposal_can_be_accepted_in_the_chat(ui: Session) -> None:
    page = ui.open("#chat/1")
    proposal = page.locator(".item .proposal")
    proposal.get_by_role("button", name="Accept").click()
    expect(proposal.locator(".state")).to_have_text("accepted")
    expect(proposal.get_by_role("button")).to_have_count(0)
    assert ui.backend.seen("POST", "/api/policy/proposals/p1") == [{"accept": True}]
    assert ui.backend.proposal["state"] == "accepted"
    ui.assert_clean()


def test_policy_view(ui: Session) -> None:
    page = ui.open("#policy")
    editor = page.locator("#policy-text")
    save = page.locator("#policy-save")
    expect(editor).to_have_value("Archive newsletters after a week.\nFlag nothing.\n")
    expect(save).to_be_disabled()
    expect(page.locator("#policy-updated")).to_contain_text("Last changed")

    # The editor takes the height of the window that the alert and the pending proposal above
    # it leave, and the Save button below it is still in sight.
    window = page.viewport_size
    assert window is not None
    box, button = editor.bounding_box(), save.bounding_box()
    assert box is not None
    assert button is not None
    assert box["height"] > 0.5 * window["height"]
    assert box["y"] + box["height"] <= button["y"]
    assert button["y"] + button["height"] <= window["height"]

    # Reject the pending proposal.
    proposal = page.locator("#policy-proposals .proposal")
    expect(proposal.locator(".diff-add")).to_have_text("+Always flag mail from Kim.")
    proposal.get_by_role("button", name="Reject").click()
    expect(proposal.locator(".state")).to_have_text("rejected")
    assert ui.backend.seen("POST", "/api/policy/proposals/p1") == [{"accept": False}]

    # Edit and save.
    editor.fill("Never archive anything.\n")
    expect(save).to_be_enabled()
    save.click()
    expect(save).to_be_disabled()
    assert ui.backend.seen("PUT", "/api/policy") == [{"text": "Never archive anything.\n"}]

    # Look at an earlier version and restore it into the editor (which does not save it).
    expect(page.locator("#policy-history button")).to_have_count(2)
    page.locator("#policy-history button", has_text="First version").click()
    expect(page.locator("#policy-version-text")).to_have_text(
        "Archive newsletters after a month.\n"
    )
    page.locator("#policy-restore").click()
    expect(editor).to_have_value("Archive newsletters after a month.\n")
    expect(save).to_be_enabled()
    assert len(ui.backend.seen("PUT", "/api/policy")) == 1
    ui.assert_clean()


def test_the_policy_is_applied_to_the_inbox_from_the_policy_view(ui: Session) -> None:
    page = ui.open("#policy")
    editor = page.locator("#policy-text")
    button = page.locator("#policy-apply")
    hint = page.locator("#policy-apply-hint")
    expect(editor).to_have_value("Archive newsletters after a week.\nFlag nothing.\n")
    expect(button).to_be_enabled()
    expect(hint).to_have_text("")

    # What is applied is the saved policy: not while there are changes that are not saved.
    editor.fill("Delete newsletters.\n")
    expect(button).to_be_disabled()
    expect(hint).to_have_text("Save your changes first.")
    page.locator("#policy-save").click()
    expect(button).to_be_enabled()
    expect(hint).to_have_text("")

    # It happens in a conversation of its own, which is shown.
    button.click()
    expect(page.locator("#view-chat")).to_be_visible()
    expect(page.locator("#view-policy")).to_be_hidden()
    expect(page.locator(".item-user .bubble")).to_have_text(
        "Apply my policy to the messages in my inbox."
    )
    expect(page.locator(".tool-line")).to_contain_text("Applied the policy")
    expect(page.locator(".item-assistant .markdown")).to_have_text(
        "One newsletter went to the trash."
    )
    expect(page.locator(".item")).to_have_count(3)
    expect(page.locator("#composer-send")).to_have_text("Send")
    assert page.url.endswith("#chat/2")
    # The request says what it is, so that the model does not have to find out.
    assert ui.backend.seen("POST", "/api/conversations/2/messages") == [
        {"text": "Apply my policy to the messages in my inbox.", "apply_policy": True}
    ]
    # An ordinary message in the same conversation is sent without that.
    box = page.locator("#composer-text")
    box.fill("What is new?")
    box.press("Enter")
    expect(page.locator(".item-user .bubble")).to_have_count(2)
    assert ui.backend.seen("POST", "/api/conversations/2/messages")[1] == {"text": "What is new?"}
    ui.assert_clean()


def test_without_a_policy_there_is_nothing_to_apply(ui: Session) -> None:
    ui.backend.policy_text = ""
    page = ui.open("#policy")
    expect(page.locator("#policy-text")).to_have_value("")
    expect(page.locator("#policy-apply")).to_be_disabled()
    expect(page.locator("#policy-apply-hint")).to_have_text("There is no policy yet.")
    ui.assert_clean()


def test_accepting_a_proposal_in_the_policy_view_updates_the_editor(ui: Session) -> None:
    page = ui.open("#policy")
    page.locator("#policy-proposals").get_by_role("button", name="Accept").click()
    expect(page.locator("#policy-text")).to_have_value(
        "Archive newsletters after a week.\nAlways flag mail from Kim.\n"
    )
    expect(page.locator("#policy-proposals .proposal")).to_have_count(0)
    ui.assert_clean()


def test_a_lost_session_is_explained(ui: Session) -> None:
    # After a restart the relay in front of the app turns this window away with a 401, whose
    # own wording ("missing or wrong token") says nothing about what to do.
    page = ui.open("#chat")
    ui.backend.fail_next("GET", "/api/status", 401, "unauthorized", "missing or wrong token")
    page.locator("#sync-now").click()
    expect(page.locator("#status-body")).to_contain_text("probably because the app was restarted")
    expect(page.locator("#status-body")).to_contain_text("triage up")
    expect(page.locator("#status-body")).not_to_contain_text("missing or wrong token")


def test_one_failed_request_for_the_status_changes_nothing(ui: Session) -> None:
    # The relay in front of the app answers like this when it loses a connection to the app.
    # A moment later the same request works, so the user should not see anything of it.
    page = ui.open("#chat")
    page.evaluate(
        """() => {
            window.statusTexts = [];
            new MutationObserver(() => {
                window.statusTexts.push(document.getElementById("status-body").textContent);
            }).observe(document.getElementById("status-body"), {childList: true});
        }"""
    )
    lost = "the request to the upstream server failed"
    ui.backend.fail_next("GET", "/api/status", 503, "unavailable", lost)
    asked = len(ui.backend.seen("GET", "/api/status"))
    page.locator("#sync-now").click()
    # The request that fails, and the one that repeats it, much sooner than the usual 5 s.
    for _ in range(30):
        if len(ui.backend.seen("GET", "/api/status")) >= asked + 2:
            break
        page.wait_for_timeout(100)
    assert len(ui.backend.seen("GET", "/api/status")) >= asked + 2
    assert ("GET", "/api/status") not in ui.backend.failures
    expect(page.locator("#status-body .llm")).to_be_visible()
    texts = page.evaluate("() => window.statusTexts")
    assert not any("upstream" in text for text in texts), texts


def test_a_status_that_keeps_failing_is_reported(ui: Session) -> None:
    page = ui.open("#chat")
    ui.backend.fail_next(
        "GET", "/api/status", 503, "unavailable", "could not connect to the app", times=2
    )
    page.locator("#sync-now").click()
    expect(page.locator("#status-body")).to_contain_text("could not connect to the app")
    # And it comes back by itself when the app answers again.
    expect(page.locator("#status-body .llm")).to_be_visible(timeout=10_000)


def test_a_refused_request_is_reported(ui: Session) -> None:
    page = ui.open("#policy")
    ui.backend.fail_next(
        "PUT", "/api/policy", 403, "forbidden", "The policy cannot be changed now."
    )
    page.locator("#policy-text").fill("x")
    page.locator("#policy-save").click()
    expect(page.locator("#error-bar")).to_contain_text("The policy cannot be changed now.")
    expect(page.locator("#policy-save")).to_be_enabled()
    page.locator("#error-dismiss").click()
    expect(page.locator("#error-bar")).to_be_hidden()


def test_activity_and_undo(ui: Session) -> None:
    page = ui.open("#activity")
    entries = page.locator("#activity-list .entry")
    expect(entries).to_have_count(4)
    # Newest first.
    expect(entries.first).to_contain_text("Moved 1 message from INBOX to Trash")
    expect(entries.first).to_contain_text("Failed: the IMAP server refused the command")
    expect(entries.first.get_by_role("button", name=re.compile("Undo"))).to_have_count(0)

    # Which message it was is said at once: who it is from and what it is called.
    expect(entries.first.locator(".entry-about")).to_have_text("Garden Weekly · (no subject)")
    moved = page.locator(".entry", has_text="Moved 3 messages from INBOX to Archive")
    expect(moved.locator(".entry-about")).to_have_text("Kim Placeholder · Thesis draft and 2 more")
    drafted = page.locator(".entry", has_text="Wrote a draft reply")
    expect(drafted.locator(".entry-about")).to_have_text("Re: Thesis draft")
    marked = page.locator(".entry", has_text="Marked 2 messages as read")
    expect(marked).to_contain_text("undone")
    expect(marked.locator(".entry-about")).to_have_count(0)
    expect(
        page.locator("#activity-list").get_by_role("button", name=re.compile("Undo"))
    ).to_have_count(1)
    moved.get_by_role("button", name=re.compile("Undo")).click()
    expect(moved).to_contain_text("undone")
    expect(moved.get_by_role("button", name=re.compile("Undo"))).to_have_count(0)
    assert ui.backend.seen("POST", "/api/activity/7/undo") == [{}]
    # The undo is shown at the entry that it undid, and nowhere else.
    expect(entries).to_have_count(4)
    ui.assert_clean()


def test_the_list_names_messages_as_they_are_fetched_without_being_drawn_anew(
    ui: Session,
) -> None:
    # Messages that this computer no longer has are fetched from the mail server a few at
    # a time. The lines about them appear by themselves, and what is open stays open.
    ui.backend.activity_about_later = {
        6: {"from": ui.backend.t("Mei Tanaka"), "subject": ui.backend.t("Lecture 7")},
        4: {"from": ui.backend.t("Old Sender"), "subject": ui.backend.t("Old subject")},
    }
    ui.backend.activity.insert(
        0,
        {"seq": 4, "time": ui.backend.activity[0]["time"], "account": "work", "op": "move",
         "summary": ui.backend.t("Moved 1 message from INBOX to Archive"), "messages": 1,
         "about": None, "undoable": True, "undone": False, "error": None},
    )  # fmt: skip
    page = ui.open("#activity")
    marked = page.locator(".entry", has_text="Marked 2 messages as read")
    old = page.locator('.entry[data-seq="4"]')
    expect(old.locator(".entry-about")).to_have_count(0)
    moved = page.locator(".entry", has_text="Moved 3 messages from INBOX to Archive")
    moved.get_by_role("button", name="Show the 3 messages").click()
    expect(moved.locator(".message-card")).to_have_count(2)

    expect(marked.locator(".entry-about")).to_have_text("Mei Tanaka · Lecture 7 and 1 more")
    expect(old.locator(".entry-about")).to_have_text("Old Sender · Old subject")
    expect(moved.locator(".message-card")).to_have_count(2)
    expect(page.locator("#activity-list .entry")).to_have_count(5)
    # Then it stops asking.
    asked = len(ui.backend.seen("GET", "/api/activity"))
    page.wait_for_timeout(1200)
    assert asked == len(ui.backend.seen("GET", "/api/activity")) == 3
    ui.assert_clean()


def test_what_is_still_to_come_is_listed_and_can_be_cancelled(ui: Session) -> None:
    page = ui.open("#activity")
    waiting = page.locator("#arranged-list .entry")
    expect(waiting).to_have_count(2)
    first = waiting.first
    expect(first.locator(".entry-summary")).to_have_text(
        "Move to archive once the draft reply to it has been sent or deleted"
    )
    expect(first.locator(".entry-meta")).to_contain_text("from your policy")
    expect(first.locator(".state")).to_have_count(0)
    # The message it is about, which opens like any other.
    first.locator(".message-card").click()
    expect(page.locator("#viewer")).to_be_visible()
    page.keyboard.press("Escape")
    # One whose message has gone still says which it was.
    expect(waiting.nth(1)).to_contain_text("asked for in a conversation")
    expect(waiting.nth(1)).to_contain_text("A message that has gone: no longer where it was.")

    first.get_by_role("button", name=re.compile("Cancel")).click()
    expect(waiting).to_have_count(1)
    assert ui.backend.seen("POST", "/api/arrangements/3/cancel") == [{}]
    waiting.first.get_by_role("button", name=re.compile("Cancel")).click()
    # With nothing waiting, the section is not shown at all.
    expect(page.locator("#arranged")).to_be_hidden()
    expect(page.locator("#activity-list .entry")).to_have_count(4)
    ui.assert_clean()


def test_what_the_policy_arranged_says_when_it_is_paused(ui: Session) -> None:
    ui.backend.arrangements[0]["paused"] = True
    page = ui.open("#activity")
    first = page.locator("#arranged-list .entry").first
    expect(first.locator(".state")).to_have_text("paused")
    expect(first.locator(".entry-meta")).to_contain_text(
        "waits while the policy is not applied automatically"
    )


def test_coding_agent_view(ui: Session) -> None:
    page = ui.open("#coding")
    requests = page.locator("#coding-requests .change-request")
    expect(requests).to_have_count(2)
    expect(requests.first).to_contain_text("Bug report")
    expect(requests.first.locator(".state")).to_have_text("waiting for approval")
    expect(requests.nth(1).locator(".state")).to_have_text("approved")
    expect(requests.nth(1).locator(".request-text")).to_have_text("Please add a dark mode.")

    # The agent's output is plain text: Markdown is not interpreted.
    output = page.locator("#coding-output")
    expect(output.locator(".coding-event")).to_have_count(4)
    expect(output.locator(".coding-text").nth(1)).to_have_text(
        "I have added a **dark** colour scheme."
    )
    expect(output.locator("strong")).to_have_count(0)
    expect(output.locator(".coding-kind-question")).to_contain_text("The coding agent asks:")
    expect(output.locator(".coding-kind-status .coding-text")).to_contain_text("Edit: /workspace")

    # The last thing the agent said is a question, so what the user writes is a reply.
    expect(page.locator("#coding-label")).to_have_text("Reply to the coding agent")
    expect(page.locator("#coding-form")).to_contain_text("leaves this computer")
    page.locator("#coding-text").fill("Yes, follow the system setting.")
    page.locator("#coding-send").click()
    expect(requests).to_have_count(3)
    expect(requests.first.locator(".request-text")).to_have_text("Yes, follow the system setting.")
    expect(requests.first).to_contain_text("Reply to the coding agent")
    assert ui.backend.seen("POST", "/api/coding/requests") == [
        {"kind": "reply", "text": "Yes, follow the system setting."}
    ]
    expect(page.locator("#coding-text")).to_have_value("")

    # The view keeps following the agent, and shows nothing twice.
    ui.backend.coding_events.append(
        {"seq": 5, "time": "2026-11-25T10:00:00+00:00", "request_id": "cr-3", "kind": "text",
         "text": "Understood."}
    )  # fmt: skip
    expect(output.locator(".coding-event")).to_have_count(5)
    expect(page.locator("#coding-label")).to_have_text("Ask for a change to the app")
    ui.assert_clean()


def _coding_event(seq: int, kind: str, text: str, request: str = "cr-2") -> dict[str, object]:
    return {
        "seq": seq,
        "time": "2026-11-25T10:00:00+00:00",
        "request_id": request,
        "kind": kind,
        "text": text,
    }


def test_a_request_in_the_chat_shows_what_became_of_it(ui: Session) -> None:
    # A request made in the chat is approved in a window outside the page, and answered some
    # time later. Whoever made it is looking at the chat, so that is where both must show.
    ui.page.clock.set_fixed_time("2026-11-25T09:31:00+00:00")  # the request was made at 9:30
    page = ui.open("#chat/1")
    request = page.locator("#chat-items .change-request")
    expect(request.locator(".state")).to_have_text("waiting for approval")
    expect(request.locator(".request-outcome")).to_have_count(0)

    ui.backend.change_requests[1]["state"] = "approved"
    expect(request.locator(".state")).to_have_text("approved")
    expect(request).to_contain_text("It was sent to the coding agent.")
    outcome = request.locator(".request-outcome")
    expect(outcome).to_contain_text("Nothing from the coding agent yet.")

    # While the agent works, the last thing it said or did; as text, whatever it looks like.
    ui.backend.coding_events.append(_coding_event(5, "status", "Read: /workspace/app/mime.py"))
    expect(outcome).to_contain_text("The coding agent is working")
    expect(outcome.locator(".coding-text")).to_have_text("Read: /workspace/app/mime.py")
    ui.backend.coding_events.append(_coding_event(6, "text", "Looking at **the parser**. " * 20))
    expect(outcome.locator(".coding-text")).to_contain_text("Looking at **the parser**.")
    expect(outcome.locator(".coding-text")).to_contain_text("…")
    expect(outcome.locator("strong")).to_have_count(0)

    # A question is to be answered where the agent's output is.
    ui.backend.coding_events.append(_coding_event(7, "question", "Is no date all right?"))
    expect(outcome).to_contain_text("The coding agent asks:")
    expect(outcome.locator(".coding-text")).to_have_text("Is no date all right?")
    expect(outcome.locator(".request-more")).to_have_text("Reply under App changes")

    # Its answer, and what became of the app.
    ui.backend.coding_events.append(_coding_event(8, "status", "Edit: /workspace/app/mime.py"))
    ui.backend.coding_events.append(
        _coding_event(9, "done", "An empty Date header is now read as no date.")
    )
    ui.backend.coding_events.append(
        _coding_event(10, "status", "The app was updated (triage-app:8).")
    )
    expect(outcome).to_contain_text("The coding agent's answer")
    expect(outcome.locator(".coding-text")).to_have_text(
        "An empty Date header is now read as no date."
    )
    expect(outcome.locator(".request-result")).to_have_text("The app was updated (triage-app:8).")
    expect(outcome).not_to_contain_text("Edit: /workspace")

    # Coming back to the conversation later shows the same.
    page.locator("#nav .nav-item[data-view=activity]").click()
    page.locator("#nav .nav-item[data-view=chat]").click()
    expect(outcome.locator(".request-result")).to_have_text("The app was updated (triage-app:8).")

    outcome.locator(".request-more").click()
    expect(page.locator("#view-coding")).to_be_visible()
    expect(page.locator("#coding-output .coding-event")).to_have_count(10)
    ui.assert_clean()


def test_an_old_request_does_not_claim_that_the_agent_is_yet_to_answer(ui: Session) -> None:
    # What the agent said is kept only while everything runs. Of a request that was approved
    # long ago, nothing may be known any more; that is not "nothing yet".
    ui.backend.change_requests[1]["state"] = "approved"
    page = ui.open("#chat/1")
    request = page.locator("#chat-items .change-request")
    expect(request.locator(".state")).to_have_text("approved")
    page.wait_for_timeout(1500)
    expect(request.locator(".request-outcome")).to_have_count(0)
    # If the agent does say something about it, that is shown.
    ui.backend.coding_events.append(_coding_event(5, "done", "Done at last."))
    expect(request.locator(".request-outcome .coding-text")).to_have_text("Done at last.")
    ui.assert_clean()


def test_a_rejected_request_in_the_chat_says_that_nothing_was_sent(ui: Session) -> None:
    page = ui.open("#chat/1")
    request = page.locator("#chat-items .change-request")
    expect(request.locator(".state")).to_have_text("waiting for approval")
    ui.backend.change_requests[1]["state"] = "rejected"
    expect(request.locator(".state")).to_have_text("rejected")
    expect(request).to_contain_text("It was not sent anywhere.")
    expect(request.locator(".request-outcome")).to_have_count(0)
    ui.assert_clean()


def test_a_request_that_was_changed_before_it_was_approved_shows_what_was_sent(
    ui: Session,
) -> None:
    # The window that asks for the approval lets the user change the text. The chat then
    # shows the text that went to the coding agent, and says that it was changed.
    page = ui.open("#chat/1")
    request = page.locator("#chat-items .change-request")
    expect(request.locator(".state")).to_have_text("waiting for approval")
    before = request.locator(".request-text").inner_text()
    changed = "The search finds nothing for a word with an accent. <b>No names.</b>"
    assert before != changed
    ui.backend.change_requests[1].update(state="approved", edited=True, text=changed)
    expect(request.locator(".state")).to_have_text("approved")
    expect(request.locator(".request-text")).to_have_text(changed)
    expect(request).to_contain_text("You changed the text in the Email Triage window")
    expect(request).to_contain_text("This is what was sent to the coding agent.")
    expect(request.locator("b")).to_have_count(0)
    # Under "App changes" too.
    page.locator("#nav .nav-item[data-view=coding]").click()
    listed = page.locator("#coding-requests .change-request", has_text="No names.")
    expect(listed).to_contain_text("You changed the text in the Email Triage window")
    ui.assert_clean()


def test_a_decision_is_shown_soon_although_the_agent_says_nothing(ui: Session) -> None:
    # The interface asks for the agent's output with a request that waits for some, for up to
    # 25 seconds. A decision is not output, and a rejected request never leads to any: the
    # status, which is asked for every few seconds, is what tells.
    ui.backend.coding_waits = True
    page = ui.open("#chat/1")
    request = page.locator("#chat-items .change-request")
    expect(request.locator(".state")).to_have_text("waiting for approval")
    page.wait_for_timeout(1500)  # the request that waits is under way
    ui.backend.change_requests[1]["state"] = "rejected"
    expect(request.locator(".state")).to_have_text("rejected", timeout=12_000)
    ui.assert_clean()


def test_a_new_request_to_the_coding_agent_is_a_feature_request(ui: Session) -> None:
    ui.backend.coding_events.clear()
    ui.backend.coding_events.append(
        {
            "seq": 1,
            "time": "2026-11-25T10:00:00+00:00",
            "request_id": None,
            "kind": "done",
            "text": "",
        }
    )
    page = ui.open("#coding")
    expect(page.locator("#coding-label")).to_have_text("Ask for a change to the app")
    page.locator("#coding-text").fill("Add a search box.")
    page.locator("#coding-send").click()
    expect(page.locator("#coding-requests .change-request")).to_have_count(3)
    assert ui.backend.seen("POST", "/api/coding/requests") == [
        {"kind": "feature", "text": "Add a search box."}
    ]


def test_the_messages_of_an_operation_can_be_looked_at(ui: Session) -> None:
    page = ui.open("#activity")
    moved = page.locator(".entry", has_text="Moved 3 messages from INBOX to Archive")
    show = moved.get_by_role("button", name="Show the 3 messages")
    expect(show).to_have_attribute("aria-expanded", "false")
    expect(moved.locator(".message-card")).to_have_count(0)
    assert ui.backend.seen("GET", "/api/activity/7/messages") == []
    show.click()
    cards = moved.locator(".message-card")
    expect(cards).to_have_count(2)
    expect(cards.first).to_contain_text("Budget figures")
    expect(moved.locator(".entry-messages")).to_contain_text(
        "1 more is no longer where this left them"
    )
    hide = moved.get_by_role("button", name="Hide the 3 messages")
    expect(hide).to_have_attribute("aria-expanded", "true")
    # A message opens as it does everywhere else.
    cards.first.click()
    expect(page.locator("#viewer .viewer-subject")).to_contain_text("Budget figures")
    hide.click()
    expect(moved.locator(".message-card")).to_have_count(0)
    expect(moved.get_by_role("button", name="Show the 3 messages")).to_be_visible()

    # One whose only message is gone, and one that is about a draft.
    failed = page.locator(".entry", has_text="Moved 1 message from INBOX to Trash")
    failed.get_by_role("button", name="Show the message").click()
    expect(failed.locator(".entry-messages")).to_contain_text(
        "The message is no longer where this left it"
    )
    draft = page.locator(".entry", has_text="Wrote a draft reply")
    draft.get_by_role("button", name="Show the draft").click()
    expect(draft.locator(".message-card")).to_contain_text("Lunch on Thursday?")
    ui.assert_clean()


def test_where_the_wrapper_opens_windows_the_message_of_an_operation_gets_one(
    ui: Session,
) -> None:
    ui.as_in_the_wrapper(windows=True)
    page = ui.open("#activity")

    # One message: the link opens it at once, where it is now, and the list stays as it is.
    draft = page.locator(".entry", has_text="Wrote a draft reply")
    with page.expect_popup() as popup:
        draft.get_by_role("button", name="Show the draft").click()
    assert popup.value.url == f"{ui.url}/message.html#activity/5"
    expect(popup.value.locator(".viewer-subject")).to_have_text("Lunch on Thursday?")
    assert ui.backend.seen("GET", "/api/activity/5/messages") != []
    expect(draft.locator(".message-card")).to_have_count(0)
    expect(draft.get_by_role("button", name="Show the draft")).to_be_visible()
    popup.value.close()

    # One that is gone: the window says so.
    failed = page.locator(".entry", has_text="Moved 1 message from INBOX to Trash")
    with page.expect_popup() as popup:
        failed.get_by_role("button", name="Show the message").click()
    expect(popup.value.locator("#viewer")).to_have_text(
        "The message is no longer where this left it: it was moved or deleted since, "
        "outside this app."
    )
    popup.value.close()

    # Several: they are listed as before, and each opens in a window.
    moved = page.locator(".entry", has_text="Moved 3 messages from INBOX to Archive")
    moved.get_by_role("button", name="Show the 3 messages").click()
    cards = moved.locator(".message-card")
    expect(cards).to_have_count(2)
    with page.expect_popup() as popup:
        cards.first.click()
    assert popup.value.url == f"{ui.url}/message.html#message/key-m1"
    expect(popup.value.locator(".viewer-subject")).to_have_text("Budget figures")
    popup.value.close()
    expect(page.locator("#viewer")).to_be_hidden()
    ui.assert_clean()


def test_the_status_shows_how_far_the_model_has_got_with_new_mail(ui: Session) -> None:
    ui.backend.reading.update(done=3, total=12)
    page = ui.open("#chat")
    status = page.locator("#status-body")
    reading = page.locator("#status-body .work-reading")
    policy = page.locator("#status-body .work-policy")
    bar = page.locator("#reading-progress")
    expect(reading).to_have_text("Reading mail: 3 of 12")
    expect(bar).to_be_visible()
    assert bar.evaluate("bar => [bar.value, bar.max]") == [3, 12]
    expect(bar).to_have_attribute("aria-label", "Progress of the local model reading mail")
    expect(policy).to_be_empty()
    # Both come below the line about the model, whose work they are.
    assert status.evaluate(
        "body => [...body.children].map((child) => child.className.split(' ').pop())"
    ) == ["accounts", "sync", "ok", "work-policy", "work-reading"]

    # The policy is counted on its own. While there is something to do, the status is asked
    # more often than otherwise.
    ui.backend.reading.update(done=4)
    ui.backend.policy_progress.update(done=7, total=30)
    expect(reading).to_have_text("Reading mail: 4 of 12", timeout=3500)
    expect(policy).to_have_text("Applying your policy: 7 of 30")
    applying = page.locator("#policy-progress")
    assert applying.evaluate("bar => [bar.value, bar.max]") == [7, 30]
    expect(applying).to_have_attribute("aria-label", "Progress of applying your policy")

    # What it waits for is said below.
    ui.backend.policy_progress.update(waiting="assistant")
    ui.backend.reading.update(waiting="model")
    expect(policy).to_have_text(
        "Applying your policy: 7 of 30Waiting until the assistant is free", timeout=3500
    )
    expect(reading).to_have_text("Reading mail: 4 of 12Waiting for the local model")

    # A single message is nothing to measure: no bar, and what is being done to it.
    ui.backend.reading.update(done=0, total=1, waiting=None)
    ui.backend.policy_progress.update(done=0, total=1, waiting=None)
    expect(reading).to_have_text("Reading a new message…", timeout=3500)
    expect(policy).to_have_text("Applying your policy to a message…")
    expect(page.locator("#status-body progress")).to_have_count(0)
    ui.backend.reading.update(waiting="model")
    ui.backend.policy_progress.update(waiting="model")
    expect(reading).to_have_text("A new message to readWaiting for the local model", timeout=3500)
    expect(policy).to_have_text("A message to apply your policy toWaiting for the local model")

    # Nothing left: nothing is said.
    ui.backend.reading.update(done=0, total=0, waiting=None)
    ui.backend.policy_progress.update(done=0, total=0, waiting=None)
    expect(reading).to_be_empty(timeout=3500)
    expect(policy).to_be_empty()
    ui.assert_clean()


def test_a_status_that_says_nonsense_about_reading_shows_none_of_it(ui: Session) -> None:
    ui.backend.reading.update(done="7<b>", total=20, waiting="constructor")
    ui.backend.policy_progress.update(done=99, total=20, waiting="<img src=x>")
    page = ui.open("#chat")
    reading = page.locator("#status-body .work-reading")
    policy = page.locator("#status-body .work-policy")
    expect(reading).to_have_text("Reading mail: 0 of 20")
    assert page.locator("#reading-progress").evaluate("bar => [bar.value, bar.max]") == [0, 20]
    # More done than there is, or a total that is no number.
    expect(policy).to_have_text("Applying your policy: 20 of 20")
    ui.backend.reading.update(done=1, total="many")
    expect(reading).to_be_empty(timeout=3500)
    ui.assert_clean()


def test_what_went_wrong_with_the_policy_is_among_the_activity(ui: Session) -> None:
    key = "key-m1"
    ui.backend.policy_notes.append(
        {
            "seq": None, "note": 3, "time": "2026-11-25T10:00:00+00:00", "account": "work",
            "op": "policy", "summary": "Applying your policy to a message", "messages": 1,
            "about": {"from": ui.backend.t("Alex Example"), "subject": ui.backend.t("Invoice")},
            "key": key, "undoable": False, "undone": False,
            "error": ui.backend.t("No reply was drafted, although the policy asks for one"),
        }
    )  # fmt: skip
    ui.backend.policy_notes.append(
        ui.backend.policy_notes[0] | {"note": 4, "messages": 0, "key": None}
    )
    page = ui.open("#activity")
    note = page.locator('#activity-list .entry[data-note="3"]')
    expect(note).to_contain_text("Applying your policy to a message")
    expect(note).to_contain_text("Alex Example")
    expect(note).to_contain_text("Failed: No reply was drafted, although the policy asks for one")
    expect(note).to_have_class(re.compile("has-error"))
    # Not an operation on a mailbox: nothing to undo, and no number of its own.
    expect(note.get_by_role("button", name=re.compile("Undo"))).to_have_count(0)
    assert note.get_attribute("data-seq") is None
    # The message it is about is shown as any other is.
    note.get_by_role("button", name="Show the message").click()
    expect(page.locator("#viewer")).to_be_visible()
    assert ui.backend.seen("GET", f"/api/messages/{key}")
    # A note whose message the app no longer has offers none.
    gone = page.locator('#activity-list .entry[data-note="4"]')
    expect(gone).to_contain_text("Failed: No reply was drafted")
    expect(gone.get_by_role("button")).to_have_count(0)
    # The notes are the newest of the list here, and so at its top.
    first = page.locator("#activity-list .entry").first
    assert first.get_attribute("data-note") == "4"
    ui.assert_clean()


def test_a_model_that_is_still_loading_is_not_reported_as_a_failure(ui: Session) -> None:
    ui.backend.llm.update(available=False, loading=True, model=None)
    page = ui.open("#chat")
    llm = page.locator("#status-body .llm")
    expect(llm).to_contain_text("Local model loading")
    expect(llm.locator(".dot.wait")).to_have_count(1)
    expect(llm.locator(".error-text")).to_have_count(0)
    expect(llm).not_to_contain_text("not available")
    # It is asked more often than usual, so that it is seen to be ready soon after it is.
    ui.backend.llm.update(available=True, loading=False, model="stub-model")
    expect(llm).to_contain_text("Local model ready: stub-model", timeout=3500)

    # Loading for too long, or failing in any other way, is still reported.
    ui.backend.llm.update(available=False, model=None, error="the model server has gone")
    expect(llm).to_contain_text("Local model not available", timeout=8000)
    expect(llm.locator(".error-text")).to_contain_text("the model server has gone")
    # And a model that comes back is seen as soon as one that has loaded.
    ui.backend.llm.update(available=True, model="stub-model", error=None)
    expect(llm).to_contain_text("Local model ready: stub-model", timeout=3500)
    ui.assert_clean()


def test_a_routine_check_for_mail_is_not_shown_unless_it_takes_long(ui: Session) -> None:
    page = ui.open("#chat")
    status = page.locator("#status-body")
    expect(status).to_contain_text("Mail checked")
    page.evaluate(
        """() => {
          window.statusTexts = [];
          new MutationObserver(() => {
            window.statusTexts.push({
              text: document.getElementById("status-body").textContent,
              bars: document.querySelectorAll("#status-body progress").length,
              disabled: document.getElementById("sync-now").disabled,
              at: Date.now(),
            });
          }).observe(document.getElementById("status-body"), { childList: true, subtree: true });
        }"""
    )
    ui.backend.sync_checking = True
    # The page learns of the check with its next request (they are 5 s apart), shows nothing
    # of it for 4 s, and then says that mail is being checked, in words only.
    expect(status).to_contain_text("Checking for mail", timeout=12_000)
    expect(page.locator("#sync-now")).to_be_disabled()
    expect(status).not_to_contain_text("Mail checked")
    seen = page.evaluate("() => window.statusTexts")
    quiet = [entry for entry in seen if "Checking for mail" not in entry["text"]]
    shown = [entry for entry in seen if "Checking for mail" in entry["text"]]
    # While it was not shown, the status was drawn several times (once a second), unchanged.
    assert len(quiet) >= 3, seen
    assert all("Mail checked" in entry["text"] and not entry["disabled"] for entry in quiet), seen
    assert shown[0]["at"] - quiet[1]["at"] >= 2500, seen
    assert all(entry["bars"] == 0 for entry in seen), seen
    # The failure of the last check stays in view meanwhile.
    assert all("did not answer in time" in entry["text"] for entry in quiet), seen

    ui.backend.sync_checking = False
    expect(status).to_contain_text("Mail checked")
    ui.assert_clean()


def test_notices_and_sync(ui: Session) -> None:
    page = ui.open()
    notice = page.locator("#notices .notice")
    expect(notice).to_contain_text("23 messages were moved to the trash within an hour.")
    notice.get_by_role("button", name="Dismiss").click()
    expect(notice).to_have_count(0)

    expect(page.locator("#sync-progress")).to_have_count(0)
    page.locator("#sync-now").click()
    expect(page.locator("#sync-progress")).to_be_visible()
    expect(page.locator("#status-body")).to_contain_text("Fetching mail: 60 of 240")
    expect(page.locator("#sync-now")).to_be_disabled()
    assert ui.backend.seen("POST", "/api/sync") == [{}]
    # The dismissed notice stays dismissed when the status is fetched again.
    expect(notice).to_have_count(0)
    ui.assert_clean()


def test_navigation_keeps_the_place(ui: Session) -> None:
    page = ui.open("#chat/1")
    expect(page.locator(".item-user")).to_have_count(1)
    page.locator("#nav [data-view=activity]").click()
    expect(page.locator("#view-activity")).to_be_visible()
    expect(page.locator("#view-chat")).to_be_hidden()
    assert page.url.endswith("#activity")
    page.locator("#nav [data-view=chat]").click()
    assert page.url.endswith("#chat/1")
    expect(page.locator(".item-user")).to_have_count(1)
    page.locator("#new-conversation").click()
    expect(page.locator("#chat-empty")).to_be_visible()
    expect(page.locator(".item-user")).to_have_count(0)
    page.go_back()
    expect(page.locator(".item-user")).to_have_count(1)
    ui.assert_clean()


def test_the_time_zone_of_the_browser_is_reported(ui: Session) -> None:
    page = ui.open("#chat")
    zone = page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
    assert zone
    page.wait_for_function("true")  # let the request that the page sent on loading go out
    for _ in range(50):
        if ui.backend.time_zone:
            break
        page.wait_for_timeout(100)
    assert ui.backend.time_zone == zone
    ui.assert_clean()


def test_automatic_policy_setting(ui: Session) -> None:
    page = ui.open("#policy")
    box = page.locator("#policy-automatic")
    expect(box).not_to_be_checked()
    box.check()
    expect(box).to_be_checked()
    expect(box).to_be_enabled()
    saved = [body for body in ui.backend.seen("PUT", "/api/settings") if "time_zone" not in body]
    assert saved == [{"apply_policy_automatically": True}]
    assert ui.backend.apply_policy_automatically is True
    # The setting is read back from the backend when the view is opened again.
    page.reload()
    expect(page.locator("#policy-automatic")).to_be_checked()
    ui.assert_clean()
