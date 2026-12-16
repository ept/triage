//! Email Triage: the wrapper app.
//!
//! Opens a window that shows the app's web interface and nothing else (see `view.rs`), starts
//! the sandboxes like `triage up` does, and asks in a window of its own before any message goes
//! to the coding agent, and before a link from the app is opened in the system's browser (see
//! `links.rs`). When the app asks for a window on one of its own addresses (a message in a
//! window of its own), the wrapper opens one that is confined like the first. The mail
//! accounts are set up in another window of its own (`accounts.rs`).
//! It also starts the local model's server, in a sandbox (`model.rs`). Quitting stops the
//! sandboxes and the model.
//!
//! This is part of the trusted base: build it from a fresh clone of the repository at a commit
//! you have reviewed (see README.md). `email-triage --self-test` checks on this machine that
//! the web view is confined; the wrapper runs it by itself before it shows the app, whenever
//! the system's web view or the wrapper has changed since it last passed (see `checked.rs`).
//! `email-triage --check` does that ahead of the start, which is how `make-app.sh` makes a
//! new build pay for its self-test when it is built.

mod selftest;

use std::collections::HashMap;
use std::net::{Ipv4Addr, SocketAddr};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, mpsc};
use std::time::Instant;

use tao::dpi::{LogicalSize, PhysicalPosition};
use tao::event::{Event, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoopBuilder, EventLoopProxy, EventLoopWindowTarget};
use tao::window::{Window, WindowBuilder, WindowId};
use triage_host::docker::Cli as DockerCli;
use triage_host::run::Frontend;
use triage_host::{run, secrets, settings};
use triage_wrapper::accounts;
use triage_wrapper::bridge::{Bridge, Request};
use triage_wrapper::checked::{self, Subject};
use triage_wrapper::environment;
use triage_wrapper::links::{self, Asking, Link};
use triage_wrapper::model;
use triage_wrapper::pages::{self, Decision, Phase};
use triage_wrapper::proxy::Proxy;
use triage_wrapper::view::{self, Stopped};
use wry::{WebView, WebViewBuilder};

const NAME: &str = "Email Triage";
/// How many further windows on the app there can be at a time. When the app asks for one
/// more, the oldest shows what was asked for.
const MAX_FURTHER: usize = 8;

/// What other threads (and the handlers of the web views) tell the window thread.
enum Message {
    /// Something to show or ask, from the thread that supervises the sandboxes.
    Ui(Request),
    /// Everything is running; the app's interface is at this address, served on this port.
    Started { url: String, ui_port: u16 },
    /// The app's window is confined to the app (or could not be), and may now load it.
    Confined(Result<(), String>),
    /// Supervision has ended, with an error unless the user asked for it.
    Ended(Result<(), String>),
    /// A page of the app tried to go to this address outside the app, or to open a window on
    /// it, and was stopped. If it is a link, the user is asked whether to open it in the
    /// browser.
    Leaving(String),
    /// A page of the app asked for a window on this address of the app, and got none from its
    /// web view. The wrapper opens one of its own.
    Further(String),
    /// The further window with this id is confined to the app (or could not be), and may now
    /// load its address.
    FurtherConfined(WindowId, Result<(), String>),
    /// The user chose an answer in the window with this id (an approval, or a link).
    Decided(WindowId, Decision, Option<String>),
    /// The user wants the window with the mail accounts (from the menu).
    #[cfg_attr(not(target_os = "macos"), allow(dead_code))]
    ShowAccounts,
    /// The user followed a link or sent a form of the accounts pages or the model's pages,
    /// in the window with this id.
    Settings(WindowId, String),
    /// The page that answers what the user did in the accounts window.
    AccountsPage(String),
    /// The user wants the window with the local model (from the menu).
    #[cfg_attr(not(target_os = "macos"), allow(dead_code))]
    ShowModel,
    /// The page that answers what the user did in the model's window.
    ModelPage(String),
    /// The local model's server has ended without having been stopped.
    ModelEnded,
    /// The user wants to quit (from the menu, which only macOS has).
    #[cfg_attr(not(target_os = "macos"), allow(dead_code))]
    Quit,
    /// The user wants the app's window loaded afresh (from the menu).
    #[cfg_attr(not(target_os = "macos"), allow(dead_code))]
    Reload,
    /// The user wants the window in front closed (from the menu).
    #[cfg_attr(not(target_os = "macos"), allow(dead_code))]
    Close,
    /// The sandboxes have been stopped after the user quit.
    Stopped,
}

/// A window and the web view in it. The web view must be dropped before its window.
struct Pane {
    webview: WebView,
    window: Window,
}

/// A further window on the app, which a page of the app asked for.
struct Further {
    /// The address that was asked for, which the window is loaded with.
    url: String,
    /// Whether the web view is confined to the app. It loads nothing before.
    confined: bool,
    pane: Pane,
}

