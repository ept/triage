//! Starting everything and supervising it: what `triage up` does, and what the wrapper app does
//! when it is opened.
//!
//! Whatever needs the user (progress, warnings, and above all the approval of each message to
//! the coding agent) goes through a [`Frontend`], so that the command line and the wrapper app
//! share everything else.

use std::path::{Path, PathBuf};
use std::time::Duration;

use serde_json::{Value, json};

use crate::agent::{self, AgentEvent};
use crate::control::{Control, ControlError};
use crate::deploy::{self, Outcome};
use crate::docker::Docker;
use crate::sandbox;
use crate::secrets::{self, SecretStore};
use crate::settings::{self, HostConfig, Session, State};

/// How the user is told things and asked things.
pub trait Frontend {
    /// Reports what is happening.
    fn say(&self, text: &str);

    /// A warning that the user must not miss.
    fn warn(&self, text: &str);

    /// Shows the exact text that the app wants to send to the coding agent, and asks the user
    /// whether to send it. `kind` is `feature`, `bug` or `reply`. This must not be shown inside
    /// the app's own web interface, which may be compromised.
    ///
    /// The user may change the text before they approve it. The answer is the text that they
    /// approve, as they left it, or `None` if they do not approve. `problem`, if there is
    /// one, says why the text that they approved a moment ago cannot be sent; `text` is then
    /// that text, for them to change again.
    fn approve(
        &self,
        kind: &str,
        text: &str,
        problem: Option<&str>,
    ) -> Result<Option<String>, String>;

    /// Whether the user has asked for everything to be stopped.
    fn stopping(&self) -> bool {
        false
    }
}

/// What kind of message the app wants to send to the coding agent, in words.
pub fn describe_kind(kind: &str) -> &'static str {
    match kind {
        "feature" => "a request for a change to the app",
        "bug" => "a bug report",
        "reply" => "a reply to the coding agent",
        _ => "a message",
    }
}

/// Everything that is known about the sandboxes once they are running.
pub struct Running {
    pub control: Control,
    pub config: HostConfig,
    layout: sandbox::Layout,
    state: State,
    state_path: PathBuf,
}

pub fn load_config(data: &Path) -> Result<HostConfig, String> {
    settings::read(&data.join("host.json"))?
        .ok_or_else(|| "not set up yet; run `triage init --repo <path>` first".to_string())
}

pub fn load_accounts(store: &dyn SecretStore) -> Result<Vec<Value>, String> {
    let Some(text) = store.get(secrets::ACCOUNTS)? else {
        return Ok(Vec::new());
    };
    let value: Value =
        serde_json::from_str(&text).map_err(|_| "the stored accounts are corrupt".to_string())?;
    Ok(value["accounts"].as_array().cloned().unwrap_or_default())
}

/// Stops and removes the containers.
pub fn down(docker: &dyn Docker) {
    for container in [sandbox::APP, sandbox::GATEWAY, sandbox::CODING] {
        docker.run(&sandbox::remove(container), &[]).ok();
    }
}

pub fn image_exists(docker: &dyn Docker, image: &str) -> bool {
    let args: Vec<String> = ["image", "inspect", "--format", "ok", image]
        .iter()
        .map(|s| s.to_string())
        .collect();
    docker.run(&args, &[]).is_ok()
}

pub fn report(outcome: &Outcome) -> String {
    match outcome {
        Outcome::Unchanged => "The app is up to date.".into(),
        Outcome::Updated { image } => format!("The app was updated ({image})."),
        Outcome::BuildFailed { reason } => format!(
            "The new version of the app could not be built, so the previous version keeps \
             running.\n{reason}"
        ),
        Outcome::RolledBack { failed_image } => format!(
            "The new version of the app ({failed_image}) did not start properly; the previous \
             version was restored."
        ),
        Outcome::Failed { failed_image } => {
            format!(
                "The app ({failed_image}) did not start properly, and there is no previous version."
            )
        }
    }
}

/// Creates the networks and containers, hands the accounts to the gateway, and brings the app
/// up to date with the committed source.
/// What Docker says about the gateway's container.
#[derive(Clone, Debug, PartialEq, Eq)]
enum Container {
    Running,
    /// Not running, with how to put that in a sentence about the container.
    Stopped(String),
    /// Docker did not answer, as it may not for a while after the computer has slept.
    Unknown,
}

