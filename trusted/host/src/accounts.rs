//! Changes to the list of IMAP accounts, for `triage account` and for the wrapper's window.
//!
//! The list (with the credentials) is kept in the secret store, and handed to the gateway when
//! it starts. The gateway has the last word on what an account may look like. Its main rules
//! are applied here as well, so that a list which it would reject at the next start is not
//! stored while nothing is running.

use std::path::Path;

use serde_json::{Value, json};

use crate::control::{self, Applied};
use crate::secrets::{self, SecretStore};
use crate::settings::{self, HostConfig, Session};

/// An account as the user enters it. Everything is text, as typed.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Entry {
    /// Short name of the account (`[a-z0-9-]{1,32}`).
    pub id: String,
    pub address: String,
    /// The user's name as it should appear in drafts; may be empty.
    pub display_name: String,
    pub host: String,
    pub port: String,
    /// `tls` or `starttls`.
    pub security: String,
    /// Empty means the address.
    pub username: String,
    /// Empty means: keep the credentials that the account has (if it exists).
    pub password: String,
}

fn host_name_ok(host: &str) -> bool {
    let label_ok = |label: &str| {
        (1..=63).contains(&label.len())
            && label
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-')
            && !label.starts_with('-')
            && !label.ends_with('-')
    };
    (1..=253).contains(&host.len()) && host.split('.').all(label_ok)
}

fn address_ok(address: &str) -> bool {
    let Some((local, domain)) = address.rsplit_once('@') else {
        return false;
    };
    (1..=64).contains(&local.len())
        && local
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"!#$%&'*+/=?^_`{|}~.-".contains(&b))
        && !local.starts_with('.')
        && !local.ends_with('.')
        && !local.contains("..")
        && domain.contains('.')
        && host_name_ok(domain)
}

/// The account that `entry` describes, in the form the gateway takes. `existing` is the
/// account with the same id, if there is one: whatever the entry does not cover (folder
/// settings, and the credentials if no password was entered) is kept from it.
pub fn build(entry: &Entry, existing: Option<&Value>) -> Result<Value, String> {
    let id = entry.id.trim();
    let id_ok = (1..=32).contains(&id.len())
        && id
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-');
    if !id_ok {
        return Err(
            "The short name must be 1 to 32 characters from a-z, 0-9 and the hyphen.".into(),
        );
    }
    let address = entry.address.trim();
    if !address_ok(address) {
        return Err("That does not look like an email address.".into());
    }
    let display_name = entry.display_name.trim();
    if display_name.chars().count() > 200 || display_name.chars().any(|c| c.is_control()) {
        return Err("The name is too long, or contains characters that a name does not.".into());
    }
    let host = entry.host.trim();
    if !host_name_ok(host) {
        return Err("That does not look like the name of a server.".into());
    }
    let port = match entry.port.trim() {
        "" => 993,
        port => port
            .parse::<u16>()
            .ok()
            .filter(|port| *port != 0)
            .ok_or("The port must be a number between 1 and 65535.")?,
    };
    let security = match entry.security.trim() {
        "" if port == 143 => "starttls",
        "" | "tls" => "tls",
        "starttls" => "starttls",
        // Never a connection without encryption.
        _ => return Err("The security must be tls or starttls.".into()),
    };
    let username = match entry.username.trim() {
        "" => address,
        username => username,
    };
    if username.chars().any(|c| c.is_control()) {
        return Err("The user name contains characters that it cannot.".into());
    }
    // A password is taken as typed: spaces at either end may belong to it.
    let auth = if entry.password.is_empty() {
        existing
            .map(|account| account["auth"].clone())
            .filter(|auth| auth.is_object())
            .ok_or("Enter the password (or app password) of the account.")?
    } else if entry.password.contains(['\r', '\n']) {
        return Err("The password cannot contain a line break.".into());
    } else {
        json!({"type": "password", "password": entry.password})
    };

    let mut account = json!({
        "id": id, "address": address, "host": host, "port": port,
        "security": security, "username": username, "auth": auth,
    });
    if !display_name.is_empty() {
        account["display_name"] = json!(display_name);
    }
    if let Some(folders) = existing.and_then(|account| account.get("folders")) {
        account["folders"] = folders.clone();
    }
    Ok(account)
}