/// What the web views that show the app report to the window thread. Everything that is
/// stopped stays stopped (`--self-test` shows that this works); an attempt to go elsewhere is
/// passed on as a request to open a link, and an attempt to open a window on an address of the
/// app as a request for a further window. That is all a page can make this program do.
fn report(
    wake: EventLoopProxy<Message>,
    app: SocketAddr,
) -> impl Fn(Stopped, &str) + Clone + Send + Sync + 'static {
    let wake = Arc::new(Mutex::new(wake));
    move |what: Stopped, url: &str| {
        let message = match what {
            Stopped::NewWindow if view::within_app(url, app) => Message::Further(url.to_string()),
            Stopped::Navigation | Stopped::NewWindow => Message::Leaving(url.to_string()),
            Stopped::Download | Stopped::Permission => return,
        };
        if let Ok(wake) = wake.lock() {
            wake.send_event(message).ok();
        }
    }
}

/// Puts a web view into a window.
pub(crate) fn attach(builder: WebViewBuilder<'_>, window: &Window) -> wry::Result<WebView> {
    #[cfg(target_os = "linux")]
    {
        use tao::platform::unix::WindowExtUnix;
        use wry::WebViewBuilderExtUnix;
        builder.build_gtk(window.default_vbox().expect("the window has a container"))
    }
    #[cfg(not(target_os = "linux"))]
    {
        builder.build(window)
    }
}

fn open<'a>(
    target: &EventLoopWindowTarget<Message>,
    title: &str,
    size: (f64, f64),
    builder: impl FnOnce(&Window) -> WebViewBuilder<'a>,
) -> Result<Pane, String> {
    open_at(target, title, size, None, builder)
}

/// Like [`open`], at a place on the screen if one is given.
fn open_at<'a>(
    target: &EventLoopWindowTarget<Message>,
    title: &str,
    size: (f64, f64),
    place: Option<PhysicalPosition<i32>>,
    builder: impl FnOnce(&Window) -> WebViewBuilder<'a>,
) -> Result<Pane, String> {
    let mut window = WindowBuilder::new()
        .with_title(title)
        .with_inner_size(LogicalSize::new(size.0, size.1));
    if let Some(place) = place {
        window = window.with_position(place);
    }
    let window = window
        .build(target)
        .map_err(|error| format!("could not open a window: {error}"))?;
    let webview = attach(builder(&window), &window)
        .map_err(|error| format!("could not create the web view: {error}"))?;
    Ok(Pane { webview, window })
}

/// A window with one of the wrapper's own pages.
fn open_own(
    target: &EventLoopWindowTarget<Message>,
    title: &str,
    size: (f64, f64),
    html: String,
    wake: &EventLoopProxy<Message>,
) -> Result<Pane, String> {
    open(target, title, size, |window| {
        let (id, wake) = (window.id(), wake.clone());
        view::own_page(html, move |url| {
            if let Some(decision) = pages::decision_from_url(url) {
                // With a decision to send comes the text that the user approved.
                let text = pages::text_to_send(url);
                wake.send_event(Message::Decided(id, decision, text)).ok();
            } else if url.starts_with("accounts:") || url.starts_with("model:") {
                wake.send_event(Message::Settings(id, url.to_string())).ok();
            }
        })
    })
}

/// Makes sure that the self-test has passed with this web view and this program, running it
/// if it has not (see `checked.rs`). Nothing is started and the app is not shown otherwise.
fn check_confinement(
    data: &std::path::Path,
    web_view: Result<String, String>,
    frontend: &dyn Frontend,
) -> Result<(), String> {
    let unchecked = |reason: String| {
        format!(
            "It could not be checked that the web view on this machine is confined to the \
             app, so the app is not shown. Use `triage up` instead. ({reason})"
        )
    };
    let web_view = web_view.map_err(unchecked)?;
    let executable = std::env::current_exe()
        .map_err(|error| unchecked(format!("this program's own file: {error}")))?;
    let subject = Subject::new(&web_view, &executable).map_err(unchecked)?;
    std::fs::create_dir_all(data)
        .map_err(|error| unchecked(format!("{}: {error}", data.display())))?;
    if !checked::passed_before(data, &subject) {
        frontend.say(
            "Checking that the web view on this machine is confined to the app. This takes \
             about a minute, and two windows open and close by themselves. It happens once \
             for each version of the system's web view and of this program (and while the \
             program is built, if `make-app.sh` builds it).",
        );
    }
    let output = data.join(checked::OUTPUT);
    let ran = checked::ensure(data, &subject, || {
        checked::run_self_test(&executable, &output, || frontend.stopping())
    })
    .map_err(|reason| {
        format!(
            "The web view on this machine is not known to be confined to the app, so the \
             app is not shown: {reason}. Use `triage up` instead. The output of the \
             self-test is in {}.",
            output.display()
        )
    })?;
    if ran {
        frontend.say("The web view is confined.");
    }
    Ok(())
}