fn gateway_container(docker: &dyn Docker) -> Container {
    let Ok(listing) = docker.run(&sandbox::list_containers(sandbox::GATEWAY), &[]) else {
        return Container::Unknown;
    };
    match sandbox::state_in_listing(&listing, sandbox::GATEWAY) {
        None => Container::Stopped("no longer exists".into()),
        Some("running" | "restarting" | "paused") => Container::Running,
        Some(state) => Container::Stopped(format!("is {state}")),
    }
}

/// What to do about a request for the status that was not answered.
#[derive(Debug, PartialEq, Eq)]
enum Unanswered {
    KeepTrying,
    /// As before, and it has gone on for long enough to tell the user.
    SayAndKeepTrying,
    /// The gateway's container is not running: there is nothing to wait for.
    GiveUp(String),
}

/// Keeps track of a time during which the gateway does not answer.
///
/// That happens without anything being wrong: when the computer wakes from sleep, Docker's
/// virtual machine takes a while to answer, and requests that were under way hang. So
/// supervision does not end because of time that has passed (which sleep distorts anyway),
/// but only when Docker says that the gateway's container is not running.
#[derive(Default)]
struct Outage {
    unanswered: u32,
}

impl Outage {
    /// After this many requests in a row without an answer, Docker is asked for the first
    /// time, and again after each further round of [`Outage::ASK_EVERY`].
    const ASK_AFTER: u32 = 3;
    const ASK_EVERY: u32 = 10;
    /// After this many, the user is told (once per outage).
    const SAY_AFTER: u32 = 20;

    /// Another request was not answered. `container` asks Docker about the gateway.
    fn another(&mut self, container: impl FnOnce() -> Container) -> Unanswered {
        self.unanswered += 1;
        let ask = self.unanswered >= Self::ASK_AFTER
            && (self.unanswered - Self::ASK_AFTER).is_multiple_of(Self::ASK_EVERY);
        if ask && let Container::Stopped(state) = container() {
            return Unanswered::GiveUp(state);
        }
        if self.unanswered == Self::SAY_AFTER {
            Unanswered::SayAndKeepTrying
        } else {
            Unanswered::KeepTrying
        }
    }

    /// A request was answered. Returns whether the user had been told of an outage.
    fn over(&mut self) -> bool {
        let told = self.unanswered >= Self::SAY_AFTER;
        self.unanswered = 0;
        told
    }
}

/// Makes sure, at the end of starting, that the app answers. `deploy` waits for a version
/// that it starts itself, but when the committed version is the one from last time, the app
/// was started only a moment ago and `deploy` returns at once. Whoever opens the app right
/// then (the wrapper does, by itself) would get the gateway's error instead of the app.
fn wait_for_app(outcome: &Outcome, healthy: &dyn Fn() -> bool) -> Result<(), String> {
    if matches!(outcome, Outcome::Failed { .. }) {
        return Err(
            "The app is not running: it did not start properly, and there is no previous \
             version to go back to."
                .into(),
        );
    }
    if healthy() {
        return Ok(());
    }
    Err(format!(
        "The app does not answer. `docker logs {}` shows what it has printed.",
        sandbox::APP
    ))
}

