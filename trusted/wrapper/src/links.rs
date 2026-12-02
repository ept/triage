//! Links that the user may open in the system's browser.
//!
//! The app's window cannot go anywhere but the app (see `view.rs`). When a page in it tries to
//! go to another address, or to open a window on one, the wrapper treats the attempt as a
//! request to open a link: it shows the address in a window of its own, and hands it to the
//! system's browser only if the user says so there. That question is the user's click; what
//! happened in the app's window proves nothing, since a page can pretend that a link was
//! clicked.
//!
//! An address in a link can carry a little data out of the email sandbox, in front of the
//! user. So only ordinary web addresses are offered ([`Link::parse`]), one question is open at
//! a time, and a question cannot be answered with yes in the moment it appears ([`Asking`]).

use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// The longest address that is offered.
pub const MAX_LENGTH: usize = 2000;

/// Why an address is not offered to the user for opening.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Refused {
    /// Not `http://` or `https://`.
    NotAWebAddress,
    TooLong,
    /// Characters that have no place in an address as a web view writes it.
    UnusualCharacters,
    /// `https://name@host/`: the part before the `@` is easily taken for the site.
    NamesAUser,
    /// The host is a number, a name on this machine, or not a name at all.
    NotAPublicName,
}

impl Refused {
    /// The reason, as the end of a sentence that begins "It was not opened, because".
    pub fn reason(self) -> &'static str {
        match self {
            Refused::NotAWebAddress => {
                "only links to web pages (http and https) can be opened from here"
            }
            Refused::TooLong => "its address is too long",
            Refused::UnusualCharacters => "its address contains characters that addresses do not",
            Refused::NamesAUser => {
                "its address has a user name before the name of the site, which is a way of \
                 making one site look like another"
            }
            Refused::NotAPublicName => {
                "it does not lead to a site with an ordinary name (but to a numeric address, or \
                 to this computer)"
            }
        }
    }
}

/// Whether the user is told when this address is refused. That is so for what looks like a
/// link that somebody could have clicked; other attempts to leave the app are just stopped.
pub fn worth_mentioning(url: &str) -> bool {
    let lower = url.get(..8).unwrap_or(url).to_ascii_lowercase();
    ["http://", "https://", "mailto:"]
        .iter()
        .any(|scheme| lower.starts_with(scheme))
}

/// An address that may be shown to the user and, if they agree, opened in their browser.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Link {
    url: String,
    /// Where the host is within `url`.
    host: std::ops::Range<usize>,
}

/// What an address may consist of besides letters and digits (RFC 3986), and `%`.
const PUNCTUATION: &[u8] = b"-._~:/?#[]@!$&'()*+,;=%";
/// Printable characters that web views leave as they are in some places, but which mean
/// nothing special in an address. They are written as `%xx`, which is the same address.
const ENCODED: &[u8] = b"\"<>\\^`{|}";

impl Link {
    /// Checks an address as the web view reported it.
    ///
    /// Only `http` and `https`, to a host with an ordinary domain name: no numeric addresses
    /// and nothing on this machine (where the gateway and the app listen), no user name, and
    /// nothing but printable ASCII (a web view writes other letters in encoded form).
    pub fn parse(url: &str) -> Result<Link, Refused> {
        let scheme = ["https://", "http://"]
            .into_iter()
            .find(|scheme| url.starts_with(scheme))
            .ok_or(Refused::NotAWebAddress)?;
        if url.len() > MAX_LENGTH {
            return Err(Refused::TooLong);
        }
        let rest = &url[scheme.len()..];
        let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
        let (authority, path) = rest.split_at(end);
        if authority.contains('@') {
            return Err(Refused::NamesAUser);
        }
        let host = match authority.rsplit_once(':') {
            Some((host, port)) => {
                let valid = !port.is_empty()
                    && port.len() <= 5
                    && port.bytes().all(|b| b.is_ascii_digit())
                    && port.parse::<u16>().is_ok();
                if !valid {
                    return Err(Refused::NotAPublicName);
                }
                host
            }
            None => authority,
        };
        if !public_name(host) {
            return Err(Refused::NotAPublicName);
        }
        let mut checked = String::with_capacity(url.len());
        checked.push_str(scheme);
        checked.push_str(authority);
        for byte in path.bytes() {
            if byte.is_ascii_alphanumeric() || PUNCTUATION.contains(&byte) {
                checked.push(byte as char);
            } else if ENCODED.contains(&byte) {
                checked.push_str(&format!("%{byte:02X}"));
            } else {
                return Err(Refused::UnusualCharacters);
            }
        }
        if checked.len() > MAX_LENGTH {
            return Err(Refused::TooLong);
        }
        Ok(Link {
            url: checked,
            host: scheme.len()..scheme.len() + host.len(),
        })
    }