/// `email-triage --check`: makes sure now that the self-test has passed with the web view of
/// this machine and with this program, so that the start does not have to (see `checked.rs`).
/// The exit code is 0 if it has passed, now or before.
fn check_ahead() -> i32 {
    let checked = || -> Result<bool, String> {
        let web_view = wry::webview_version()
            .map_err(|error| format!("the version of the web view: {error}"))?;
        let executable =
            std::env::current_exe().map_err(|error| format!("this program's own file: {error}"))?;
        let subject = Subject::new(&web_view, &executable)?;
        let data = settings::data_dir()?;
        std::fs::create_dir_all(&data).map_err(|error| format!("{}: {error}", data.display()))?;
        checked::check_now(&data, &subject, &executable)
    };
    match checked() {
        Ok(true) => {
            println!(
                "\nThe web view is confined. Email Triage will start without the self-test \
                 until the system's web view or this program changes."
            );
            0
        }
        Ok(false) => {
            println!(
                "The self-test has passed before with this web view and this program; it \
                 was not run again."
            );
            0
        }
        Err(reason) => {
            eprintln!(
                "\nThe web view on this machine is not known to be confined to the app: \
                 {reason}. Email Triage would not show the app."
            );
            1
        }
    }
}

/// Starts the sandboxes and supervises them, on a thread of its own. Sets `done` at the end.
/// `web_view` is the version of the system's web view, found out on the window thread.
fn supervise(
    wake: EventLoopProxy<Message>,
    stop: Arc<AtomicBool>,
    done: Arc<AtomicBool>,
    web_view: Result<String, String>,
    local: Option<Arc<model::Local>>,
) {
    let deliver = {
        let wake = wake.clone();
        move |request| {
            wake.send_event(Message::Ui(request)).ok();
        }
    };
    let frontend = Bridge::new(deliver, stop);
    let docker = DockerCli;
    let result = (|| {
        let data = settings::data_dir()?;
        check_confinement(&data, web_view, &frontend)?;
        // The model takes a while to load: start it first, and let it load meanwhile.
        if let Some(line) = local.as_ref().and_then(|local| local.start()) {
            frontend.say(&line);
        }
        let mut running = run::start(&data, &docker, false, &frontend)?;
        // The gateway was started with the address of a model server that is started by
        // hand, if any. The wrapper's own server is at an address of this start.
        if let Some(Err(error)) = local.as_ref().map(|local| local.tell_gateway()) {
            frontend.say(&format!(
                "The gateway could not be told where the local model is: {error}"
            ));
        }
        wake.send_event(Message::Started {
            url: running.control.session_url(),
            ui_port: running.config.ui_port,
        })
        .ok();
        run::supervise(&docker, &mut running, &frontend)
    })();
    done.store(true, Ordering::SeqCst);
    wake.send_event(Message::Ended(result)).ok();
}

/// The menu bar. On macOS, copy and paste only work in a window if the menu has them.
#[cfg(target_os = "macos")]
fn menu_bar(wake: EventLoopProxy<Message>) -> Option<muda::Menu> {
    use muda::accelerator::{Accelerator, Code, Modifiers};
    use muda::{Menu, MenuEvent, MenuItem, PredefinedMenuItem, Submenu};

    let menu = Menu::new();
    let app = Submenu::new(NAME, true);
    let accounts = MenuItem::with_id(
        "accounts",
        "Mail Accounts ...",
        true,
        Some(Accelerator::new(Modifiers::META, Code::Comma)),
    );
    let local_model = MenuItem::with_id("model", "Local Model ...", true, None);
    let quit = MenuItem::with_id(
        "quit",
        format!("Quit {NAME}"),
        true,
        Some(Accelerator::new(Modifiers::META, Code::KeyQ)),
    );
    app.append_items(&[
        &accounts,
        &local_model,
        &PredefinedMenuItem::separator(),
        &quit,
    ])
    .ok()?;
    let edit = Submenu::new("Edit", true);
    edit.append_items(&[
        &PredefinedMenuItem::undo(None),
        &PredefinedMenuItem::redo(None),
        &PredefinedMenuItem::separator(),
        &PredefinedMenuItem::cut(None),
        &PredefinedMenuItem::copy(None),
        &PredefinedMenuItem::paste(None),
        &PredefinedMenuItem::select_all(None),
    ])
    .ok()?;
    let view = Submenu::new("View", true);
    let reload = MenuItem::with_id(
        "reload",
        "Reload",
        true,
        Some(Accelerator::new(Modifiers::META, Code::KeyR)),
    );
    view.append(&reload).ok()?;
    // Not the predefined item: that one would also close the app's window, which quits.
    let window = Submenu::new("Window", true);
    let close = MenuItem::with_id(
        "close",
        "Close Window",
        true,
        Some(Accelerator::new(Modifiers::META, Code::KeyW)),
    );
    window
        .append_items(&[&PredefinedMenuItem::minimize(None), &close])
        .ok()?;
    menu.append_items(&[&app, &edit, &view, &window]).ok()?;
    menu.init_for_nsapp();
    MenuEvent::set_event_handler(Some(move |event: MenuEvent| {
        if event.id() == "quit" {
            wake.send_event(Message::Quit).ok();
        } else if event.id() == "reload" {
            wake.send_event(Message::Reload).ok();
        } else if event.id() == "close" {
            wake.send_event(Message::Close).ok();
        } else if event.id() == "accounts" {
            wake.send_event(Message::ShowAccounts).ok();
        } else if event.id() == "model" {
            wake.send_event(Message::ShowModel).ok();
        }
    }));
    Some(menu)
}

