//! The wrapper's own pages: what it shows while starting, the window in which the user
//! approves or refuses a message to the coding agent, and the one that asks before a link is
//! opened in the browser. (The pages for the mail accounts are in `accounts.rs`.)
//!
//! These pages are built here, from fixed markup and escaped text, and are shown in web views
//! of their own in which JavaScript is switched off. Nothing in them comes from the app's web
//! interface except the text that is to be approved, which is shown as text. The buttons are
//! links to addresses of the form `decision:<answer>`; the wrapper sees the attempt to follow
//! one, takes the answer from it, and never loads anything.
//!
//! The text that is to be approved stands in a field in which the user can change it. The
//! button that sends it submits that field as a form, to the address `decision:send`; the
//! text as the user left it is then part of the address (`decision:send?text=...`), which is
//! where the wrapper takes it from. That text is the user's own, typed into this window; it
//! is held to the same rules as a text from the app before anything is sent (the gateway
//! applies them when the decision is recorded).

use crate::accounts::decode;
use crate::links::Link;

/// Escapes text for use in HTML, in element content and in attribute values.
pub fn escape(text: &str) -> String {
    let mut escaped = String::with_capacity(text.len() + text.len() / 8);
    for c in text.chars() {
        match c {
            '&' => escaped.push_str("&amp;"),
            '<' => escaped.push_str("&lt;"),
            '>' => escaped.push_str("&gt;"),
            '"' => escaped.push_str("&quot;"),
            '\'' => escaped.push_str("&#39;"),
            // Not valid in HTML, and of no use in a text that a person is to read.
            '\0' => escaped.push('\u{FFFD}'),
            c => escaped.push(c),
        }
    }
    escaped
}

/// What the user chose in one of the wrapper's windows: the first two belong to the approval
/// window, the other two to the window that asks about a link. A window only acts on its own.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Decision {
    Send,
    DoNotSend,
    Open,
    DoNotOpen,
}

/// The decision that an address stands for, if it is one of those that the wrapper's pages
/// lead to. Anything else is not a decision. To send is a decision only together with the
/// text that is to be sent (see [`text_to_send`]).
pub fn decision_from_url(url: &str) -> Option<Decision> {
    match url {
        "decision:do-not-send" => Some(Decision::DoNotSend),
        "decision:open" => Some(Decision::Open),
        "decision:do-not-open" => Some(Decision::DoNotOpen),
        _ => text_to_send(url).map(|_| Decision::Send),
    }
}

/// More than the form of the approval page can produce: its field takes
/// [`MAX_APPROVED_CHARACTERS`], each of which is at most twelve bytes in an address.
const MAX_SEND_ADDRESS: usize = 256 * 1024;

/// The text that the user approved, from the address that the form of the approval page
/// leads to: `decision:send?text=<the text>`, with the text as a form encodes it. Line ends
/// are as the form sends them; nothing about the text is checked here.
pub fn text_to_send(url: &str) -> Option<String> {
    if url.len() > MAX_SEND_ADDRESS {
        return None;
    }
    let fields = decode(url.strip_prefix("decision:send?")?)?;
    match fields.as_slice() {
        [(name, text)] if name == "text" => Some(text.clone()),
        _ => None,
    }
}

/// The most characters that the gateway takes in a message for the coding agent. The field
/// on the approval page takes no more; the gateway is what enforces it.
pub const MAX_APPROVED_CHARACTERS: usize = 4000;

const STYLE: &str = "
:root { color-scheme: light dark; }
body { font: 14px/1.5 -apple-system, system-ui, sans-serif; margin: 0; padding: 24px;
       background: Canvas; color: CanvasText; }
h1 { font-size: 17px; margin: 0 0 12px; }
p { margin: 0 0 12px; max-width: 64em; }
pre { font: 13px/1.5 ui-monospace, Menlo, monospace; white-space: pre-wrap;
      overflow-wrap: anywhere; border: 1px solid GrayText; border-radius: 6px;
      padding: 12px; margin: 0 0 16px; max-height: 55vh; overflow: auto; }
textarea { font: 13px/1.5 ui-monospace, Menlo, monospace; display: block; width: 100%;
           box-sizing: border-box; min-height: 6em; resize: none; border: 1px solid GrayText;
           border-radius: 6px; padding: 12px; margin: 0 0 16px; background: Canvas;
           color: CanvasText; }
