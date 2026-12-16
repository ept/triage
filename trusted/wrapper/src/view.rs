//! The web view that shows the app, and what it is not allowed to do.
//!
//! The app's web interface is served from the email sandbox, which has no network access. The
//! web view that renders it runs on the host and would have, so it is confined here, by the
//! wrapper itself and not by anything the app sends:
//!
//! * all its traffic goes through [`crate::proxy`], which reaches the app and nothing else;
//! * on macOS, where the web view does not use a proxy for addresses on the same machine, a
//!   content rule list makes WebKit itself refuse to load anything but the app's addresses
//!   ([`block_other_addresses`]), and the app is only loaded once that list is in place;
//! * on macOS, WebKit is also told not to open connections ahead of time, which it otherwise
//!   does when a link is clicked, before anything here is asked (`configuration`);
//! * it keeps nothing on disk on macOS: no cache, no cookies;
//! * on macOS, the parts of WebKit that the rules above do not reach are switched off in the
//!   engine: WebRTC and WebTransport (also offered inside workers, where no script of the
//!   wrapper runs), and service workers and shared workers (which run outside the page);
//! * it may navigate (as a whole, or in a frame) only within the app's origin;
//! * it cannot open windows, start downloads, or use the camera, microphone or location;
//!   a request for a window on an address of the app is answered by the wrapper with a window
//!   of its own, whose web view is confined in all the ways listed here ([`Shared`]);
//! * the interfaces that do not go through proxies (WebRTC for direct connections between
//!   browsers, WebTransport over UDP) are removed from every frame before any page script runs;
//! * there is no channel from its pages to this program, with one exception: when a page
//!   tries to go to another address or to open a window on one, the attempt is stopped, and
//!   the address is reported (to `stopped`). The wrapper takes that as a request to open a
//!   link, and asks the user in a window of its own (see [`crate::links`]); an attempt to
//!   open a window on an address of the app is a request for a further window on the app.
//!   Pages are told that this is so ([`ANNOUNCE`]), so that the app can make the links in
//!   emails clickable and show a message in a window of its own.

use std::net::SocketAddr;

use wry::{NewWindowResponse, PermissionResponse, ProxyConfig, ProxyEndpoint, WebViewBuilder};

/// What a page tried that was stopped here (as opposed to by the proxy).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Stopped {
    Navigation,
    NewWindow,
    Download,
    Permission,
}

/// Whether `url` is an address of the app: within its origin, written exactly as
/// `http://<address>:<port>`.
pub fn within_app(url: &str, app: SocketAddr) -> bool {
    let Some(rest) = url.strip_prefix("http://") else {
        return false;
    };
    let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    rest[..end] == app.to_string()
}

/// Whether the web view may navigate to `url`: only within the app's own origin.
/// `about:blank` and `about:srcdoc` are documents without an address of their own, which the
/// app uses for frames that show an email.
pub fn navigation_allowed(url: &str, app: SocketAddr) -> bool {
    url == "about:blank" || url == "about:srcdoc" || within_app(url, app)
}

/// The rules that keep the web view from loading anything but the app, in the format of
/// WebKit's content rule lists. Everything that would go over a network is blocked; then the
/// app's own origin is exempted. Addresses that involve no network (`data:`, `about:`) are
/// left alone: the app shows images inside emails that way.
pub fn content_rules(app: SocketAddr) -> String {
    let block = |filter: &str| serde_json::json!({"trigger": {"url-filter": filter}, "action": {"type": "block"}});
    // The address ends where the path begins, so that nothing longer can pass for it.
    let own = format!("^http://{}/", app.to_string().replace('.', "\\."));
    serde_json::json!([
        block("^https?://"),
        block("^wss?://"),
        block("^ftp://"),
        {"trigger": {"url-filter": own}, "action": {"type": "ignore-previous-rules"}},
    ])
    .to_string()
}