/// Everything the window thread keeps track of.
struct Windows {
    wake: EventLoopProxy<Message>,
    stop: Arc<AtomicBool>,
    /// Set when the supervising thread has ended.
    done: Arc<AtomicBool>,
    /// Progress while starting, and the reason if something has failed.
    status: Option<Pane>,
    log: Vec<String>,
    error: Option<String>,
    /// The app's interface, once it is running, and the proxy it reaches the app through.
    app: Option<Pane>,
    proxy: Option<Proxy>,
    /// Further windows on the app that its pages have asked for, oldest first.
    further: Vec<Further>,
    /// Where the app is served, and what its web views share (the session with the gateway).
    /// Declared after the windows, which are dropped first.
    app_address: Option<SocketAddr>,
    shared: Option<view::Shared>,
    /// The address to load in the app's window as soon as the window is confined.
    waiting_to_load: Option<String>,
    /// Open questions: the window, and where the answer goes. Dropping an entry answers no.
    questions: HashMap<WindowId, (Pane, mpsc::Sender<Option<String>>)>,
    warnings: HashMap<WindowId, Pane>,
    /// The question about a link, if one is open: its window, and the link if it may be
    /// opened (a window without one only says why a link was not opened).
    link: Option<(Pane, Option<Link>)>,
    asking: Asking,
    /// The window with the mail accounts, if it is open.
    accounts: Option<Pane>,
    /// The local model's server (none if the data directory is not known), and the window
    /// about it, if that is open.
    local: Option<Arc<model::Local>>,
    model: Option<Pane>,
    quitting: bool,
    /// Whether the app has been shown, for the wording when something goes wrong.
    phase: Phase,
}

impl Windows {
    fn show_status(&mut self, target: &EventLoopWindowTarget<Message>) {
        let html = pages::status_page(self.phase, &self.log, self.error.as_deref());
        match &self.status {
            Some(pane) => {
                pane.webview.load_html(&html).ok();
            }
            None => {
                self.status = open_own(target, NAME, (640.0, 420.0), html, &self.wake).ok();
            }
        }
    }

