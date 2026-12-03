//! The window in which the user adds, changes and removes IMAP accounts.
//!
//! Like the wrapper's other pages (see `pages.rs`), these are built here from fixed markup and
//! escaped text, and shown in a web view of their own in which JavaScript is switched off.
//! Their links and forms lead to addresses of the form `accounts:<what>?<fields>`. Nothing is
//! ever loaded from such an address: the wrapper sees the attempt to go there, takes the
//! request from the address ([`respond`]), and shows the page that answers it.
//!
//! The app's window has no part in this. It cannot reach these pages, and an address like
//! these that it tries to go to is stopped like any other (see `view.rs`).
//!
//! A password that is entered goes from the form to the secret store and the gateway. No page
//! ever shows a stored password, or fills one into a form.

use std::path::Path;

use serde_json::Value;
use triage_host::accounts::{self, Entry};
use triage_host::run::load_accounts;
use triage_host::secrets::SecretStore;

use crate::pages::{escape, page};

/// The address that shows the list of accounts; where the window starts.
pub const LIST: &str = "accounts:list";
/// More than a form of these pages can produce.
const MAX_REQUEST: usize = 8192;

/// What the user asked for on one of these pages.
#[derive(Clone, Debug, PartialEq, Eq)]
enum Request {
    List,
    New,
    Edit(String),
    /// The form, and the id of the account that it changes (none for a new account).
    Save(Entry, Option<String>),
    Remove(String),
    RemoveConfirmed(String),
}

/// Decodes the fields of a submitted form (`a=b&c=d`, with `+` for a space and `%xx` for
/// other bytes). Anything that is not well-formed, or not text, is no form at all.
pub(crate) fn decode(query: &str) -> Option<Vec<(String, String)>> {
    fn part(text: &str) -> Option<String> {
        let mut bytes = Vec::with_capacity(text.len());
        let mut rest = text.as_bytes();
        while let Some((&byte, tail)) = rest.split_first() {
            rest = tail;
            match byte {
                b'+' => bytes.push(b' '),
                b'%' => {
                    let hex = rest.get(..2)?;
                    if !hex.iter().all(u8::is_ascii_hexdigit) {
                        return None;
                    }
                    let hex = std::str::from_utf8(hex).ok()?;
                    bytes.push(u8::from_str_radix(hex, 16).ok()?);
                    rest = &rest[2..];
                }
                byte => bytes.push(byte),
            }
        }
        String::from_utf8(bytes).ok()
    }
    if query.is_empty() {
        return Some(Vec::new());
    }
    query
        .split('&')
        .map(|pair| {
            let (name, value) = pair.split_once('=')?;
            Some((part(name)?, part(value)?))
        })
        .collect()
}

/// Writes text so that it can stand in an address as the value of a field.
pub(crate) fn encode(text: &str) -> String {
    let mut encoded = String::with_capacity(text.len());
    for byte in text.bytes() {
        if byte.is_ascii_alphanumeric() || b"-._~".contains(&byte) {
            encoded.push(byte as char);
        } else {
            encoded.push_str(&format!("%{byte:02X}"));
        }
    }
    encoded
}

/// The request that an address stands for, if it is one of these pages'.
fn parse(url: &str) -> Option<Request> {
    if url.len() > MAX_REQUEST {
        return None;
    }
    let rest = url.strip_prefix("accounts:")?;
    let (what, query) = rest.split_once('?').unwrap_or((rest, ""));
    let fields = decode(query)?;
    // The value of a field: `Err` if it is given twice, which these pages never send.
    let field = |name: &str| -> Result<Option<String>, ()> {
        let mut values = fields.iter().filter(|(field, _)| field == name);
        match (values.next(), values.next()) {
            (value, None) => Ok(value.map(|(_, value)| value.clone())),
            (_, Some(_)) => Err(()),
        }
    };
    // A form sends each of its fields, also the empty ones.
    let sent = |name: &str| field(name).ok().flatten();
    let id = || sent("id").filter(|id| !id.is_empty());
    Some(match what {
        "list" => Request::List,
        "new" => Request::New,
        "edit" => Request::Edit(id()?),
        "remove" => Request::Remove(id()?),
        "removed" => Request::RemoveConfirmed(id()?),
        "save" => {
            // Only the form that changes an account says which one.
            let original = field("original").ok()?.filter(|id| !id.is_empty());
            let entry = Entry {
                id: sent("id")?,
                address: sent("address")?,
                display_name: sent("display_name")?,
                host: sent("host")?,
                port: sent("port")?,
                security: sent("security")?,
                username: sent("username")?,
                password: sent("password")?,
            };
            Request::Save(entry, original)
        }
        _ => return None,
    })
}