pub fn start(
    data: &Path,
    docker: &dyn Docker,
    rebuild: bool,
    frontend: &dyn Frontend,
) -> Result<Running, String> {
    let config = load_config(data)?;
    settings::create_directories(data)?;
    let layout = settings::layout(data, &config);
    let store = secrets::open()?;
    let accounts = load_accounts(store.as_ref())?;
    let llm_key = store.get(secrets::LLM_API_KEY)?;
    let coding_key = store.get(secrets::CODING_API_KEY)?;

    if !image_exists(docker, sandbox::GATEWAY_IMAGE) {
        return Err("the gateway image has not been built; run `triage build-gateway`".into());
    }
    if !image_exists(docker, sandbox::CODING_IMAGE) {
        frontend.say("Building the coding sandbox image (this takes a while the first time) ...");
        if !docker.interactive(&sandbox::build_coding(&config.repo)?)? {
            return Err("building the coding sandbox image failed".into());
        }
    }

    for network in sandbox::create_networks() {
        // Fails harmlessly if the network exists already.
        docker.run(&network, &[]).ok();
    }
    down(docker);

    let session = Session {
        control_token: settings::random_token()?,
        ui_token: settings::random_token()?,
    };
    settings::write(&data.join("session.json"), &session)?;
    let mut env = vec![
        (sandbox::ENV_CONTROL_TOKEN, session.control_token.as_str()),
        (sandbox::ENV_UI_TOKEN, session.ui_token.as_str()),
    ];
    if let Some(key) = &llm_key {
        env.push((sandbox::ENV_LLM_API_KEY, key.as_str()));
    }
    frontend.say("Starting the gateway ...");
    docker.run(&sandbox::create_gateway(&layout)?, &env)?;
    docker.run(&sandbox::connect_gateway(), &[])?;
    docker.run(&["start".to_string(), sandbox::GATEWAY.to_string()], &[])?;
    let control = Control::new(
        config.control_port,
        config.ui_port,
        &session.control_token,
        &session.ui_token,
    );
    control.wait_until_ready(Duration::from_secs(30))?;
    control
        .set_accounts(&json!({"accounts": accounts}))
        .map_err(|error| error.to_string())?;
    frontend.say(&format!("{} account(s) configured.", accounts.len()));
    if config.llm_port.is_none() && config.llm_model.is_none() {
        frontend.say("No local model is set up; the app cannot answer questions.");
    }

    frontend.say("Starting the coding sandbox ...");
    let coding_env: Vec<(&str, &str)> = coding_key
        .as_deref()
        .map(|key| vec![(sandbox::ENV_CODING_API_KEY, key)])
        .unwrap_or_default();
    docker.run(
        &sandbox::run_coding(&layout, coding_key.is_some())?,
        &coding_env,
    )?;

    let state_path = data.join("state.json");
    let mut state: State = settings::read(&state_path)?.unwrap_or_default();
    let healthy = || control.wait_until_app_is_healthy(Duration::from_secs(90));
    frontend.say("Building and starting the app ...");
    // Start what worked last time, then bring it up to date.
    deploy::start_current(docker, &layout, &state).ok();
    let outcome = deploy::deploy(docker, &layout, &mut state, rebuild, &healthy)?;
    settings::write(&state_path, &state)?;
    frontend.say(&report(&outcome));
    wait_for_app(&outcome, &healthy)?;

    Ok(Running {
        control,
        config,
        layout,
        state,
        state_path,
    })
}

/// Waits for things that need the user or the coding agent: change requests that want
/// approval, and warnings from the gateway. Returns when the frontend says that the user wants
/// to stop, or with an error when the gateway can no longer be reached.
pub fn supervise(
    docker: &dyn Docker,
    running: &mut Running,
    frontend: &dyn Frontend,
) -> Result<(), String> {
    let Running {
        control,
        config,
        layout,
        state,
        state_path,
    } = running;
    let mut warnings_seen = 0;
    let mut outage = Outage::default();
    loop {
        if frontend.stopping() {
            return Ok(());
        }
        std::thread::sleep(Duration::from_secs(1));
        let status = match control.status() {
            Ok(status) => {
                if outage.over() {
                    frontend.say("The gateway answers again.");
                }
                status
            }
            Err(error) => match outage.another(|| gateway_container(docker)) {
                Unanswered::KeepTrying => continue,
                Unanswered::SayAndKeepTrying => {
                    frontend.say(&format!(
                        "The gateway does not answer ({error}). Still trying ..."
                    ));
                    continue;
                }
                Unanswered::GiveUp(state) => {
                    return Err(format!(
                        "The gateway has stopped (its container {state}), and the app cannot \
                         work without it. Quit and start again."
                    ));
                }
            },
        };

        let warnings = status["deletion_warnings"]
            .as_array()
            .cloned()
            .unwrap_or_default();
        for warning in warnings.iter().skip(warnings_seen) {
            frontend.warn(&format!(
                "{} messages were moved to the trash in account {} within {} minutes.",
                warning["count"], warning["account"], warning["window_minutes"]
            ));
        }
        warnings_seen = warnings.len();

        if status["pending_change_requests"].as_u64().unwrap_or(0) == 0 {
            continue;
        }
        // From here on, a request to the gateway that fails is not the end either: what was
        // not decided is still waiting at the next round, and the user is asked again.
        let Ok(requests) = control.pending_change_requests() else {
            continue;
        };
        for request in requests {
            let (Some(id), Some(kind), Some(text)) = (
                request["id"].as_str(),
                request["kind"].as_str(),
                request["text"].as_str(),
            ) else {
                continue;
            };
            let text = match decide(control, frontend, id, kind, text)? {
                Decided::Send(text) => text,
                Decided::NotSent => {
                    frontend.say("Not sent.\n");
                    continue;
                }
                // Nothing is sent unless the gateway has recorded the approval.
                Decided::Unrecorded(error) => {
                    frontend.say(&format!(
                        "Not sent: the gateway could not be told of the decision ({error}).\n"
                    ));
                    break;
                }
            };
            run_agent(docker, control, config, id, kind, &text, frontend);
            let healthy = || control.wait_until_app_is_healthy(Duration::from_secs(90));
            let message = match deploy::deploy(docker, layout, state, false, &healthy) {
                Ok(outcome) => report(&outcome),
                Err(error) => format!("The app could not be updated: {error}"),
            };
            settings::write(state_path, state)?;
            frontend.say(&format!("{message}\n"));
            control.push_coding_event(Some(id), "status", &message).ok();
        }
    }
}