    fn handle(&mut self, message: Message, target: &EventLoopWindowTarget<Message>) -> bool {
        match message {
            Message::Ui(Request::Say(line)) => {
                self.log.push(line);
                if self.app.is_none() && !self.quitting {
                    self.show_status(target);
                }
            }
            Message::Ui(Request::Warn(text)) => self.warn(target, &text),
            Message::Ui(Request::Approve {
                what,
                text,
                problem,
                answer,
            }) => {
                if self.quitting {
                    return false; // dropping `answer` says no
                }
                let html = pages::approval_page(&what, &text, problem.as_deref());
                let title = "Send this to the coding agent?";
                // If the window cannot be opened, `answer` is dropped: not sent.
                if let Ok(pane) = open_own(target, title, (720.0, 560.0), html, &self.wake) {
                    pane.window.set_focus();
                    self.questions.insert(pane.window.id(), (pane, answer));
                }
            }
            Message::Leaving(url) => self.ask_about_link(target, &url),
            Message::Further(url) => self.show_further(target, &url),
            Message::FurtherConfined(id, result) => self.load_further(target, id, result),
            Message::ShowAccounts => self.show_accounts(target),
            Message::ShowModel => self.show_model(target),
            // The user must not be left wondering why the app does not answer any more: the
            // model's window says that the server has stopped and what it printed last, and
            // starts it again.
            Message::ModelEnded => match &self.model {
                Some(_) => self.model_request(model::SHOW.to_string()),
                None => self.show_model(target),
            },
            Message::Settings(from, url) => {
                let window = |pane: &Option<Pane>| pane.as_ref().map(|pane| pane.window.id());
                // Each window can only ask for pages of its own kind.
                if window(&self.accounts) == Some(from) && url.starts_with("accounts:") {
                    self.accounts_request(url);
                } else if window(&self.model) == Some(from) && url.starts_with("model:") {
                    self.model_request(url);
                } else if window(&self.status) == Some(from) {
                    // The only thing that another page can do: open one of the windows.
                    if url == accounts::LIST {
                        self.show_accounts(target);
                    } else if url == model::SHOW {
                        self.show_model(target);
                    }
                }
            }
            Message::ModelPage(html) => {
                if let Some(pane) = &self.model {
                    pane.webview.load_html(&html).ok();
                }
            }
            Message::AccountsPage(html) => {
                if let Some(pane) = &self.accounts {
                    pane.webview.load_html(&html).ok();
                }
            }
            Message::Decided(id, decision, text) => {
                if let Some((_pane, answer)) = self.questions.remove(&id) {
                    // Only the decision to send has a text; anything else sends nothing.
                    answer
                        .send(text.filter(|_| decision == Decision::Send))
                        .ok();
                } else if self.link_window() == Some(id) {
                    self.link_decided(target, decision);
                }
            }
            Message::Started { url, ui_port } => {
                if self.quitting {
                    return false;
                }
                match self.show_app(target, &url, ui_port) {
                    Ok(()) => self.phase = Phase::Running,
                    Err(error) => {
                        self.error = Some(error);
                        self.show_status(target);
                    }
                }
            }
            Message::Confined(result) => {
                let url = self.waiting_to_load.take();
                match (result, &self.app, url) {
                    (Ok(()), Some(pane), Some(url)) => {
                        if let Err(error) = pane.webview.load_url(&url) {
                            self.error = Some(format!("The app could not be shown: {error}"));
                        }
                    }
                    (Err(reason), _, _) => {
                        // Never show the app in a window that is not confined.
                        self.app = None;
                        self.further.clear();
                        self.error = Some(format!(
                            "The window could not be confined to the app, so the app is not \
                             shown. {reason}"
                        ));
                    }
                    _ => {}
                }
                if self.error.is_some() && !self.quitting {
                    self.app = None;
                    self.further.clear();
                    self.show_status(target);
                }
            }
            Message::Ended(result) => {
                if self.quitting {
                    return false; // the sandboxes are being stopped; wait for that
                }
                self.error = Some(result.err().unwrap_or_else(|| "It has stopped.".into()));
                self.app = None;
                self.further.clear();
                self.show_status(target);
            }
            Message::Quit => self.quit(),
            Message::Reload => {
                // Only the app's window, and only once it shows the app: its address stays
                // within the app, which is all the window can load.
                if let (Some(pane), None) = (&self.app, &self.waiting_to_load) {
                    pane.webview.reload().ok();
                }
            }
            Message::Close => {
                // Any window but the main one, which is closed by quitting.
                let main = |pane: &Option<Pane>| {
                    pane.as_ref().is_some_and(|pane| pane.window.is_focused())
                };
                if !main(&self.app) && !main(&self.status) {
                    let focused = self.secondary().find(|window| window.is_focused());
                    if let Some(id) = focused.map(Window::id) {
                        self.closed(id);
                    }
                }
            }
            Message::Stopped => return true,
        }
        false
    }

    /// Every window but the app's and the one that shows the progress of starting.
    fn secondary(&self) -> impl Iterator<Item = &Window> {
        let single = [&self.accounts, &self.model];
        let link = self.link.iter().map(|(pane, _link)| pane);
        let questions = self.questions.values().map(|(pane, _answer)| pane);
        single
            .into_iter()
            .flatten()
            .chain(link)
            .chain(questions)
            .chain(self.warnings.values())
            .chain(self.further.iter().map(|further| &further.pane))
            .map(|pane| &pane.window)
    }

    /// A page of the app asked for a window on `url`, an address of the app: a message in a
    /// window of its own, say. Its web view gave it none. The wrapper opens one of its own,
    /// confined like the first, and loads the address there once it is confined. What the
    /// page decides is the address and no more: not the title of the window, its size or its
    /// place. A page cannot make a window go away either: with as many open as there can be,
    /// the oldest shows the new address.
    fn show_further(&mut self, target: &EventLoopWindowTarget<Message>, url: &str) {
        let (Some(app), Some(proxy), Some(shared)) =
            (self.app_address, &self.proxy, &mut self.shared)
        else {
            return;
        };
        // Not before the app's own window shows the app, and has its session.
        let app_shown = self.app.is_some() && self.waiting_to_load.is_none();
        if self.quitting || !app_shown || url.len() > links::MAX_LENGTH {
            return;
        }
        if let Some(open) = self.further.iter().find(|further| further.url == url) {
            open.pane.window.set_focus();
            return;
        }
        if self.further.len() >= MAX_FURTHER {
            let mut oldest = self.further.remove(0);
            oldest.url = url.to_string();
            // One that is not confined yet loads its address when it is (`load_further`).
            if !oldest.confined || oldest.pane.webview.load_url(url).is_ok() {
                oldest.pane.window.set_focus();
                self.further.push(oldest);
            }
            return;
        }
        // A little down and to the right of the app's window, and of each other.
        let step = 32 * (self.further.len() as i32 + 1);
        let place = self.app.as_ref().and_then(|pane| {
            let corner = pane.window.outer_position().ok()?;
            Some(PhysicalPosition::new(corner.x + step, corner.y + step))
        });
        let stopped = report(self.wake.clone(), app);
        let pane = view::restrict(shared, app, proxy.port(), stopped).and_then(|builder| {
            // The window starts empty. The address is loaded when `FurtherConfined` arrives.
            open_at(target, "Message", (780.0, 820.0), place, move |_window| {
                builder
            })
        });
        match pane {
            Ok(pane) => {
                pane.window.set_focus();
                let (wake, id) = (self.wake.clone(), pane.window.id());
                view::block_other_addresses(&pane.webview, app, move |result| {
                    wake.send_event(Message::FurtherConfined(id, result)).ok();
                });
                self.further.push(Further {
                    url: url.to_string(),
                    confined: false,
                    pane,
                });
            }
            Err(error) => self.not_opened(target, &error),
        }
    }