/// The page that answers the request in `url`, or `None` if it is not an address of these
/// pages. `data` is the data directory, `store` holds the accounts.
pub fn respond(data: &Path, store: &dyn SecretStore, url: &str) -> Option<String> {
    let request = parse(url)?;
    Some(answer(data, store, request).unwrap_or_else(|error| failure_page(&error)))
}

fn answer(data: &Path, store: &dyn SecretStore, request: Request) -> Result<String, String> {
    let mut list = load_accounts(store)?;
    let gone = |id: &str| format!("There is no account \"{id}\" any more.");
    Ok(match request {
        Request::List => list_page(&list, None),
        Request::New => form_page(&Entry::default(), None, None),
        Request::Edit(id) => match accounts::find(&list, &id) {
            Some(account) => form_page(&entry_of(account), Some(&id), None),
            None => list_page(&list, Some(&gone(&id))),
        },
        Request::Remove(id) => match accounts::find(&list, &id) {
            Some(account) => remove_page(account),
            None => list_page(&list, Some(&gone(&id))),
        },
        Request::RemoveConfirmed(id) => {
            if !accounts::remove(&mut list, &id) {
                return Ok(list_page(&list, Some(&gone(&id))));
            }
            let applied = accounts::save(data, store, &list)?;
            let notice = format!("Removed \"{id}\". {}", accounts::outcome(&applied));
            list_page(&list, Some(&notice))
        }
        Request::Save(mut entry, original) => {
            let again = |entry: &Entry, error: &str| {
                // The password is not put back into the form.
                Ok(form_page(entry, original.as_deref(), Some(error)))
            };
            let existing = match &original {
                Some(id) => {
                    // The short name of an account does not change.
                    entry.id = id.clone();
                    match accounts::find(&list, id) {
                        Some(account) => Some(account.clone()),
                        None => return Ok(list_page(&list, Some(&gone(id)))),
                    }
                }
                None if accounts::find(&list, entry.id.trim()).is_some() => {
                    return again(
                        &entry,
                        "There is already an account with this short name. Choose another \
                         one, or change that account.",
                    );
                }
                None => None,
            };
            let account = match accounts::build(&entry, existing.as_ref()) {
                Ok(account) => account,
                Err(error) => return again(&entry, &error),
            };
            let mut changed = list.clone();
            accounts::put(&mut changed, account);
            match accounts::save(data, store, &changed) {
                Ok(applied) => list_page(&changed, Some(&accounts::outcome(&applied))),
                // For instance: the running gateway looked at it and said no.
                Err(error) => return again(&entry, &error),
            }
        }
    })
}

/// What the form shows for an account that exists: everything but its credentials.
fn entry_of(account: &Value) -> Entry {
    let text = |name: &str| account[name].as_str().unwrap_or_default().to_string();
    Entry {
        id: text("id"),
        address: text("address"),
        display_name: text("display_name"),
        host: text("host"),
        port: account["port"]
            .as_u64()
            .map(|port| port.to_string())
            .unwrap_or_default(),
        security: text("security"),
        username: text("username"),
        password: String::new(),
    }
}

pub(crate) const STYLE: &str = "<style>
table { border-collapse: collapse; width: 100%; margin: 0 0 16px; }
th, td { text-align: left; padding: 6px 12px 6px 0; border-bottom: 1px solid GrayText;
         overflow-wrap: break-word; }
th { font-weight: 600; white-space: nowrap; }
td.actions { white-space: nowrap; text-align: right; padding-right: 0; }
td.actions a { margin-left: 12px; }
label { display: block; margin: 0 0 12px; }
label span { display: block; margin: 0 0 3px; }
input[type=text], input[type=password], select { font: inherit; width: 100%;
  box-sizing: border-box; padding: 5px 8px; border: 1px solid GrayText; border-radius: 6px;
  background: Field; color: FieldText; }