/// Makes the web view itself refuse every address but the app's, where the proxy does not
/// cover that (macOS). `ready` is called on the window thread once the rules are in place, or
/// with the reason if they could not be put in place; the app must not be loaded before that,
/// nor if it failed. Build the web view without an address, call this, and load the app's
/// address in `ready`.
#[cfg(target_os = "macos")]
pub fn block_other_addresses(
    webview: &wry::WebView,
    app: SocketAddr,
    ready: impl Fn(Result<(), String>) + 'static,
) {
    use block2::RcBlock;
    use objc2::MainThreadMarker;
    use objc2_foundation::{NSError, NSString};
    use objc2_web_kit::{WKContentRuleList, WKContentRuleListStore};
    use wry::WebViewExtMacOS;

    let Some(main_thread) = MainThreadMarker::new() else {
        return ready(Err("not called on the window thread".into()));
    };
    // SAFETY: called on the main thread, as the marker shows.
    let Some(store) = (unsafe { WKContentRuleListStore::defaultStore(main_thread) }) else {
        return ready(Err("WebKit has no store for content rule lists".into()));
    };
    let controller = webview.manager();
    let completion = RcBlock::new(move |list: *mut WKContentRuleList, error: *mut NSError| {
        // SAFETY: WebKit passes a valid rule list, or null together with an error (or null).
        match unsafe { list.as_ref() } {
            Some(list) => {
                // SAFETY: the rule list is valid, and this runs on the main thread.
                unsafe { controller.addContentRuleList(list) };
                ready(Ok(()));
            }
            None => {
                // SAFETY: as above.
                let reason = unsafe { error.as_ref() }
                    .map(|error| error.localizedDescription().to_string())
                    .unwrap_or_else(|| "no reason given".into());
                ready(Err(format!(
                    "WebKit did not accept the content rules: {reason}"
                )));
            }
        }
    });
    let identifier = NSString::from_str(&format!("email-triage-{}", app.port()));
    let rules = NSString::from_str(&content_rules(app));
    // SAFETY: all three arguments are valid objects and not null.
    unsafe {
        store.compileContentRuleListForIdentifier_encodedContentRuleList_completionHandler(
            Some(&identifier),
            Some(&rules),
            Some(&completion),
        );
    }
}

/// See the macOS version: elsewhere the proxy covers every address, and there is nothing to do.
#[cfg(not(target_os = "macos"))]
pub fn block_other_addresses(
    _webview: &wry::WebView,
    _app: SocketAddr,
    ready: impl Fn(Result<(), String>) + 'static,
) {
    ready(Ok(()));
}

/// Runs in every frame before any script of the page. Proxies do not apply to WebRTC, nor to
/// WebTransport (which runs over UDP), so their entry points are taken away. (The properties
/// are also made unwritable; a page can still not get them back, since they are gone from the
/// frame it runs in and from every new one.)
const REMOVE_DIRECT_CONNECTIONS: &str = r#"
(() => {
  for (const name of ["RTCPeerConnection", "webkitRTCPeerConnection", "RTCDataChannel",
                      "RTCIceTransport", "RTCSessionDescription", "RTCIceCandidate",
                      "WebTransport"]) {
    try {
      Object.defineProperty(window, name, { value: undefined, writable: false, configurable: false });
    } catch (error) {
      try { delete window[name]; } catch (ignored) {}
    }
  }
})();
"#;

/// Runs in every frame before any script of the page, and tells the app that it is shown by
/// this wrapper, in which following a link to another site asks the user whether to open it in
/// their browser (`opensLinks`; in an ordinary browser the app leaves such links dead), and in
/// which asking for a window on an address of the app opens one (`opensWindows`; a wrapper
/// from before that took such a request for a link that cannot be opened). Nothing depends on
/// the app believing it: every attempt to leave is stopped and asked about either way.
pub const ANNOUNCE: &str = r#"
(() => {
  try {
    Object.defineProperty(window, "emailTriageWrapper", {
      value: Object.freeze({ opensLinks: true, opensWindows: true }),
      writable: false, configurable: false,
    });
  } catch (ignored) {}
})();
"#;