    /// Says that a further window could not be opened, unless a warning is open already: a
    /// page can ask for windows as often as it likes.
    fn not_opened(&mut self, target: &EventLoopWindowTarget<Message>, error: &str) {
        if self.warnings.is_empty() {
            self.warn(target, &format!("The window was not opened: {error}."));
        }
    }

    /// Loads the address of a further window that is now confined. One that could not be
    /// confined is closed: the app is never shown in a window that is not.
    fn load_further(
        &mut self,
        target: &EventLoopWindowTarget<Message>,
        id: WindowId,
        confined: Result<(), String>,
    ) {
        let Some(index) = self
            .further
            .iter()
            .position(|further| further.pane.window.id() == id)
        else {
            return;
        };
        let further = &mut self.further[index];
        let loaded = confined.and_then(|()| {
            further.confined = true;
            let loaded = further.pane.webview.load_url(&further.url);
            loaded.map_err(|error| error.to_string())
        });
        if let Err(error) = loaded {
            self.further.remove(index);
            self.not_opened(target, &error);
        }
    }

    /// Tells the user something in a window of its own.
    fn warn(&mut self, target: &EventLoopWindowTarget<Message>, text: &str) {
        let html = pages::warning_page(text);
        if let Ok(pane) = open_own(target, "Warning", (520.0, 260.0), html, &self.wake) {
            pane.window.set_focus();
            self.warnings.insert(pane.window.id(), pane);
        }
    }

    /// Opens the window with the mail accounts, or brings it to the front.
    fn show_accounts(&mut self, target: &EventLoopWindowTarget<Message>) {
        if self.quitting {
            return;
        }
        if let Some(pane) = &self.accounts {
            pane.window.set_focus();
            return;
        }
        let html = accounts::waiting_page();
        if let Ok(pane) = open_own(target, "Mail accounts", (760.0, 640.0), html, &self.wake) {
            pane.window.set_focus();
            self.accounts = Some(pane);
            self.accounts_request(accounts::LIST.to_string());
        }
    }

    /// Does what the user asked for in the accounts window, away from the window thread
    /// (the keychain may ask the user, and the gateway may take its time), and shows the
    /// page that answers it.
    fn accounts_request(&self, url: String) {
        static ONE_AT_A_TIME: Mutex<()> = Mutex::new(());
        let wake = self.wake.clone();
        std::thread::spawn(move || {
            let _one = ONE_AT_A_TIME.lock();
            let answer = settings::data_dir().and_then(|data| {
                let store = secrets::open()?;
                Ok(accounts::respond(&data, store.as_ref(), &url))
            });
            let html = match answer {
                Ok(Some(html)) => html,
                // Not an address of the accounts pages: nothing happens.
                Ok(None) => return,
                Err(error) => accounts::failure_page(&error),
            };
            wake.send_event(Message::AccountsPage(html)).ok();
        });
    }

    /// Opens the window about the local model, or brings it to the front.
    fn show_model(&mut self, target: &EventLoopWindowTarget<Message>) {
        if self.quitting {
            return;
        }
        if let Some(pane) = &self.model {
            pane.window.set_focus();
            return;
        }
        let html = model::waiting_page();
        if let Ok(pane) = open_own(target, "Local model", (720.0, 600.0), html, &self.wake) {
            pane.window.set_focus();
            self.model = Some(pane);
            self.model_request(model::SHOW.to_string());
        }
    }

    /// Does what the user asked for in the model's window, away from the window thread
    /// (stopping and starting the server takes a moment), and shows the page that answers.
    fn model_request(&self, url: String) {
        let (wake, local) = (self.wake.clone(), self.local.clone());
        std::thread::spawn(move || {
            let html = match &local {
                Some(local) => match local.respond(&url) {
                    Some(html) => html,
                    // Not an address of the model's pages: nothing happens.
                    None => return,
                },
                None => pages::warning_page(
                    "The directory with Email Triage's data is not known, so there is no \
                     model to show.",
                ),
            };
            wake.send_event(Message::ModelPage(html)).ok();
        });
    }

    fn link_window(&self) -> Option<WindowId> {
        self.link.as_ref().map(|(pane, _link)| pane.window.id())
    }