/// The account with this id, if it is in the list.
pub fn find<'a>(accounts: &'a [Value], id: &str) -> Option<&'a Value> {
    accounts.iter().find(|account| account["id"] == id)
}

/// Adds `account` to the list, in place of the one with the same id if there is one.
pub fn put(accounts: &mut Vec<Value>, account: Value) {
    match accounts.iter_mut().find(|a| a["id"] == account["id"]) {
        Some(existing) => *existing = account,
        None => accounts.push(account),
    }
}

/// Takes the account with this id off the list; says whether it was there.
pub fn remove(accounts: &mut Vec<Value>, id: &str) -> bool {
    let before = accounts.len();
    accounts.retain(|account| account["id"] != id);
    accounts.len() != before
}

/// Stores the account list in the secret store and, if the gateway is running, hands it over
/// at once. A list that the running gateway rejects is not stored.
pub fn save(data: &Path, store: &dyn SecretStore, accounts: &[Value]) -> Result<Applied, String> {
    let list = json!({"accounts": accounts});
    let config: Option<HostConfig> = settings::read(&data.join("host.json"))?;
    let session: Option<Session> = settings::read(&data.join("session.json"))?;
    let applied = match &config {
        Some(config) => control::apply_accounts(config, session.as_ref(), &list)
            .map_err(|reason| format!("the gateway does not accept this: {reason}. Not saved."))?,
        None => Applied::AtNextStart,
    };
    store.set(secrets::ACCOUNTS, &list.to_string())?;
    Ok(applied)
}