/// What the web views that show the app have in common: the one store that their cookies are
/// kept in (in memory only on macOS). The first window opens a session with the gateway, which
/// answers with a cookie; a further window on the app (a message in a window of its own) is
/// only served because it presents the same cookie. Nothing else is shared: every web view is
/// built by [`restrict`], which applies every restriction to it anew, and loads nothing before
/// [`block_other_addresses`] has been applied to it as well.
pub struct Shared {
    #[cfg(target_os = "macos")]
    store: objc2::rc::Retained<objc2_web_kit::WKWebsiteDataStore>,
    #[cfg(not(target_os = "macos"))]
    context: wry::WebContext,
}

impl Shared {
    /// To be called on the window thread. Fails if the store cannot be set up as the
    /// confinement needs it on this system; the app must then not be shown.
    pub fn new() -> Result<Shared, String> {
        #[cfg(target_os = "macos")]
        let shared = Shared {
            store: data_store()?,
        };
        #[cfg(not(target_os = "macos"))]
        let shared = Shared {
            context: wry::WebContext::new(None),
        };
        Ok(shared)
    }
}

/// A web view that is going to show the app at `app`, with every restriction applied to it,
/// and with the proxy that listens on `proxy_port` as its only way out. It keeps its cookies
/// where the other web views of `shared` keep theirs. `stopped` is told what was stopped here
/// and the address concerned; that is all a page can make this program hear.
///
/// Fails if a restriction cannot be applied on this system; the app must then not be shown.
pub fn restrict<'a>(
    shared: &'a mut Shared,
    app: SocketAddr,
    proxy_port: u16,
    stopped: impl Fn(Stopped, &str) + Clone + Send + Sync + 'static,
) -> Result<WebViewBuilder<'a>, String> {
    let (on_navigation, on_window, on_download, on_permission) =
        (stopped.clone(), stopped.clone(), stopped.clone(), stopped);
    #[cfg(target_os = "macos")]
    let builder = {
        use wry::WebViewBuilderExtMacos;
        WebViewBuilder::new().with_webview_configuration(configuration(&shared.store)?)
    };
    #[cfg(not(target_os = "macos"))]
    let builder = WebViewBuilder::new_with_web_context(&mut shared.context);
    let builder = builder
        .with_proxy_config(ProxyConfig::Http(ProxyEndpoint {
            host: "127.0.0.1".into(),
            port: proxy_port.to_string(),
        }))
        .with_navigation_handler(move |url| {
            let allowed = navigation_allowed(&url, app);
            if !allowed {
                on_navigation(Stopped::Navigation, &url);
            }
            allowed
        })
        .with_new_window_req_handler(move |url, _features| {
            on_window(Stopped::NewWindow, &url);
            NewWindowResponse::Deny
        })
        .with_download_started_handler(move |url, _path| {
            on_download(Stopped::Download, &url);
            false
        })
        .with_permission_handler(move |kind| {
            on_permission(Stopped::Permission, &format!("{kind:?}"));
            PermissionResponse::Deny
        })
        // `false`: not only in the main frame, but in every frame.
        .with_initialization_script_for_main_only(REMOVE_DIRECT_CONNECTIONS, false)
        .with_initialization_script_for_main_only(ANNOUNCE, false)
        .with_devtools(false);
    Ok(builder)
}

/// The features of WebKit that are switched off for the app, by the names WebKit lists them
/// under. The app uses none of them.
///
/// * `WebTransportEnabled`: connections over UDP, which no HTTP proxy carries and which the
///   content rules are not consulted for. Pages and workers both have it, so removing it from
///   pages by script is not enough.
/// * `ServiceWorkersEnabled`, `SharedWorkerEnabled`: scripts that run outside the page that
///   started them, and so outside what the wrapper sets up for the page.
#[cfg(target_os = "macos")]
const SWITCHED_OFF: &[&str] = &[
    "WebTransportEnabled",
    "ServiceWorkersEnabled",
    "SharedWorkerEnabled",
];