/* The approval page fills its window: the field takes the room that is left, so that the
   buttons below it are in sight whatever else the page says. */
.fill { display: flex; flex-direction: column; height: calc(100vh - 48px); }
.fill form { margin: 0; flex: 1; min-height: 0; display: flex; flex-direction: column; }
.fill textarea { flex: 1; }
.buttons { display: flex; gap: 12px; justify-content: flex-end; align-items: center; }
.button { font: inherit; text-decoration: none; padding: 6px 18px; border-radius: 6px;
          border: 1px solid GrayText; color: CanvasText; background: Canvas; cursor: pointer; }
.button.default { background: Highlight; color: HighlightText; border-color: Highlight; }
.note { color: GrayText; }
.site { font-size: 20px; font-weight: 600; overflow-wrap: anywhere; }
.error { color: #c0392b; font-weight: 600; }
";

pub(crate) fn page(title: &str, body: &str) -> String {
    // No scripts and nothing from anywhere else, whatever the body contains.
    format!(
        "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">\n\
         <meta http-equiv=\"Content-Security-Policy\" \
         content=\"default-src 'none'; style-src 'unsafe-inline'\">\n\
         <title>{}</title>\n<style>{STYLE}</style></head>\n<body>\n{body}\n</body></html>\n",
        escape(title)
    )
}

/// The page that asks whether a message may be sent to the coding agent. `what` describes the
/// kind of message ("a request for a change to the app"); `text` is the message as it would
/// be sent, in a field in which the user can change it. `problem`, if there is one, says why
/// the text that the user approved a moment ago could not be sent; `text` is then that text.
pub fn approval_page(what: &str, text: &str, problem: Option<&str>) -> String {
    let characters = text.chars().count();
    let problem = match problem {
        Some(problem) => format!(
            "<p class=\"error\">Not sent: {}. This is the text as you left it; change it and \
             send it again, or do not send it.</p>\n",
            escape(problem)
        ),
        None => String::new(),
    };
    page(
        "Send this to the coding agent?",
        &format!(
            "<div class=\"fill\">\n\
             <h1>The app wants to send {} to the coding agent</h1>\n\
             <p>If you approve, the text below leaves this computer and is sent to a remote \
             model. Check that it contains nothing from your email that you want to keep \
             private. You can change the text here: what is sent is the text as you leave \
             it. Scroll to the end before you decide.</p>\n{problem}\
             <form method=\"get\" action=\"decision:send\">\n\
             <textarea name=\"text\" maxlength=\"{MAX_APPROVED_CHARACTERS}\" \
             autocomplete=\"off\" autocapitalize=\"off\" spellcheck=\"false\">\n{}</textarea>\n\
             <p class=\"note\">{characters} characters as shown; at most \
             {MAX_APPROVED_CHARACTERS} can be sent. Closing this window does not send it.</p>\n\
             <div class=\"buttons\">\
             <a class=\"button default\" href=\"decision:do-not-send\">Do not send</a>\
             <button class=\"button\" type=\"submit\">Send</button></div>\n</form>\n</div>",
            escape(what),
            // The line end after the opening tag is not part of the text: a field drops one
            // there, and so a text that begins with one keeps it.
            escape(text)
        ),
    )
}

/// The page that asks whether a link may be opened in the system's browser. It shows the name
/// of the site on its own, since that is what decides where the link goes, and then the whole
/// address, which is exactly what is opened.
pub fn link_page(link: &Link) -> String {
    let encoded = if link.has_encoded_name() {
        "<p class=\"error\">This name is written in the encoded form (xn--) that stands for \
         letters other than the Latin ones. Names like this are sometimes made to look like \
         the name of another site.</p>\n"
    } else {
        ""
    };
    page(
        "Open this link in your browser?",
        &format!(
            "<h1>Open this link in your browser?</h1>\n\
             <p>It leads to the site</p>\n\
             <p class=\"site\">{}</p>\n{encoded}\
             <p>The whole address, which that site is sent when you open the link:</p>\n\
             <pre>{}</pre>\n\
             <p class=\"note\">{} characters. An address can carry information out of your \
             mail. Do not open the link if you did not just click one, or if this is not \
             the site you expected.</p>\n\
             <div class=\"buttons\">\
             <a class=\"button default\" href=\"decision:do-not-open\">Do not open</a>\
             <a class=\"button\" href=\"decision:open\">Open in browser</a></div>",
            escape(link.host()),
            escape(link.as_str()),
            link.as_str().chars().count()
        ),
    )
}

/// How much of an address that is not opened is shown.
const SHOWN_OF_A_REFUSED_ADDRESS: usize = 600;

/// The page that says that a link was not opened, and why (`reason` ends the sentence "It was
/// not opened, because"). The address is shown as text, so that the user can see what it was.
pub fn refused_link_page(url: &str, reason: &str) -> String {
    let mut shown: String = url.chars().take(SHOWN_OF_A_REFUSED_ADDRESS).collect();
    if shown.len() < url.len() {
        shown.push_str(" ...");
    }
    page(
        "This link was not opened",
        &format!(
            "<h1>This link was not opened</h1>\n\
             <p>The app asked to open a link in your browser. It was not opened, because \
             {}.</p>\n\
             <pre>{}</pre>\n\
             <div class=\"buttons\">\
             <a class=\"button default\" href=\"decision:do-not-open\">Close</a></div>",
            escape(reason),
            escape(&shown)
        ),
    )
}

/// How far the wrapper has got, for the heading of the status page.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Phase {
    Starting,
    /// The app has been shown.
    Running,
    Stopping,
}