/// What became of a message that the app wants to send to the coding agent.
enum Decided {
    /// The user approved this text, and the gateway has recorded that.
    Send(String),
    NotSent,
    /// The gateway did not take the decision, for the reason given.
    Unrecorded(String),
}

/// Asks the user about a message for the coding agent, and has the gateway record the answer.
///
/// The user may have changed the text. What they approve is held to the same rules as what
/// the app submits (plain text, of limited length, with nothing invisible in it); the
/// gateway applies them, and if the text breaks one, the user is shown why and asked again,
/// with the text as they left it. What is sent in the end is the text that the gateway has
/// recorded as approved, and nothing else.
fn decide(
    control: &Control,
    frontend: &dyn Frontend,
    id: &str,
    kind: &str,
    text: &str,
) -> Result<Decided, String> {
    let mut shown = text.to_string();
    let mut problem: Option<String> = None;
    loop {
        let Some(answer) = frontend.approve(kind, &shown, problem.as_deref())? else {
            return Ok(match control.decide(id, false, None) {
                Ok(_) => Decided::NotSent,
                Err(error) => Decided::Unrecorded(error.to_string()),
            });
        };
        // A form sends line ends in its own way; the gateway keeps them as the app wrote
        // them. A text that only differs in that has not been changed.
        let answer = answer.replace("\r\n", "\n");
        let changed = (answer != text).then_some(answer.as_str());
        match control.decide(id, true, changed) {
            Ok(recorded) => {
                let unchanged = if changed.is_some() { &answer } else { text };
                return Ok(Decided::Send(
                    recorded.unwrap_or_else(|| unchanged.to_string()),
                ));
            }
            Err(ControlError::Refused {
                status: 400 | 403,
                message,
            }) if changed.is_some() => {
                problem = Some(message);
                shown = answer;
            }
            Err(error) => return Ok(Decided::Unrecorded(error.to_string())),
        }
    }
}

fn run_agent(
    docker: &dyn Docker,
    control: &Control,
    config: &HostConfig,
    id: &str,
    kind: &str,
    text: &str,
    frontend: &dyn Frontend,
) {
    let input = match kind {
        "bug" => format!(
            "The app running in the email sandbox reports the following bug. Diagnose it, fix \
             it, add a test, and commit.\n\n{text}"
        ),
        _ => text.to_string(),
    };
    frontend.say("The coding agent is working ...");
    let mut finished = false;
    let args = agent::command(config.coding_model.as_deref(), kind == "reply");
    let result = docker.stream(&args, &input, &mut |line| {
        for event in agent::parse_line(line) {
            let (event_kind, event_text) = event.kind_and_text();
            match &event {
                AgentEvent::Status(status) => frontend.say(&format!("  · {status}")),
                AgentEvent::Text(text) => {
                    frontend.say(&format!("  {}", text.replace('\n', "\n  ")))
                }
                AgentEvent::Done { .. } => finished = true,
            }
            control
                .push_coding_event(Some(id), event_kind, event_text)
                .ok();
        }
    });
    if !finished {
        let message = match result {
            Ok(_) => "The coding agent stopped without finishing. Is it logged in? (`triage coding-login`)"
                .to_string(),
            Err(error) => format!("The coding agent could not be run: {error}"),
        };
        frontend.say(&message);
        control.push_coding_event(Some(id), "done", &message).ok();
    }
}

#[cfg(test)]
mod tests {
    use std::cell::{Cell, RefCell};
    use std::io::{BufRead, BufReader, Read, Write};
    use std::net::TcpListener;
    use std::sync::{Arc, Mutex};