    /// The whole address: what is shown, and what is opened.
    pub fn as_str(&self) -> &str {
        &self.url
    }

    /// The name of the site that the address leads to.
    pub fn host(&self) -> &str {
        &self.url[self.host.clone()]
    }

    /// Whether the name has a part in the encoded form in which letters other than the Latin
    /// ones are written (`xn--`). Such a name can look like another one when it is decoded,
    /// which is why it is shown as it is.
    pub fn has_encoded_name(&self) -> bool {
        self.host()
            .split('.')
            .any(|label| label.starts_with("xn--"))
    }
}

/// Whether `host` is a domain name as a web view writes one, of at least two parts, ending in
/// something that can be a top-level domain. That excludes addresses in numbers in all their
/// spellings (`127.0.0.1`, `2130706433`, `0x7f.1`, `[::1]`), and names without a dot.
fn public_name(host: &str) -> bool {
    if host.is_empty() || host.len() > 253 {
        return false;
    }
    let labels: Vec<&str> = host.split('.').collect();
    let label_ok = |label: &&str| {
        !label.is_empty()
            && label.len() <= 63
            && !label.starts_with('-')
            && !label.ends_with('-')
            && label
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    };
    if labels.len() < 2 || !labels.iter().all(label_ok) {
        return false;
    }
    let last = labels[labels.len() - 1];
    let top_level = (last.len() >= 2 && last.bytes().all(|b| b.is_ascii_lowercase()))
        || (last.starts_with("xn--") && last.len() > 4);
    // Names under `localhost` are this machine by definition.
    top_level && last != "localhost"
}

/// The program that opens an address in the user's browser, and whether it is this system's.
#[cfg(target_os = "macos")]
const OPENER: &str = "/usr/bin/open";
#[cfg(not(target_os = "macos"))]
const OPENER: &str = "xdg-open";

/// The command that opens `link` in the system's browser: the address is the only argument,
/// and no shell is involved.
fn command(program: &str, link: &Link) -> Command {
    let mut command = Command::new(program);
    command
        .arg(link.as_str())
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    command
}

/// Opens `link` in the system's browser. Only to be called when the user has just said so in
/// a window of the wrapper's own.
pub fn open(link: &Link) -> Result<(), String> {
    let mut child = command(OPENER, link)
        .spawn()
        .map_err(|error| format!("could not start {OPENER}: {error}"))?;
    // It returns as soon as the browser has been told; nothing is done with how it ended.
    std::thread::spawn(move || {
        child.wait().ok();
    });
    Ok(())
}

/// When the user may be asked about a link, and when their yes counts.
///
/// A page can ask at any moment, as often as it likes, and can time it. So:
///
/// * one question at a time, and what it shows never changes: a request that arrives while a
///   question is open is dropped;
/// * after an answer there is a pause before the next question, so that a second click meant
///   for the first window cannot land on a new one;
/// * a yes that comes sooner after the question appeared than anyone could have read it does
///   not count: the window may have opened under a click that was meant for something else.
#[derive(Debug, Default)]
pub struct Asking {
    asked: Option<Instant>,
    answered: Option<Instant>,
}

impl Asking {
    /// Between an answer and the next question.
    pub const PAUSE: Duration = Duration::from_millis(1500);
    /// Between a question and the earliest yes.
    pub const READING: Duration = Duration::from_millis(800);

    /// Whether a new question may be shown now.
    pub fn may_ask(&self, now: Instant) -> bool {
        self.asked.is_none()
            && self
                .answered
                .is_none_or(|at| now.saturating_duration_since(at) >= Self::PAUSE)
    }

    /// A question has been put on the screen.
    pub fn asked(&mut self, now: Instant) {
        self.asked = Some(now);
    }

    /// Whether a yes that arrives now counts.
    pub fn yes_counts(&self, now: Instant) -> bool {
        self.asked
            .is_some_and(|at| now.saturating_duration_since(at) >= Self::READING)
    }