/// What every setting below says when an interface that it needs is not there.
#[cfg(target_os = "macos")]
fn missing(what: &str) -> String {
    format!("this version of WebKit has no {what}, which is needed to confine the web view")
}

/// A store for the web views' cookies and the like that keeps nothing on disk, and through
/// which no connections are opened ahead of time.
///
/// WebKit "preconnects": when a link is clicked, it opens a connection to the link's address
/// at once, before the navigation handler is asked and without consulting the content rules.
/// To an address on the same machine, that connection also bypasses the proxy. Nothing is
/// sent over it, but a page could reach every local port that way, so it is switched off.
///
/// This is only reachable through WebKit interfaces that Apple has not published, although
/// they have been there for years. If an interface is missing, or the setting does not take,
/// this fails rather than leave the web views less confined than they claim.
#[cfg(target_os = "macos")]
fn data_store() -> Result<objc2::rc::Retained<objc2_web_kit::WKWebsiteDataStore>, String> {
    use objc2::rc::{Allocated, Retained};
    use objc2::runtime::{AnyClass, AnyObject};
    use objc2::{ClassType, MainThreadMarker, MainThreadOnly, msg_send, sel};
    use objc2_web_kit::WKWebsiteDataStore;

    let main_thread =
        MainThreadMarker::new().ok_or_else(|| "not called on the window thread".to_string())?;
    let settings_class = AnyClass::get(c"_WKWebsiteDataStoreConfiguration")
        .ok_or_else(|| missing("_WKWebsiteDataStoreConfiguration"))?;
    for (selector, name) in [
        (
            sel!(initNonPersistentConfiguration),
            "initNonPersistentConfiguration",
        ),
        (
            sel!(setAllowsServerPreconnect:),
            "setAllowsServerPreconnect:",
        ),
        (sel!(allowsServerPreconnect), "allowsServerPreconnect"),
    ] {
        if !settings_class.responds_to(selector) {
            return Err(missing(name));
        }
    }
    if !WKWebsiteDataStore::class().responds_to(sel!(_initWithConfiguration:)) {
        return Err(missing("_initWithConfiguration:"));
    }

    // SAFETY: the class exists and its instances respond to the three selectors, whose
    // signatures are `- (instancetype)initNonPersistentConfiguration`,
    // `- (void)setAllowsServerPreconnect:(BOOL)` and `- (BOOL)allowsServerPreconnect`.
    let settings: Retained<AnyObject> = unsafe {
        let allocated: Allocated<AnyObject> = msg_send![settings_class, alloc];
        let settings: Option<Retained<AnyObject>> =
            msg_send![allocated, initNonPersistentConfiguration];
        let settings = settings.ok_or("WebKit did not create settings for a data store")?;
        let () = msg_send![&*settings, setAllowsServerPreconnect: false];
        let still_allowed: bool = msg_send![&*settings, allowsServerPreconnect];
        if still_allowed {
            return Err("WebKit did not accept the setting against early connections".into());
        }
        settings
    };
    // SAFETY: `- (instancetype)_initWithConfiguration:(_WKWebsiteDataStoreConfiguration *)`,
    // which the class responds to, called on the main thread with an object of that class.
    let store: Option<Retained<WKWebsiteDataStore>> = unsafe {
        msg_send![WKWebsiteDataStore::alloc(main_thread), _initWithConfiguration: &*settings]
    };
    store.ok_or_else(|| "WebKit did not create a data store".to_string())
}