    use super::*;

    const TREE: &str = "0123456789abcdef0123456789abcdef01234567";
    const TEXT: &str = "Please add a dark mode.";

    type Requests = Arc<Mutex<Vec<(String, Value)>>>;

    /// A stand-in for the gateway's control API with one change request waiting. Records
    /// every request line and body.
    fn gateway() -> (u16, Requests) {
        gateway_that(true)
    }

    /// As [`gateway`]; if not `records_decisions`, it answers a decision with an error.
    fn gateway_that(records_decisions: bool) -> (u16, Requests) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let requests: Requests = Arc::default();
        let seen = requests.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(stream) = stream else { return };
                let mut reader = BufReader::new(stream);
                let mut request_line = String::new();
                reader.read_line(&mut request_line).unwrap();
                let mut length = 0;
                loop {
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    if line.trim_end().is_empty() {
                        break;
                    }
                    if let Some((name, value)) = line.split_once(':')
                        && name.eq_ignore_ascii_case("content-length")
                    {
                        length = value.trim().parse().unwrap();
                    }
                }
                let mut content = vec![0; length];
                reader.read_exact(&mut content).unwrap();
                let request = request_line.trim_end().trim_end_matches(" HTTP/1.1");
                let sent: Value = serde_json::from_slice(&content).unwrap_or(Value::Null);
                // As the gateway: a text that breaks its rules decides nothing.
                let too_long = sent["text"].as_str().is_some_and(|text| text.len() > 60);
                let body = if request.ends_with("/decision") && too_long {
                    json!({"error": {"code": "bad_request", "message": "the text is too long"}})
                } else if request.ends_with("/decision") {
                    json!({"id": "cr-7", "text": sent["text"].as_str().unwrap_or(TEXT)})
                } else if request.ends_with("/status") {
                    json!({
                        "pending_change_requests": 1,
                        "deletion_warnings":
                            [{"count": 40, "account": "work", "window_minutes": 10}],
                    })
                } else if request.contains("change-requests?state=pending") {
                    json!({"change_requests": [{"id": "cr-7", "kind": "feature", "text": TEXT}]})
                } else {
                    json!({})
                }
                .to_string();
                seen.lock().unwrap().push((request.to_string(), sent));
                let outcome = if request.ends_with("/decision") && !records_decisions {
                    "500 Internal Server Error"
                } else if request.ends_with("/decision") && too_long {
                    "400 Bad Request"
                } else {
                    "200 OK"
                };
                let response = format!(
                    "HTTP/1.1 {outcome}\r\nContent-Type: application/json\r\n\
                     Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                reader.get_mut().write_all(response.as_bytes()).unwrap();
            }
        });
        (port, requests)
    }

    /// Answers every question with `answer`, and asks for a stop once it has been asked.
    struct Scripted {
        answer: bool,
        /// What the user makes of the text, one for each time they are asked; when these
        /// run out, they leave the text as it is shown.
        edits: RefCell<Vec<String>>,
        said: RefCell<Vec<String>>,
        warned: RefCell<Vec<String>>,
        asked: RefCell<Vec<(String, String)>>,
        problems: RefCell<Vec<Option<String>>>,
        done: Cell<bool>,
    }

    impl Scripted {
        fn new(answer: bool) -> Self {
            Scripted {
                answer,
                edits: RefCell::default(),
                said: RefCell::default(),
                warned: RefCell::default(),
                asked: RefCell::default(),
                problems: RefCell::default(),
                done: Cell::new(false),
            }
        }

        fn editing(edits: &[&str]) -> Self {
            let frontend = Scripted::new(true);
            *frontend.edits.borrow_mut() = edits.iter().map(|edit| edit.to_string()).collect();
            frontend
        }
    }

    impl Frontend for Scripted {
        fn say(&self, text: &str) {
            self.said.borrow_mut().push(text.to_string());
        }

        fn warn(&self, text: &str) {
            self.warned.borrow_mut().push(text.to_string());
        }

        fn approve(
            &self,
            kind: &str,
            text: &str,
            problem: Option<&str>,
        ) -> Result<Option<String>, String> {
            self.asked
                .borrow_mut()
                .push((kind.to_string(), text.to_string()));
            self.problems.borrow_mut().push(problem.map(str::to_string));
            self.done.set(true);
            let mut edits = self.edits.borrow_mut();
            let edited = if edits.is_empty() {
                text.to_string()
            } else {
                edits.remove(0)
            };
            Ok(self.answer.then_some(edited))
        }

        fn stopping(&self) -> bool {
            self.done.get()
        }
    }

    /// Plays a coding agent that says one thing and finishes, and a repository whose app is
    /// the version that is already running.
    #[derive(Default)]
    struct FakeDocker {
        calls: RefCell<Vec<String>>,
        inputs: RefCell<Vec<String>>,
        /// What a listing of containers gives, if a test says so.
        containers: RefCell<Option<Result<String, String>>>,
    }

    impl Docker for FakeDocker {
        fn run(&self, args: &[String], _env: &[(&str, &str)]) -> Result<String, String> {
            self.calls.borrow_mut().push(args.join(" "));
            if args[0] == "ps"
                && let Some(listing) = self.containers.borrow().clone()
            {
                return listing;
            }
            Ok(TREE.to_string())
        }

        fn pipe(&self, _from: &[String], _to: &[String]) -> Result<(), String> {
            panic!("nothing is to be built in this test");
        }

        fn stream(
            &self,
            args: &[String],
            input: &str,
            on_line: &mut dyn FnMut(&str),
        ) -> Result<bool, String> {
            self.calls.borrow_mut().push(args.join(" "));
            self.inputs.borrow_mut().push(input.to_string());
            on_line(
                r#"{"type":"assistant","message":{"content":[{"type":"text","text":"Done."}]}}"#,
            );
            on_line(r#"{"type":"result","is_error":false,"result":"Added a dark mode."}"#);
            Ok(true)
        }

        fn interactive(&self, _args: &[String]) -> Result<bool, String> {
            panic!("nothing is interactive in this test");
        }
    }

    fn running(port: u16, directory: &Path) -> Running {
        let config = HostConfig {
            repo: directory.join("repo"),
            control_port: port,
            ui_port: port,
            llm_port: None,
            llm_model: None,
            coding_model: None,
            grants: Vec::new(),
        };
        Running {
            control: Control::new(port, port, "control-token", "ui-token"),
            layout: settings::layout(directory, &config),
            config,
            state: State {
                generation: 3,
                current_image: Some("triage-app:3".into()),
                current_tree: Some(TREE.into()),
            },
            state_path: directory.join("state.json"),
        }
    }

    fn sent(requests: &Requests, part: &str) -> Vec<Value> {
        let requests = requests.lock().unwrap();
        requests
            .iter()
            .filter(|(line, _)| line.starts_with("POST") && line.contains(part))
            .map(|(_, body)| body.clone())
            .collect()
    }

    #[test]
    fn a_gateway_that_does_not_answer_is_waited_for_while_its_container_runs() {
        let asked = Cell::new(0);
        let running = || {
            asked.set(asked.get() + 1);
            Container::Running
        };
        let mut outage = Outage::default();
        // Ten minutes without an answer, and Docker itself not answering half of the time.
        let mut said = 0;
        for round in 1..=600 {
            let verdict = if round % 2 == 0 {
                outage.another(running)
            } else {
                outage.another(|| {
                    asked.set(asked.get() + 1);
                    Container::Unknown
                })
            };
            match verdict {
                Unanswered::KeepTrying => {}
                Unanswered::SayAndKeepTrying => said += 1,
                Unanswered::GiveUp(state) => panic!("gave up in round {round}: {state}"),
            }
        }
        assert_eq!(said, 1);
        // Docker is not asked every second.
        assert_eq!(asked.get(), 60);
        assert!(outage.over());
        assert!(!outage.over());
    }

    #[test]
    fn a_short_gap_is_not_mentioned_and_does_not_involve_docker() {
        let mut outage = Outage::default();
        for _ in 0..2 {
            let verdict = outage.another(|| panic!("Docker is not asked yet"));
            assert_eq!(verdict, Unanswered::KeepTrying);
        }
        assert!(!outage.over());
        // The count starts afresh after an answer.
        let verdict = outage.another(|| panic!("Docker is not asked yet"));
        assert_eq!(verdict, Unanswered::KeepTrying);
    }

    #[test]
    fn a_gateway_whose_container_has_stopped_is_given_up() {
        let mut outage = Outage::default();
        let stopped = || Container::Stopped("is exited".into());
        assert_eq!(outage.another(stopped), Unanswered::KeepTrying);
        assert_eq!(outage.another(stopped), Unanswered::KeepTrying);
        assert_eq!(
            outage.another(stopped),
            Unanswered::GiveUp("is exited".into())
        );
    }

    #[test]
    fn docker_is_asked_about_the_gateway_by_name() {
        let docker = FakeDocker::default();
        for (listing, expected) in [
            (Ok("triage-gateway running\n"), Container::Running),
            (Ok("triage-gateway paused\n"), Container::Running),
            (
                Ok("triage-gateway exited\n"),
                Container::Stopped("is exited".into()),
            ),
            (
                Ok("triage-gateway-2 running\n"),
                Container::Stopped("no longer exists".into()),
            ),
            (Ok(""), Container::Stopped("no longer exists".into())),
            (
                Err("Cannot connect to the Docker daemon"),
                Container::Unknown,
            ),
        ] {
            *docker.containers.borrow_mut() = Some(listing.map(String::from).map_err(String::from));
            assert_eq!(gateway_container(&docker), expected, "{listing:?}");
        }
        assert!(docker.calls.borrow()[0].starts_with("ps --all --filter name=triage-gateway"));
    }

    #[test]
    fn supervision_ends_when_the_gateway_is_gone_and_says_so() {
        // Nothing listens on this port any more.
        let port = {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            listener.local_addr().unwrap().port()
        };
        let docker = FakeDocker::default();
        *docker.containers.borrow_mut() = Some(Ok("triage-gateway exited\n".into()));
        let frontend = Scripted::new(true);
        let directory = tempfile::tempdir().unwrap();
        let mut running = running(port, directory.path());

        let error = supervise(&docker, &mut running, &frontend).unwrap_err();
        assert!(error.contains("The gateway has stopped"), "{error}");
        assert!(error.contains("is exited"), "{error}");
        assert!(frontend.asked.borrow().is_empty());
    }

    #[test]
    fn starting_waits_for_an_app_that_was_only_just_started() {
        use std::cell::Cell;
        // The usual start: nothing new to deploy, and the app needs a moment to come up.
        let asked = Cell::new(0);
        let comes_up = || {
            asked.set(asked.get() + 1);
            true
        };
        assert_eq!(wait_for_app(&Outcome::Unchanged, &comes_up), Ok(()));
        assert_eq!(asked.get(), 1);

        for outcome in [
            Outcome::Unchanged,
            Outcome::Updated {
                image: "triage-app:2".into(),
            },
            Outcome::BuildFailed {
                reason: "tests failed".into(),
            },
            Outcome::RolledBack {
                failed_image: "triage-app:2".into(),
            },
        ] {
            assert_eq!(wait_for_app(&outcome, &|| true), Ok(()));
            let error = wait_for_app(&outcome, &|| false).unwrap_err();
            assert!(error.contains("does not answer"), "{error}");
        }

        // Nothing to wait for: there is no app.
        let failed = Outcome::Failed {
            failed_image: "triage-app:1".into(),
        };
        let error = wait_for_app(&failed, &|| panic!("not asked")).unwrap_err();
        assert!(error.contains("not running"), "{error}");
    }

    #[test]
    fn a_refused_request_is_not_sent_and_runs_nothing() {
        let (port, requests) = gateway();
        let directory = tempfile::tempdir().unwrap();
        let docker = FakeDocker::default();
        let frontend = Scripted::new(false);
        supervise(&docker, &mut running(port, directory.path()), &frontend).unwrap();

        // The user was shown the exact text, and warned about the deletions.
        assert_eq!(
            *frontend.asked.borrow(),
            vec![("feature".to_string(), TEXT.to_string())]
        );
        assert_eq!(
            *frontend.warned.borrow(),
            vec!["40 messages were moved to the trash in account \"work\" within 10 minutes."]
        );
        assert_eq!(
            sent(&requests, "/change-requests/cr-7/decision"),
            vec![json!({"approve": false})]
        );
        assert!(docker.calls.borrow().is_empty(), "no agent, no build");
        assert!(sent(&requests, "/coding/events").is_empty());
    }

    #[test]
    fn an_approval_that_the_gateway_did_not_record_sends_nothing_and_does_not_end_it() {
        let (port, requests) = gateway_that(false);
        let directory = tempfile::tempdir().unwrap();
        let docker = FakeDocker::default();
        let frontend = Scripted::new(true);
        supervise(&docker, &mut running(port, directory.path()), &frontend).unwrap();

        assert_eq!(frontend.asked.borrow().len(), 1);
        assert_eq!(
            sent(&requests, "/change-requests/cr-7/decision"),
            vec![json!({"approve": true})]
        );
        assert!(docker.calls.borrow().is_empty(), "no agent, no build");
        let said = frontend.said.borrow().join("\n");
        assert!(
            said.contains("Not sent: the gateway could not be told"),
            "{said}"
        );
    }

    #[test]
    fn a_text_that_the_user_changed_is_what_is_recorded_and_sent() {
        let (port, requests) = gateway();
        let directory = tempfile::tempdir().unwrap();
        let docker = FakeDocker::default();
        // The form sends its line ends as CR LF.
        let frontend = Scripted::editing(&["Please add a dark mode,\r\nfor the evening."]);
        supervise(&docker, &mut running(port, directory.path()), &frontend).unwrap();

        let changed = "Please add a dark mode,\nfor the evening.";
        assert_eq!(
            sent(&requests, "/change-requests/cr-7/decision"),
            vec![json!({"approve": true, "text": changed})]
        );
        assert_eq!(*docker.inputs.borrow(), vec![changed.to_string()]);
        assert_eq!(*frontend.problems.borrow(), vec![None]);
    }

    #[test]
    fn a_changed_text_that_breaks_the_rules_is_shown_again_with_the_reason() {
        let (port, requests) = gateway();
        let directory = tempfile::tempdir().unwrap();
        let docker = FakeDocker::default();
        let long = format!("{TEXT} {}", "And more. ".repeat(10));
        let frontend = Scripted::editing(&[&long, "Please add a dark mode, soon."]);
        supervise(&docker, &mut running(port, directory.path()), &frontend).unwrap();

        // Asked twice: the second time with what they had written, and why it was not sent.
        assert_eq!(
            *frontend.asked.borrow(),
            vec![
                ("feature".to_string(), TEXT.to_string()),
                ("feature".to_string(), long.clone())
            ]
        );
        assert_eq!(
            *frontend.problems.borrow(),
            vec![None, Some("the text is too long".to_string())]
        );
        assert_eq!(
            sent(&requests, "/change-requests/cr-7/decision"),
            vec![
                json!({"approve": true, "text": long}),
                json!({"approve": true, "text": "Please add a dark mode, soon."})
            ]
        );
        assert_eq!(
            *docker.inputs.borrow(),
            vec!["Please add a dark mode, soon.".to_string()]
        );
    }

    #[test]
    fn a_text_that_is_put_back_as_it_was_counts_as_unchanged() {
        let (port, requests) = gateway();
        let directory = tempfile::tempdir().unwrap();
        let docker = FakeDocker::default();
        let frontend = Scripted::editing(&[TEXT]);
        supervise(&docker, &mut running(port, directory.path()), &frontend).unwrap();
        assert_eq!(
            sent(&requests, "/change-requests/cr-7/decision"),
            vec![json!({"approve": true})]
        );
        assert_eq!(*docker.inputs.borrow(), vec![TEXT.to_string()]);
    }

    #[test]
    fn an_approved_request_goes_to_the_agent_word_for_word() {
        let (port, requests) = gateway();
        let directory = tempfile::tempdir().unwrap();
        let docker = FakeDocker::default();
        let frontend = Scripted::new(true);
        supervise(&docker, &mut running(port, directory.path()), &frontend).unwrap();

        assert_eq!(
            sent(&requests, "/change-requests/cr-7/decision"),
            vec![json!({"approve": true})]
        );
        assert_eq!(*docker.inputs.borrow(), vec![TEXT.to_string()]);
        let calls = docker.calls.borrow();
        assert!(calls[0].contains("claude --print"), "{calls:?}");
        assert!(
            calls[1].contains("rev-parse"),
            "then the app is brought up to date"
        );
        // What the agent said reaches the app's interface, and so does the outcome.
        let events = sent(&requests, "/coding/events");
        let texts: Vec<&str> = events.iter().filter_map(|e| e["text"].as_str()).collect();
        assert_eq!(
            texts,
            vec!["Done.", "Added a dark mode.", "The app is up to date."]
        );
        assert!(events.iter().all(|event| event["request_id"] == "cr-7"));
        assert!(
            frontend
                .said
                .borrow()
                .iter()
                .any(|line| line.contains("Done."))
        );
    }
}