    /// A page in the app's window was stopped from going to `url`. If that is an address that
    /// may be opened in the browser, the user is asked, in a window that the page has no part
    /// in except for the address. `Asking` says when: never while such a window is open.
    fn ask_about_link(&mut self, target: &EventLoopWindowTarget<Message>, url: &str) {
        let now = Instant::now();
        if self.quitting || self.app.is_none() || !self.asking.may_ask(now) {
            return;
        }
        let (title, html, link) = match Link::parse(url) {
            Ok(link) => ("Open this link?", pages::link_page(&link), Some(link)),
            Err(refused) if links::worth_mentioning(url) => (
                "Link not opened",
                pages::refused_link_page(url, refused.reason()),
                None,
            ),
            // Not a link that anyone could have clicked: stopped, and that is all.
            Err(_) => return,
        };
        if let Ok(pane) = open_own(target, title, (640.0, 420.0), html, &self.wake) {
            pane.window.set_focus();
            self.link = Some((pane, link));
            self.asking.asked(now);
        }
    }

    fn link_decided(&mut self, target: &EventLoopWindowTarget<Message>, decision: Decision) {
        let now = Instant::now();
        let open = match decision {
            // Too soon after the window appeared to be an answer to it: it stays open.
            Decision::Open if !self.asking.yes_counts(now) => return,
            Decision::Open => true,
            Decision::DoNotOpen => false,
            // Not an answer that this window offers.
            Decision::Send | Decision::DoNotSend => return,
        };
        let link = self.link.take().and_then(|(_pane, link)| link);
        self.asking.answered(now);
        if let (true, Some(link)) = (open, link)
            && let Err(error) = links::open(&link)
        {
            let html = pages::refused_link_page(link.as_str(), &error);
            if let Ok(pane) = open_own(target, "Link not opened", (640.0, 420.0), html, &self.wake)
            {
                self.link = Some((pane, None));
                self.asking.asked(now);
            }
        }
    }

    fn show_app(
        &mut self,
        target: &EventLoopWindowTarget<Message>,
        url: &str,
        ui_port: u16,
    ) -> Result<(), String> {
        let app = SocketAddr::from((Ipv4Addr::LOCALHOST, ui_port));
        let proxy = Proxy::start(app).map_err(|error| format!("no proxy: {error}"))?;
        let proxy_port = proxy.port();
        let stopped = report(self.wake.clone(), app);
        let shared = self.shared.insert(view::Shared::new()?);
        let builder = view::restrict(shared, app, proxy_port, stopped)?;
        // The window starts empty. The app is loaded when `Confined` arrives.
        let pane = open(target, NAME, (1180.0, 800.0), move |_window| builder)?;
        pane.window.set_focus();
        let wake = self.wake.clone();
        view::block_other_addresses(&pane.webview, app, move |result| {
            wake.send_event(Message::Confined(result)).ok();
        });
        self.waiting_to_load = Some(url.to_string());
        self.proxy = Some(proxy);
        self.app_address = Some(app);
        self.app = Some(pane);
        self.status = None;
        Ok(())
    }

    /// The user wants to quit: refuse what is still open, stop the sandboxes, then exit.
    fn quit(&mut self) {
        if self.quitting {
            return;
        }
        self.quitting = true;
        self.stop.store(true, Ordering::SeqCst);
        self.questions.clear();
        self.warnings.clear();
        self.link = None;
        self.accounts = None;
        self.model = None;
        self.further.clear();
        self.app = None;
        // Its memory is free again while the containers are still being stopped.
        if let Some(local) = &self.local {
            local.stop();
        }
        if let Some(pane) = &self.status {
            self.log.push("Stopping ...".into());
            pane.webview
                .load_html(&pages::status_page(Phase::Stopping, &self.log, None))
                .ok();
        }
        let (wake, done) = (self.wake.clone(), self.done.clone());
        std::thread::spawn(move || {
            // Also ends a coding agent that is still working: its container goes away.
            run::down(&DockerCli);
            // If the user quit while things were still starting, the supervising thread may
            // create a container after this. Give it a moment to notice, then clear up again.
            let patience = std::time::Instant::now();
            while !done.load(Ordering::SeqCst) && patience.elapsed().as_secs() < 20 {
                std::thread::sleep(std::time::Duration::from_millis(200));
            }
            run::down(&DockerCli);
            if let Ok(data) = settings::data_dir() {
                std::fs::remove_file(data.join("session.json")).ok();
            }
            wake.send_event(Message::Stopped).ok();
        });
    }