/// The page that is shown while everything is starting, and when something has failed.
pub fn status_page(phase: Phase, lines: &[String], error: Option<&str>) -> String {
    let log = lines
        .iter()
        .map(|line| escape(line))
        .collect::<Vec<_>>()
        .join("\n");
    let heading = match (phase, error) {
        (Phase::Stopping, _) => "Stopping Email Triage ...",
        (Phase::Starting, Some(_)) => "Email Triage could not be started",
        (Phase::Starting, None) => "Starting Email Triage ...",
        (Phase::Running, Some(_)) => "Email Triage has stopped",
        (Phase::Running, None) => "Email Triage is running",
    };
    let problem = match error {
        Some(error) => format!("<p class=\"error\">{}</p>\n", escape(error)),
        None => String::new(),
    };
    // The accounts can be changed while nothing runs: a wrong password may be why.
    let accounts = match phase {
        Phase::Stopping => "",
        _ => {
            "\n<p><a href=\"accounts:list\">Mail accounts ...</a> &nbsp; \
             <a href=\"model:show\">Local model ...</a></p>"
        }
    };
    page(
        heading,
        &format!("<h1>{heading}</h1>\n{problem}<pre>{log}</pre>{accounts}"),
    )
}

/// The page that shows a warning from the gateway.
pub fn warning_page(text: &str) -> String {
    page(
        "Warning",
        &format!(
            "<h1>Warning</h1>\n<p class=\"error\">{}</p>\n\
             <p>If you did not ask for this, quit Email Triage now; that stops the app. \
             Messages in the trash can be moved back in your mail program.</p>",
            escape(text)
        ),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The body of the page without its fixed head.
    fn body(page: &str) -> &str {
        page.split_once("<body>").unwrap().1
    }

    #[test]
    fn markup_in_the_text_is_shown_and_not_obeyed() {
        let hostile = "</textarea></form><script>alert(1)</script><a href=\"decision:send\">x</a>\
                       <img src='http://evil.example/?q' onerror=x>&lt;&amp;\0";
        let page = approval_page("a bug report", hostile, None);
        let shown = body(&page);
        // The only elements are the fixed ones: nothing in the text opened or closed one.
        // (Two divs, h1, p, form, textarea, p, a link and a button, each opened and closed;
        // then </body></html>.)
        assert_eq!(shown.matches('<').count(), 2 * 9 + 2, "{shown}");
        assert_eq!(shown.matches("<a ").count(), 1);
        assert_eq!(shown.matches("<form ").count(), 1);
        assert_eq!(shown.matches("<textarea ").count(), 1);
        assert_eq!(shown.matches("<button ").count(), 1);
        assert_eq!(
            shown.matches("decision:send").count(),
            2,
            "once as where the form leads, once as text"
        );
        assert_eq!(shown.matches("action=\"decision:send\"").count(), 1);
        assert!(shown.contains(
            "&lt;/textarea&gt;&lt;/form&gt;&lt;script&gt;alert(1)&lt;/script&gt;\
             &lt;a href=&quot;decision:send&quot;"
        ));
        assert!(shown.contains("onerror=x&gt;&amp;lt;&amp;amp;\u{FFFD}</textarea>"));
        // The kind of message is escaped as well, although it comes from a fixed list, and
        // so is the reason for which a text was not sent, which comes from the gateway.
        let page = approval_page("<b>", "x", Some("<i>too long</i>"));
        assert!(page.contains("send &lt;b&gt; to"));
        assert!(page.contains("Not sent: &lt;i&gt;too long&lt;/i&gt;."));
    }

    #[test]
    fn the_whole_text_is_on_the_page_with_its_length_and_can_be_changed() {
        let text = format!("first line\n{}\nlast line", "x".repeat(5000));
        let page = approval_page("a request for a change to the app", &text, None);
        // In a field, after the line end that a field drops.
        assert!(page.contains(&format!(
            "<textarea name=\"text\" maxlength=\"4000\" autocomplete=\"off\" \
             autocapitalize=\"off\" spellcheck=\"false\">\n{text}</textarea>"
        )));
        assert!(page.contains("5021 characters as shown; at most 4000 can be sent."));
        assert!(page.contains("what is sent is the text as you leave it"));
        assert!(!page.contains("class=\"error\""));
        // Refusing is the button that stands out, and needs no form.
        assert!(page.contains("<a class=\"button default\" href=\"decision:do-not-send\">"));
        assert!(page.contains("<button class=\"button\" type=\"submit\">Send</button>"));
        // A text that begins with a line end keeps it.
        assert!(approval_page("a message", "\nx", None).contains("false\">\n\nx</textarea>"));
    }

    #[test]
    fn the_text_to_send_is_the_one_field_of_the_form() {
        // As a browser encodes a form: a space as +, a line end as CR LF, the rest as UTF-8.
        let url = "decision:send?text=Please+add%0D%0Aa+button+%26+a+caf%C3%A9+%2B+1%3D1";
        assert_eq!(
            text_to_send(url).as_deref(),
            Some("Please add\r\na button & a café + 1=1")
        );
        assert_eq!(decision_from_url(url), Some(Decision::Send));
        assert_eq!(text_to_send("decision:send?text=").as_deref(), Some(""));
        for other in [
            "decision:send",
            "decision:send?",
            "decision:send?text",
            "decision:send?other=x",
            "decision:send?text=a&text=b",
            "decision:send?text=a&more=b",
            "decision:send?text=%zz",
            "decision:send?text=%ff",
            "decision:do-not-send?text=a",
            "decision:open?text=a",
            "decision:send#text=a",
            "decision://send?text=a",
            "Decision:send?text=a",
        ] {
            assert_eq!(text_to_send(other), None, "{other:?}");
        }
        let long = format!("decision:send?text={}", "x".repeat(MAX_SEND_ADDRESS));
        assert_eq!(text_to_send(&long), None);
        assert_eq!(decision_from_url(&long), None);
        // Everything that the field can hold comes through: 4000 characters of four bytes.
        let most = format!("decision:send?text={}", "%F0%9F%99%82".repeat(4000));
        assert_eq!(text_to_send(&most).unwrap().chars().count(), 4000);
    }

    #[test]
    fn no_page_can_run_scripts_or_load_anything() {
        for page in [
            approval_page("a message", "text", Some("it <failed>")),
            status_page(
                Phase::Starting,
                &["one".into(), "<two>".into()],
                Some("it <failed>"),
            ),
            warning_page("<40> messages"),
            refused_link_page("mailto:<two>@example.org", "it <failed>"),
            link_page(&Link::parse("https://example.org/<two>").unwrap()),
        ] {
            assert!(page.contains("content=\"default-src 'none'; style-src 'unsafe-inline'\""));
            assert!(!page.contains("<script"));
            // No address on any page is something that the page would load or go to.
            assert!(!page.contains("src="));
            assert_eq!(
                page.matches("href=").count(),
                page.matches("href=\"decision:").count()
                    + page.matches("href=\"accounts:list\"").count()
                    + page.matches("href=\"model:show\"").count()
            );
            // The one form leads to a decision, which is taken from the address and never
            // loaded.
            assert_eq!(
                page.matches("action=").count(),
                page.matches("action=\"decision:send\"").count()
            );
            assert!(
                !page.contains("<two>") && !page.contains("<failed>") && !page.contains("<40>")
            );
        }
    }

    #[test]
    fn only_the_fixed_addresses_are_decisions() {
        assert_eq!(
            decision_from_url("decision:send?text=x"),
            Some(Decision::Send)
        );
        assert_eq!(
            decision_from_url("decision:do-not-send"),
            Some(Decision::DoNotSend)
        );
        assert_eq!(decision_from_url("decision:open"), Some(Decision::Open));
        assert_eq!(
            decision_from_url("decision:do-not-open"),
            Some(Decision::DoNotOpen)
        );
        for other in [
            "decision:open ",
            "decision:Open",
            "decision:open?https://example.org/",
            "decision:open#",
            // To send is a decision only with the text that is to be sent.
            "decision:send",
            "decision:send ",
            "decision:Send",
            "decision:send?x",
            "decision://send",
            "",
            "about:blank",
        ] {
            assert_eq!(decision_from_url(other), None, "{other:?}");
        }
    }

    #[test]
    fn the_link_page_shows_the_site_and_the_whole_address() {
        let address = "https://login.example.org:8443/a?next=https://bank.example/&x=<b>";
        let link = Link::parse(address).unwrap();
        let page = link_page(&link);
        assert!(page.contains("<p class=\"site\">login.example.org</p>"));
        assert!(page.contains(
            "<pre>https://login.example.org:8443/a?next=https://bank.example/&amp;x=%3Cb%3E</pre>"
        ));
        assert!(page.contains(&format!("{} characters.", link.as_str().len())));
        // Not opening is the button that stands out; the address is on no button.
        assert!(page.contains("<a class=\"button default\" href=\"decision:do-not-open\">"));
        assert!(page.contains("<a class=\"button\" href=\"decision:open\">"));
        assert_eq!(page.matches("<a ").count(), 2);
        assert!(!page.contains("xn--"));

        let page = link_page(&Link::parse("https://xn--exmple-cua.example/").unwrap());
        assert!(page.contains("<p class=\"site\">xn--exmple-cua.example</p>"));
        assert!(page.contains("encoded form (xn--)"));
    }

    #[test]
    fn a_refused_link_is_shown_as_text_with_the_reason_and_cannot_be_opened() {
        let page = refused_link_page(
            "https://bank.example@evil.example/<b>",
            "its address has a user name",
        );
        assert!(page.contains("because its address has a user name.</p>"));
        assert!(page.contains("<pre>https://bank.example@evil.example/&lt;b&gt;</pre>"));
        assert_eq!(page.matches("<a ").count(), 1);
        assert!(!page.contains("decision:open"));

        // However long the address is, the page stays small.
        let long = format!("http://127.0.0.1/{}", "é".repeat(5000));
        let page = refused_link_page(&long, "reason");
        assert!(page.contains(&format!("{} ...</pre>", "é".repeat(600 - 17))));
        assert!(page.len() < 4000, "{}", page.len());
    }

    #[test]
    fn the_status_page_shows_progress_and_failure() {
        let page = status_page(Phase::Starting, &["Starting the gateway ...".into()], None);
        assert!(page.contains("<h1>Starting Email Triage ...</h1>"));
        assert!(page.contains("<pre>Starting the gateway ...</pre>"));
        let page = status_page(
            Phase::Starting,
            &[],
            Some("the gateway image has not been built"),
        );
        assert!(page.contains("could not be started"));
        assert!(page.contains("<p class=\"error\">the gateway image has not been built</p>"));

        // Something that goes wrong later is not a failure to start.
        let page = status_page(Phase::Running, &[], Some("The gateway has stopped"));
        assert!(page.contains("<h1>Email Triage has stopped</h1>"));
        assert!(!page.contains("could not be started"));
        assert!(page.contains("<a href=\"accounts:list\">"));
        let page = status_page(Phase::Stopping, &["Stopping ...".into()], None);
        assert!(page.contains("<h1>Stopping Email Triage ...</h1>"));
        assert!(!page.contains("<a "));
    }
}