input[readonly] { color: GrayText; }
.row { display: flex; gap: 12px; }
.row label { flex: 1; }
button { font: inherit; padding: 6px 18px; border-radius: 6px; border: 1px solid Highlight;
         background: Highlight; color: HighlightText; }
button.plain { background: Canvas; color: CanvasText; border-color: GrayText; }
.notice { border: 1px solid GrayText; border-radius: 6px; padding: 8px 12px; }
</style>\n";

/// What the window shows until the first answer is there (reading the keychain can take a
/// moment, and may ask the user).
pub fn waiting_page() -> String {
    page(
        "Mail accounts",
        "<h1>Mail accounts</h1>\n<p class=\"note\">Reading the accounts ...</p>",
    )
}

fn list_page(list: &[Value], notice: Option<&str>) -> String {
    let notice = notice
        .map(|notice| format!("<p class=\"notice\">{}</p>\n", escape(notice)))
        .unwrap_or_default();
    let rows: String = list
        .iter()
        .map(|account| {
            let text = |name: &str| escape(account[name].as_str().unwrap_or("?"));
            let id = account["id"].as_str().unwrap_or_default();
            let login = match account["auth"]["type"].as_str() {
                Some("password") => "password",
                Some("oauth2") => "OAuth",
                _ => "?",
            };
            format!(
                "<tr><td>{}</td><td>{}</td><td>{}:{}</td><td>{login}</td>\
                 <td class=\"actions\"><a href=\"accounts:edit?id={id}\">Change</a>\
                 <a href=\"accounts:remove?id={id}\">Remove</a></td></tr>\n",
                text("id"),
                text("address"),
                text("host"),
                escape(&account["port"].to_string()),
                id = escape(&encode(id)),
            )
        })
        .collect();
    let table = if list.is_empty() {
        "<p>No accounts yet.</p>\n".to_string()
    } else {
        format!(
            "<table>\n<tr><th>Short name</th><th>Address</th><th>Server</th><th>Login</th>\
             <th></th></tr>\n{rows}</table>\n"
        )
    };
    page(
        "Mail accounts",
        &format!(
            "{STYLE}<h1>Mail accounts</h1>\n{notice}{table}\
             <div class=\"buttons\"><a class=\"button default\" href=\"accounts:new\">\
             Add an account</a></div>"
        ),
    )
}

fn form_page(entry: &Entry, original: Option<&str>, error: Option<&str>) -> String {
    let error = error
        .map(|error| format!("<p class=\"error\">{}</p>\n", escape(error)))
        .unwrap_or_default();
    let (heading, id_field, password_hint) = match original {
        Some(id) => (
            format!("Change the account \"{id}\""),
            format!(
                "<input type=\"hidden\" name=\"original\" value=\"{0}\">\
                 <input type=\"hidden\" name=\"id\" value=\"{0}\">",
                escape(id)
            ),
            "Leave empty to keep the one that is stored.",
        ),
        None => (
            "Add an account".to_string(),
            format!(
                "<label><span>Short name for the account (a-z, 0-9, -), for instance \
                 \"work\"</span><input type=\"text\" name=\"id\" value=\"{}\" \
                 maxlength=\"32\"></label>",
                escape(&entry.id)
            ),
            "For Gmail, an app password.",
        ),
    };
    let field = |label: &str, name: &str, value: &str| {
        format!(
            "<label><span>{label}</span><input type=\"text\" name=\"{name}\" value=\"{}\" \
             autocomplete=\"off\" autocapitalize=\"off\" spellcheck=\"false\"></label>",
            escape(value)
        )
    };
    let selected = |value: &str| {
        if entry.security == value {
            " selected"
        } else {
            ""
        }
    };
    let port = if entry.port.is_empty() {
        "993"
    } else {
        &entry.port
    };
    page(
        &heading,
        &format!(
            "{STYLE}<h1>{}</h1>\n{error}\
             <form method=\"get\" action=\"accounts:save\">\n{id_field}\n\
             {}\n{}\n\
             <div class=\"row\">{}\n{}\n\
             <label><span>Security</span><select name=\"security\">\
             <option value=\"tls\"{}>TLS</option>\
             <option value=\"starttls\"{}>STARTTLS</option></select></label></div>\n\
             {}\n\
             <label><span>Password. {password_hint}</span>\
             <input type=\"password\" name=\"password\" autocomplete=\"off\"></label>\n\
             <p class=\"note\">The password is kept in your keychain and given to the \
             gateway, which logs in with it. The app does not get to see it.</p>\n\
             <div class=\"buttons\"><a class=\"button\" href=\"accounts:list\">Cancel</a>\
             <button type=\"submit\">Save</button></div>\n</form>",
            escape(&heading),
            field("Email address", "address", &entry.address),
            field(
                "Your name, as it should appear in drafts (optional)",
                "display_name",
                &entry.display_name
            ),
            field("IMAP server", "host", &entry.host),
            field("Port", "port", port),
            selected("tls"),
            selected("starttls"),
            field(
                "User name (if it is not the email address)",
                "username",
                &entry.username
            ),
        ),
    )
}