    fn closed(&mut self, id: WindowId) {
        let main = [&self.app, &self.status]
            .iter()
            .any(|pane| pane.as_ref().is_some_and(|pane| pane.window.id() == id));
        if main {
            self.quit();
        } else if self.link_window() == Some(id) {
            self.link = None;
            self.asking.answered(Instant::now());
        } else if self.accounts.as_ref().map(|pane| pane.window.id()) == Some(id) {
            self.accounts = None;
        } else if self.model.as_ref().map(|pane| pane.window.id()) == Some(id) {
            self.model = None;
        } else if let Some(index) = self
            .further
            .iter()
            .position(|further| further.pane.window.id() == id)
        {
            self.further.remove(index);
        } else {
            // Closing a question without answering it means no.
            self.questions.remove(&id);
            self.warnings.remove(&id);
        }
    }
}

fn main() {
    // Started by the wrapper itself, to run the model's server for as long as the wrapper
    // lives (see `model.rs`). Nothing else of the program is used then.
    let mut own_arguments = std::env::args_os().skip(1);
    if own_arguments
        .next()
        .is_some_and(|first| first == model::SUPERVISE)
    {
        let record = own_arguments.next().map(std::path::PathBuf::from);
        let port = own_arguments
            .next()
            .and_then(|port| port.to_str()?.parse::<u16>().ok());
        let socket = own_arguments.next().map(std::path::PathBuf::from);
        let (Some(record), Some(port), Some(socket)) = (record, port, socket) else {
            std::process::exit(2);
        };
        let command: Vec<std::ffi::OsString> = own_arguments.collect();
        std::process::exit(model::supervise(&record, port, &socket, &command));
    }

    let arguments: Vec<String> = std::env::args().skip(1).collect();
    match arguments.iter().map(String::as_str).collect::<Vec<_>>()[..] {
        [] => {}
        ["--self-test"] => std::process::exit(selftest::run(true)),
        ["--self-test-control"] => std::process::exit(selftest::run(false)),
        ["--check"] => std::process::exit(check_ahead()),
        _ => {
            eprintln!("usage: email-triage [--check | --self-test | --self-test-control]");
            std::process::exit(2);
        }
    }

    // Before any thread is started: as an application, the wrapper does not get the search
    // path on which `docker` is found (see `environment.rs`).
    let home = std::env::var_os("HOME").map(std::path::PathBuf::from);
    let path = std::env::var_os("PATH").unwrap_or_default();
    if let Some(path) = environment::search_path(&path, home.as_deref(), |place| place.is_dir()) {
        // SAFETY: no other thread exists yet that could read the environment.
        unsafe { std::env::set_var("PATH", path) };
    }

    let event_loop = EventLoopBuilder::<Message>::with_user_event().build();
    let wake = event_loop.create_proxy();
    let local = match (settings::data_dir(), std::env::current_exe()) {
        (Ok(data), Ok(program)) => {
            let wake = Mutex::new(wake.clone());
            let ended = move || {
                if let Ok(wake) = wake.lock() {
                    wake.send_event(Message::ModelEnded).ok();
                }
            };
            Some(Arc::new(model::Local::new(
                data,
                program,
                model::SANDBOX,
                std::env::var_os("PATH").unwrap_or_default(),
                home.clone(),
                ended,
            )))
        }
        _ => None,
    };
    let stop = Arc::new(AtomicBool::new(false));
    let done = Arc::new(AtomicBool::new(false));
    #[cfg(target_os = "macos")]
    let _menu = menu_bar(wake.clone());

    let mut windows = Windows {
        wake: wake.clone(),
        stop: stop.clone(),
        done: done.clone(),
        status: None,
        log: Vec::new(),
        error: None,
        app: None,
        proxy: None,
        further: Vec::new(),
        app_address: None,
        shared: None,
        waiting_to_load: None,
        questions: HashMap::new(),
        warnings: HashMap::new(),
        link: None,
        asking: Asking::default(),
        accounts: None,
        local: local.clone(),
        model: None,
        quitting: false,
        phase: Phase::Starting,
    };
    let mut started = false;

    event_loop.run(move |event, target, control_flow| {
        *control_flow = ControlFlow::Wait;
        match event {
            Event::NewEvents(tao::event::StartCause::Init) if !started => {
                started = true;
                windows.show_status(target);
                let (wake, stop, done) = (wake.clone(), stop.clone(), done.clone());
                let web_view = wry::webview_version()
                    .map_err(|error| format!("the version of the web view: {error}"));
                let local = local.clone();
                std::thread::spawn(move || supervise(wake, stop, done, web_view, local));
            }
            Event::UserEvent(message) => {
                if windows.handle(message, target) {
                    *control_flow = ControlFlow::Exit;
                }
            }
            // Destroyed: the window went away without asking (possible on some systems).
            Event::WindowEvent {
                event: WindowEvent::CloseRequested | WindowEvent::Destroyed,
                window_id,
                ..
            } => windows.closed(window_id),
            // The program is ending without the user having quit in one of the ways above
            // (from the Dock, say): the containers must not be left running.
            Event::LoopDestroyed if !windows.quitting => {
                windows.stop.store(true, Ordering::SeqCst);
                if let Some(local) = &windows.local {
                    local.stop();
                }
                run::down(&DockerCli);
            }
            _ => {}
        }
    })
}