/// What became of a change that [`save`] stored, in words for the user.
pub fn outcome(applied: &Applied) -> String {
    match applied {
        Applied::Now => {
            "Saved, and handed to the running gateway: the app picks the change up by itself."
                .into()
        }
        Applied::AtNextStart => "Saved. It takes effect at the next start.".into(),
        Applied::NotNow(reason) => format!(
            "Saved, but the running gateway could not be updated ({reason}). It takes effect \
             at the next start."
        ),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::secrets::FileStore;

    fn entry() -> Entry {
        Entry {
            id: "work".into(),
            address: "robin@example.org".into(),
            display_name: "Robin Tester".into(),
            host: "imap.example.org".into(),
            port: "993".into(),
            security: "tls".into(),
            username: "robin".into(),
            password: "correct horse".into(),
        }
    }

    #[test]
    fn an_entry_becomes_an_account_as_the_gateway_takes_it() {
        assert_eq!(
            build(&entry(), None).unwrap(),
            json!({
                "id": "work", "address": "robin@example.org", "display_name": "Robin Tester",
                "host": "imap.example.org", "port": 993, "security": "tls",
                "username": "robin",
                "auth": {"type": "password", "password": "correct horse"},
            })
        );
    }

    #[test]
    fn what_is_left_empty_gets_the_usual_value() {
        let minimal = Entry {
            id: " mail ".into(),
            address: " robin@example.org ".into(),
            host: " imap.example.org ".into(),
            password: " with spaces ".into(),
            ..Entry::default()
        };
        assert_eq!(
            build(&minimal, None).unwrap(),
            json!({
                "id": "mail", "address": "robin@example.org", "host": "imap.example.org",
                "port": 993, "security": "tls", "username": "robin@example.org",
                "auth": {"type": "password", "password": " with spaces "},
            })
        );
        let plain_port = Entry {
            port: "143".into(),
            ..minimal
        };
        assert_eq!(build(&plain_port, None).unwrap()["security"], "starttls");
    }

    #[test]
    fn what_the_gateway_would_reject_is_rejected_here() {
        type Change = fn(&mut Entry);
        let cases: [(Change, &str); 14] = [
            (|e| e.id = "".into(), "short name"),
            (|e| e.id = "Work".into(), "short name"),
            (|e| e.id = "a b".into(), "short name"),
            (|e| e.id = "a".repeat(33), "short name"),
            (|e| e.address = "robin".into(), "email address"),
            (|e| e.address = "robin@localhost".into(), "email address"),
            (|e| e.address = "ro bin@example.org".into(), "email address"),
            (|e| e.display_name = "Robin\nBcc: x".into(), "name"),
            (|e| e.host = "imap.example.org:993".into(), "server"),
            (|e| e.host = "https://imap.example.org".into(), "server"),
            (|e| e.port = "0".into(), "port"),
            (|e| e.port = "70000".into(), "port"),
            (|e| e.security = "insecure".into(), "security"),
            (|e| e.password = "a\nb".into(), "password"),
        ];
        for (change, expected) in cases {
            let mut entry = entry();
            change(&mut entry);
            let error = build(&entry, None).unwrap_err();
            assert!(error.contains(expected), "{entry:?}: {error}");
        }
        // A new account needs a password.
        let mut entry = entry();
        entry.password.clear();
        assert!(build(&entry, None).unwrap_err().contains("password"));
    }

    #[test]
    fn changing_an_account_keeps_what_the_entry_does_not_cover() {
        let existing = json!({
            "id": "work", "address": "old@example.org", "host": "old.example.org", "port": 143,
            "security": "starttls", "username": "old",
            "auth": {"type": "oauth2", "token_url": "https://login.example/token",
                     "client_id": "c", "refresh_token": "r"},
            "folders": {"archive": "Old mail"},
        });
        let mut entry = entry();
        entry.password.clear();
        let changed = build(&entry, Some(&existing)).unwrap();
        assert_eq!(changed["auth"], existing["auth"]);
        assert_eq!(changed["folders"], existing["folders"]);
        assert_eq!(changed["host"], "imap.example.org");
        assert_eq!(changed["port"], 993);

        // A password that is entered replaces the credentials.
        entry.password = "new".into();
        let changed = build(&entry, Some(&existing)).unwrap();
        assert_eq!(
            changed["auth"],
            json!({"type": "password", "password": "new"})
        );
        assert_eq!(changed["folders"], existing["folders"]);
    }

    #[test]
    fn the_list_has_one_account_for_each_id() {
        let mut accounts = Vec::new();
        put(&mut accounts, json!({"id": "a", "host": "one"}));
        put(&mut accounts, json!({"id": "b", "host": "two"}));
        put(&mut accounts, json!({"id": "a", "host": "three"}));
        assert_eq!(
            accounts,
            [
                json!({"id": "a", "host": "three"}),
                json!({"id": "b", "host": "two"})
            ]
        );
        assert_eq!(find(&accounts, "b").unwrap()["host"], "two");
        assert!(find(&accounts, "c").is_none());
        assert!(remove(&mut accounts, "a"));
        assert!(!remove(&mut accounts, "a"));
        assert_eq!(accounts, [json!({"id": "b", "host": "two"})]);
    }

    #[test]
    fn with_nothing_running_the_list_is_stored_for_the_next_start() {
        let directory = tempfile::tempdir().unwrap();
        let store = FileStore {
            path: directory.path().join("secrets.json"),
        };
        let accounts = [build(&entry(), None).unwrap()];
        // Not set up at all, and set up but not running: stored either way.
        let applied = save(directory.path(), &store, &accounts).unwrap();
        assert_eq!(applied, Applied::AtNextStart);
        assert_eq!(
            crate::run::load_accounts(&store).unwrap(),
            accounts.to_vec()
        );
        assert!(outcome(&applied).contains("next start"));
        assert!(outcome(&Applied::Now).contains("running gateway"));
        assert!(outcome(&Applied::NotNow("busy".into())).contains("(busy)"));
    }
}