fn remove_page(account: &Value) -> String {
    let id = account["id"].as_str().unwrap_or_default();
    page(
        "Remove this account?",
        &format!(
            "{STYLE}<h1>Remove the account \"{}\"?</h1>\n\
             <p>{}</p>\n\
             <p>Its password is deleted from your keychain, and the app stops showing its \
             mail. Nothing changes on the mail server.</p>\n\
             <form method=\"get\" action=\"accounts:removed\">\
             <input type=\"hidden\" name=\"id\" value=\"{}\">\
             <div class=\"buttons\"><a class=\"button default\" href=\"accounts:list\">\
             Keep it</a><button class=\"plain\" type=\"submit\">Remove</button></div></form>",
            escape(id),
            escape(account["address"].as_str().unwrap_or_default()),
            escape(id),
        ),
    )
}

/// The page that says that the accounts could not be read or stored.
pub fn failure_page(error: &str) -> String {
    page(
        "Mail accounts",
        &format!(
            "{STYLE}<h1>Mail accounts</h1>\n<p class=\"error\">{}</p>\n\
             <div class=\"buttons\"><a class=\"button\" href=\"accounts:list\">Try again</a>\
             </div>",
            escape(error)
        ),
    )
}

#[cfg(test)]
mod tests {
    use serde_json::json;
    use triage_host::secrets::FileStore;

    use super::*;

    /// A data directory and a secret store of its own for one test.
    struct Setup {
        directory: std::path::PathBuf,
        store: FileStore,
    }

    impl Setup {
        fn new(name: &str) -> Setup {
            let directory = std::env::temp_dir().join(format!(
                "triage-wrapper-accounts-{}-{name}",
                std::process::id()
            ));
            std::fs::remove_dir_all(&directory).ok();
            std::fs::create_dir_all(&directory).unwrap();
            let store = FileStore {
                path: directory.join("secrets.json"),
            };
            Setup { directory, store }
        }

        fn ask(&self, url: &str) -> String {
            respond(&self.directory, &self.store, url).expect("an address of these pages")
        }

        fn accounts(&self) -> Vec<Value> {
            load_accounts(&self.store).unwrap()
        }
    }

    impl Drop for Setup {
        fn drop(&mut self) {
            std::fs::remove_dir_all(&self.directory).ok();
        }
    }

    const ADD: &str = "accounts:save?id=work&address=robin%40example.org\
                       &display_name=Robin+Tester&host=imap.example.org&port=993\
                       &security=tls&username=&password=p%26ss+w%C3%B6rd%2B1";

    #[test]
    fn forms_are_decoded_as_browsers_encode_them() {
        assert_eq!(
            decode("a=1&b=two+words&c=%C3%A9%26%3D%2B&d=").unwrap(),
            [
                ("a".to_string(), "1".to_string()),
                ("b".into(), "two words".into()),
                ("c".into(), "é&=+".into()),
                ("d".into(), "".into()),
            ]
        );
        assert_eq!(decode("").unwrap(), []);
        for malformed in [
            "a", "a=1&b", "a=%", "a=%4", "a=%zz", "a=%+1", "a=%FF", "a=%C3",
        ] {
            assert_eq!(decode(malformed), None, "{malformed}");
        }
        for text in ["", "work", "a b&c=d+e%", "é/\"<>'", "id=1"] {
            let pair = format!("x={}", encode(text));
            assert_eq!(
                decode(&pair).unwrap(),
                [("x".to_string(), text.to_string())]
            );
        }
    }