/// A configuration for one web view: it keeps what it keeps in `store` (see [`data_store`]),
/// and has the features in [`SWITCHED_OFF`] and WebRTC switched off. Every web view gets a
/// configuration of its own, so that nothing but the store is shared between them.
///
/// The switches are only reachable through WebKit interfaces that Apple has not published,
/// although they have been there for years. If an interface is missing, or a setting does
/// not take, this fails rather than leave the web view less confined than it claims. A
/// feature that this WebKit does not list at all is taken not to exist in it; `--self-test`
/// checks the effect, not the settings.
#[cfg(target_os = "macos")]
fn configuration(
    store: &objc2_web_kit::WKWebsiteDataStore,
) -> Result<objc2::rc::Retained<objc2_web_kit::WKWebViewConfiguration>, String> {
    use objc2::rc::Retained;
    use objc2::runtime::AnyObject;
    use objc2::{ClassType, MainThreadMarker, msg_send, sel};
    use objc2_foundation::{NSArray, NSString};
    use objc2_web_kit::{WKPreferences, WKWebViewConfiguration};

    let main_thread =
        MainThreadMarker::new().ok_or_else(|| "not called on the window thread".to_string())?;
    for (selector, name) in [
        (
            sel!(_setPeerConnectionEnabled:),
            "_setPeerConnectionEnabled:",
        ),
        (sel!(_peerConnectionEnabled), "_peerConnectionEnabled"),
        (sel!(_setEnabled:forFeature:), "_setEnabled:forFeature:"),
        (sel!(_isEnabledForFeature:), "_isEnabledForFeature:"),
    ] {
        if !WKPreferences::class().responds_to(selector) {
            return Err(missing(name));
        }
    }
    if !WKPreferences::class()
        .metaclass()
        .responds_to(sel!(_features))
    {
        return Err(missing("+[WKPreferences _features]"));
    }

    // SAFETY: called on the main thread, as the marker shows.
    let configuration = unsafe { WKWebViewConfiguration::new(main_thread) };
    // SAFETY: both objects are valid, and this is the main thread.
    unsafe { configuration.setWebsiteDataStore(store) };

    // SAFETY: the configuration is valid, and this is the main thread.
    let preferences = unsafe { configuration.preferences() };
    // SAFETY: `- (void)_setPeerConnectionEnabled:(BOOL)` and `- (BOOL)_peerConnectionEnabled`,
    // to which the class responds.
    let webrtc: bool = unsafe {
        let () = msg_send![&*preferences, _setPeerConnectionEnabled: false];
        msg_send![&*preferences, _peerConnectionEnabled]
    };
    if webrtc {
        return Err("WebKit did not accept the setting against WebRTC".into());
    }
    // SAFETY: `+ (NSArray<_WKFeature *> *)_features`, to which the class responds.
    let features: Option<Retained<NSArray<AnyObject>>> =
        unsafe { msg_send![WKPreferences::class(), _features] };
    for feature in features.ok_or("WebKit did not list its features")?.iter() {
        // SAFETY: every `_WKFeature` has `@property (readonly, copy) NSString *key`.
        let key: Option<Retained<NSString>> = unsafe { msg_send![&*feature, key] };
        let Some(key) = key.map(|key| key.to_string()) else {
            continue;
        };
        if !SWITCHED_OFF.contains(&key.as_str()) {
            continue;
        }
        // SAFETY: `- (void)_setEnabled:(BOOL) forFeature:(_WKFeature *)` and
        // `- (BOOL)_isEnabledForFeature:(_WKFeature *)`, with a feature from WebKit's own list.
        let still_on: bool = unsafe {
            let () = msg_send![&*preferences, _setEnabled: false, forFeature: &*feature];
            msg_send![&*preferences, _isEnabledForFeature: &*feature]
        };
        if still_on {
            return Err(format!("WebKit did not switch off its feature {key}"));
        }
    }
    Ok(configuration)
}