    /// The question is gone: answered, or its window closed.
    pub fn answered(&mut self, now: Instant) {
        if self.asked.take().is_some() {
            self.answered = Some(now);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ordinary_web_addresses_are_offered_as_they_are() {
        for url in [
            "https://example.org",
            "https://example.org/",
            "http://example.org/",
            "https://www.example.org/a/b.html?x=1&y=2#part",
            "https://example.org:8443/path",
            "https://sub.domain.example.co.uk/~kim/(draft)/a;b=c,d!e*f'g$h+i",
            "https://example.org/%E2%82%AC?q=%20",
            "https://xn--bcher-kva.example/",
            "https://example.xn--p1ai/",
            "https://a-b.example.org/@handle",
            "https://example.org?next=http://other.example/",
            "https://example.org#",
            "https://1.example.org/",
        ] {
            let link = Link::parse(url).unwrap_or_else(|refused| panic!("{url}: {refused:?}"));
            assert_eq!(link.as_str(), url);
        }
    }

    #[test]
    fn the_site_is_the_part_that_decides_where_it_goes() {
        let link = Link::parse("https://www.example.org:8443/login?to=bank.example").unwrap();
        assert_eq!(link.host(), "www.example.org");
        assert!(!link.has_encoded_name());
        let link = Link::parse("http://example.org").unwrap();
        assert_eq!(link.host(), "example.org");
        // A name that would be shown in other letters is shown in its encoded form.
        let link = Link::parse("https://xn--exmple-cua.example/").unwrap();
        assert_eq!(link.host(), "xn--exmple-cua.example");
        assert!(link.has_encoded_name());
        assert!(
            Link::parse("https://www.xn--80ak6aa92e.example/")
                .unwrap()
                .has_encoded_name()
        );
    }

    #[test]
    fn only_web_addresses() {
        for url in [
            "",
            "example.org",
            "//example.org/",
            "mailto:kim@example.org",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "data:text/html,x",
            "ftp://example.org/",
            "about:blank",
            "decision:open",
            "HTTPS://example.org/",
            "Http://example.org/",
            " https://example.org/",
            "https:/example.org/",
            "https:example.org",
            "x-apple.systempreferences:com.apple.preference",
            "tel:+15550100",
        ] {
            assert_eq!(Link::parse(url), Err(Refused::NotAWebAddress), "{url:?}");
        }
    }

    #[test]
    fn nothing_on_this_machine_and_nothing_in_numbers() {
        for url in [
            "http://127.0.0.1/",
            "http://127.0.0.1:8102/_triage/session?token=x",
            "http://localhost/",
            "http://localhost:8102/",
            "http://app.localhost/",
            "http://[::1]/",
            "http://[::1]:8102/",
            "http://[::ffff:127.0.0.1]/",
            "http://2130706433/",
            "http://0x7f.0.0.1/",
            "http://0x7f.1/",
            "http://017700000001/",
            "http://127.1/",
            "http://192.168.1.1/",
            "http://10.0.0.1.example.0x7f/",
            "http://example.123/",
            "http://intranet/",
            "http://example.org./",
            "http://.example.org/",
            "http://example..org/",
            "http://-example.org/",
            "http://example-.org/",
            "http://EXAMPLE.org/",
            "http://example.o/",
            "http://exa_mple.org/",
            "http://exa%6dple.org/",
            "http://example.org%2f.evil.example/",
            "http://example.org\\.evil.example/",
            "http://bücher.example/",
            "http:///example.org/",
            "http://",
            "http://:80/",
            "http://example.org:/",
            "http://example.org:99999/",
            "http://example.org:80:80/",
            "http://example.org:8o/",
            "http://example.xn--/",
        ] {
            assert_eq!(Link::parse(url), Err(Refused::NotAPublicName), "{url:?}");
        }
        let long_label = format!("https://{}.example/", "a".repeat(64));
        assert_eq!(Link::parse(&long_label), Err(Refused::NotAPublicName));
    }

    #[test]
    fn no_user_name_before_the_site() {
        for url in [
            "https://bank.example@evil.example/",
            "https://bank.example:password@evil.example/",
            "https://bank.example%2Flogin@evil.example/",
            "https://@example.org/",
        ] {
            assert_eq!(Link::parse(url), Err(Refused::NamesAUser), "{url:?}");
        }
    }

    #[test]
    fn nothing_that_is_not_printable_ascii() {
        for url in [
            "https://example.org/a b",
            "https://example.org/a\tb",
            "https://example.org/a\nb",
            "https://example.org/a\rhttps://evil.example/",
            "https://example.org/\0",
            "https://example.org/\u{7f}",
            "https://example.org/caf\u{e9}",
            "https://example.org/\u{202e}gpj.exe",
            "https://example.org/?q=\u{1F600}",
        ] {
            assert_eq!(Link::parse(url), Err(Refused::UnusualCharacters), "{url:?}");
        }
    }

    #[test]
    fn characters_without_meaning_are_written_in_encoded_form() {
        let link = Link::parse("https://example.org/a?b=\"c\"|<d>&e={f}^`\\").unwrap();
        assert_eq!(
            link.as_str(),
            "https://example.org/a?b=%22c%22%7C%3Cd%3E&e=%7Bf%7D%5E%60%5C"
        );
        assert_eq!(link.host(), "example.org");
        // Checking the result again changes nothing.
        assert_eq!(Link::parse(link.as_str()).unwrap(), link);
    }

    #[test]
    fn long_addresses_are_refused_whole() {
        let fits = format!("https://example.org/{}", "a".repeat(MAX_LENGTH - 20));
        assert_eq!(fits.len(), MAX_LENGTH);
        assert_eq!(Link::parse(&fits).unwrap().as_str(), fits);
        assert_eq!(Link::parse(&format!("{fits}a")), Err(Refused::TooLong));
        // Also when it only becomes too long by the encoding.
        let grows = format!("https://example.org/{}", "|".repeat(MAX_LENGTH / 2));
        assert_eq!(Link::parse(&grows), Err(Refused::TooLong));
    }

    #[test]
    fn the_user_hears_about_refused_links_but_not_about_everything_else() {
        for url in [
            "http://127.0.0.1/",
            "https://bank.example@evil.example/",
            "HTTPS://example.org/",
            "mailto:kim@example.org",
            "Mailto:kim@example.org",
        ] {
            assert!(worth_mentioning(url), "{url}");
        }
        for url in [
            "",
            "about:blank",
            "javascript:alert(1)",
            "data:text/html,x",
            "blob:http://127.0.0.1:8102/1",
            "file:///etc/passwd",
            "h\u{e9}ttp://x",
        ] {
            assert!(!worth_mentioning(url), "{url}");
        }
    }

    #[test]
    fn the_address_is_the_only_argument_of_the_command() {
        let link = Link::parse("https://example.org/a?b=c&d=$(e);f").unwrap();
        let command = command("opener", &link);
        assert_eq!(command.get_program(), "opener");
        let arguments: Vec<_> = command.get_args().collect();
        assert_eq!(arguments, ["https://example.org/a?b=c&d=$(e);f"]);
    }

    #[test]
    fn one_question_at_a_time_with_a_pause_between() {
        let start = Instant::now();
        let mut asking = Asking::default();
        assert!(asking.may_ask(start));
        asking.asked(start);
        // While it is open, nothing else is asked, however long it stays open.
        assert!(!asking.may_ask(start));
        assert!(!asking.may_ask(start + Duration::from_secs(600)));

        let answer = start + Duration::from_secs(5);
        asking.answered(answer);
        assert!(!asking.may_ask(answer));
        assert!(!asking.may_ask(answer + Asking::PAUSE - Duration::from_millis(1)));
        assert!(asking.may_ask(answer + Asking::PAUSE));

        // Closing a window that is not there changes nothing.
        let mut asking = Asking::default();
        asking.answered(start);
        assert!(asking.may_ask(start));
    }

    #[test]
    fn a_yes_counts_only_once_the_question_could_have_been_read() {
        let start = Instant::now();
        let mut asking = Asking::default();
        // No question, no yes.
        assert!(!asking.yes_counts(start));
        asking.asked(start);
        assert!(!asking.yes_counts(start));
        assert!(!asking.yes_counts(start + Asking::READING - Duration::from_millis(1)));
        assert!(asking.yes_counts(start + Asking::READING));
        asking.answered(start + Asking::READING);
        assert!(!asking.yes_counts(start + Duration::from_secs(60)));
    }
}