    #[test]
    fn only_the_addresses_of_these_pages_are_requests() {
        assert_eq!(parse("accounts:list"), Some(Request::List));
        assert_eq!(parse("accounts:new"), Some(Request::New));
        assert_eq!(parse("accounts:new?"), Some(Request::New));
        assert_eq!(
            parse("accounts:edit?id=work"),
            Some(Request::Edit("work".into()))
        );
        assert_eq!(
            parse("accounts:removed?id=a%20b"),
            Some(Request::RemoveConfirmed("a b".into()))
        );
        for other in [
            "",
            "accounts:",
            "accounts:save",
            "accounts:edit",
            "accounts:edit?id=",
            "accounts:edit?id=a&id=b",
            "accounts:delete?id=work",
            "accounts://list",
            "Accounts:list",
            "decision:send",
            "about:blank",
            "https://example.org/accounts:list",
            "accounts:edit?id=%FF",
        ] {
            assert_eq!(parse(other), None, "{other:?}");
        }
        let long = format!("accounts:edit?id={}", "a".repeat(MAX_REQUEST));
        assert_eq!(parse(&long), None);
        // A form with a field twice is not one of ours.
        assert_eq!(parse(&format!("{ADD}&password=other")), None);
        // One with a field missing is not complete.
        assert_eq!(parse("accounts:save?id=work&address=a%40example.org"), None);
    }

    #[test]
    fn an_account_is_added_listed_changed_and_removed() {
        let setup = Setup::new("life");
        assert!(setup.ask(LIST).contains("No accounts yet."));
        assert!(
            setup
                .ask("accounts:new")
                .contains("action=\"accounts:save\"")
        );

        let page = setup.ask(ADD);
        assert!(page.contains("Saved. It takes effect at the next start."));
        assert!(page.contains("<td>work</td><td>robin@example.org</td>"));
        assert!(page.contains("<td>imap.example.org:993</td><td>password</td>"));
        assert_eq!(
            setup.accounts(),
            [json!({
                "id": "work", "address": "robin@example.org", "display_name": "Robin Tester",
                "host": "imap.example.org", "port": 993, "security": "tls",
                "username": "robin@example.org",
                "auth": {"type": "password", "password": "p&ss wörd+1"},
            })]
        );

        // Changing it without a password keeps the password.
        let form = setup.ask("accounts:edit?id=work");
        assert!(form.contains("name=\"original\" value=\"work\""));
        assert!(form.contains("name=\"host\" value=\"imap.example.org\""));
        assert!(form.contains("Leave empty to keep the one that is stored."));
        let page = setup.ask(
            "accounts:save?original=work&id=ignored&address=robin%40example.org\
             &display_name=&host=mail.example.org&port=143&security=starttls\
             &username=robin&password=",
        );
        assert!(page.contains("<td>mail.example.org:143</td>"), "{page}");
        let stored = setup.accounts();
        assert_eq!(stored.len(), 1);
        assert_eq!(stored[0]["id"], "work");
        assert_eq!(stored[0]["username"], "robin");
        assert_eq!(stored[0]["security"], "starttls");
        assert_eq!(stored[0]["auth"]["password"], "p&ss wörd+1");
        assert!(stored[0].get("display_name").is_none());

        // Removing asks first.
        let question = setup.ask("accounts:remove?id=work");
        assert!(question.contains("<h1>Remove the account \"work\"?</h1>"));
        assert!(question.contains("action=\"accounts:removed\""));
        assert_eq!(setup.accounts().len(), 1);
        let page = setup.ask("accounts:removed?id=work");
        assert!(page.contains("Removed &quot;work&quot;. Saved."));
        assert!(page.contains("No accounts yet."));
        assert_eq!(setup.accounts(), Vec::<Value>::new());
    }