/// The settings for one of the wrapper's own pages (see [`crate::pages`]): no scripts, no
/// navigation anywhere, nothing else either. `followed` is told the address of every link that
/// the user follows, which is how the buttons of the approval page work.
pub fn own_page<'a>(html: String, followed: impl Fn(&str) + 'static) -> WebViewBuilder<'a> {
    WebViewBuilder::new()
        .with_html(html)
        .with_javascript_disabled()
        .with_navigation_handler(move |url| {
            // The page itself is loaded as a document without an address.
            if url == "about:blank" {
                return true;
            }
            followed(&url);
            false
        })
        .with_new_window_req_handler(|_url, _features| NewWindowResponse::Deny)
        .with_download_started_handler(|_url, _path| false)
        .with_permission_handler(|_kind| PermissionResponse::Deny)
        .with_devtools(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_content_rules_exempt_only_the_app() {
        let rules: serde_json::Value =
            serde_json::from_str(&content_rules("127.0.0.1:8102".parse().unwrap())).unwrap();
        let rules = rules.as_array().unwrap();
        let filters: Vec<&str> = rules
            .iter()
            .map(|rule| rule["trigger"]["url-filter"].as_str().unwrap())
            .collect();
        assert_eq!(
            filters,
            [
                "^https?://",
                "^wss?://",
                "^ftp://",
                r"^http://127\.0\.0\.1:8102/"
            ]
        );
        let actions: Vec<&str> = rules
            .iter()
            .map(|rule| rule["action"]["type"].as_str().unwrap())
            .collect();
        // The exemption comes last: it lifts the rules before it for the app's addresses.
        assert_eq!(
            actions,
            ["block", "block", "block", "ignore-previous-rules"]
        );
    }

    #[test]
    fn navigation_stays_within_the_app() {
        let app: SocketAddr = "127.0.0.1:8102".parse().unwrap();
        for url in [
            "http://127.0.0.1:8102",
            "http://127.0.0.1:8102/",
            "http://127.0.0.1:8102/_triage/session?token=abc",
            "http://127.0.0.1:8102?x=http://evil.example/",
            "http://127.0.0.1:8102#chat/3",
            "about:blank",
            "about:srcdoc",
        ] {
            assert!(navigation_allowed(url, app), "{url}");
        }
        for url in [
            "http://127.0.0.1:8103/",
            "http://127.0.0.1/",
            "http://127.0.0.1:81020/",
            "http://localhost:8102/",
            "http://127.0.0.1:8102@evil.example/",
            "http://evil.example@127.0.0.1:8102/",
            "http://127.0.0.1:8102.evil.example/",
            "http://evil.example/http://127.0.0.1:8102/",
            "https://127.0.0.1:8102/",
            "HTTP://127.0.0.1:8102/",
            "//127.0.0.1:8102/",
            "file:///etc/passwd",
            "data:text/html,<script>1</script>",
            "javascript:alert(1)",
            "blob:http://127.0.0.1:8102/1234",
            "about:config",
            "mailto:kim@example.net",
            "decision:send",
            "",
        ] {
            assert!(!navigation_allowed(url, app), "{url}");
        }
    }

    #[test]
    fn a_window_is_only_asked_for_on_an_address_of_the_app() {
        let app: SocketAddr = "127.0.0.1:8102".parse().unwrap();
        for url in [
            "http://127.0.0.1:8102/message.html#m-12",
            "http://127.0.0.1:8102/",
            "http://127.0.0.1:8102",
        ] {
            assert!(within_app(url, app), "{url}");
        }
        // A window without an address is not one on the app, although a frame may be empty.
        for url in [
            "about:blank",
            "about:srcdoc",
            "",
            "http://127.0.0.1:8103/message.html",
            "http://127.0.0.1:8102.example.org/message.html",
            "http://example.org@127.0.0.1:8102/",
            "https://127.0.0.1:8102/message.html",
            "https://example.org/message.html",
            "javascript:1",
            "data:text/html,x",
        ] {
            assert!(!within_app(url, app), "{url}");
        }
    }
}