    #[test]
    fn a_second_account_does_not_replace_one_of_the_same_name() {
        let setup = Setup::new("twice");
        setup.ask(ADD);
        let again = ADD.replace("imap.example.org", "other.example.org");
        let page = setup.ask(&again);
        assert!(page.contains("There is already an account with this short name."));
        assert!(page.contains("name=\"host\" value=\"other.example.org\""));
        assert_eq!(setup.accounts()[0]["host"], "imap.example.org");

        let other = again.replace("id=work", "id=home");
        assert!(setup.ask(&other).contains("<td>home</td>"));
        assert_eq!(setup.accounts().len(), 2);
    }

    #[test]
    fn what_is_wrong_is_said_and_no_password_is_ever_shown() {
        let setup = Setup::new("wrong");
        let page = setup.ask(&ADD.replace("imap.example.org", "imap.example.org%3A993"));
        assert!(page.contains("<p class=\"error\">That does not look like the name of a server."));
        // The form comes back as it was filled in, without the password.
        assert!(page.contains("name=\"address\" value=\"robin@example.org\""));
        assert!(page.contains("name=\"host\" value=\"imap.example.org:993\""));
        assert!(!page.contains("ss w"), "{page}");
        assert_eq!(setup.accounts(), Vec::<Value>::new());

        setup.ask(ADD);
        for url in [
            LIST,
            "accounts:edit?id=work",
            "accounts:remove?id=work",
            ADD,
        ] {
            let page = setup.ask(url);
            assert!(
                !page.contains("ss w") && !page.contains("p&amp;ss"),
                "{url}"
            );
            assert!(!page.contains("value=\"p"), "{url}");
        }
    }

    #[test]
    fn an_account_that_is_gone_is_said_to_be_gone() {
        let setup = Setup::new("gone");
        for url in [
            "accounts:edit?id=work",
            "accounts:remove?id=work",
            "accounts:removed?id=work",
            &ADD.replace("id=work", "original=work&id=work"),
        ] {
            let page = setup.ask(url);
            assert!(
                page.contains("There is no account &quot;work&quot; any more."),
                "{url}"
            );
        }
        assert_eq!(setup.accounts(), Vec::<Value>::new());
    }

    #[test]
    fn what_is_stored_is_shown_as_text_whatever_it_is() {
        let setup = Setup::new("markup");
        let hostile = "<script>alert(1)</script>\"'&";
        let list = json!({"accounts": [{
            "id": hostile, "address": hostile, "host": hostile, "port": hostile,
            "display_name": hostile, "username": hostile, "security": hostile,
            "auth": {"type": hostile, "password": hostile},
        }]});
        setup.store.set("accounts", &list.to_string()).unwrap();
        let encoded = encode(hostile);
        for url in [
            LIST.to_string(),
            format!("accounts:edit?id={encoded}"),
            format!("accounts:remove?id={encoded}"),
            format!(
                "accounts:save?original={encoded}&id=x&address=x&display_name=&host=x&port=x&security=x&username=x&password="
            ),
        ] {
            let page = setup.ask(&url);
            assert!(!page.contains("<script"), "{url}: {page}");
            assert!(!page.contains("alert(1)</script>\""), "{url}");
            assert!(page.contains("content=\"default-src 'none'; style-src 'unsafe-inline'\""));
            // Every address on the page is one of these pages'.
            assert_eq!(
                page.matches("href=").count() + page.matches("action=").count(),
                page.matches("href=\"accounts:").count()
                    + page.matches("action=\"accounts:").count(),
                "{url}"
            );
        }
        // The links for an account carry its name in a form that reads back as the same name.
        let page = setup.ask(LIST);
        let link = format!("accounts:edit?id={encoded}");
        assert!(page.contains(&format!("href=\"{link}\"")));
        assert_eq!(parse(&link), Some(Request::Edit(hostile.into())));
    }

    #[test]
    fn stored_accounts_that_cannot_be_read_are_reported() {
        let setup = Setup::new("corrupt");
        setup.store.set("accounts", "not json").unwrap();
        let page = setup.ask(LIST);
        assert!(page.contains("<p class=\"error\">the stored accounts are corrupt</p>"));
        assert!(page.contains("href=\"accounts:list\""));
    }
}
