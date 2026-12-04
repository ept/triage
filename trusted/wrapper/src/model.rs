//! The local model's server (llama.cpp's `llama-server`), started and stopped by the wrapper.
//!
//! The model sees the content of emails. Its server therefore only ever runs inside the macOS
//! sandbox described by `../../llm/llama-server.sb`, which is built into this program: no
//! network, nothing written, and nothing of the user's read except the directory that the
//! model file is in. Where there is no `sandbox-exec`, the server is not started.
//! The command is the one that `llm/run-llm.sh` runs by hand; keep the two alike.
//!
//! Without a network, the server listens on a Unix socket: a file in a directory that is
//! made for each start. The gateway finds the model at a port of this machine as before;
//! the connections that arrive there are passed on to the socket (`triage_host::relay`).
//!
//! What is different from running it by hand:
//!
//! * The key that the server expects is made up afresh at every start, and given to the
//!   server (through its environment) and to the gateway. It is not stored anywhere.
//! * The port is whatever is free. The gateway is told (see `triage_host::llm`).
//! * The server must not outlive the wrapper, however the wrapper ends: it takes many
//!   gigabytes of memory. So it is not this process's child, but the child of a small
//!   process ([`supervise`], which is this program started with [`SUPERVISE`]) that holds
//!   one end of a pipe to the wrapper. When the pipe closes (the wrapper has stopped the
//!   server, or has gone away in any manner) that process ends the server and itself.
//!   The same process listens on the port and passes the connections on, so that the port
//!   is open for exactly as long as somebody watches over the server.
//!   Should that process be ended without warning as well, the server stays behind; it is
//!   ended before the next one is started (see `triage_host::llm`, which keeps the record of
//!   which process the server is).
//!
//! The window that shows the state of all this and takes the model file is at the end of
//! this file. Its pages work like those for the accounts (see `accounts.rs`): their links and
//! forms lead to addresses of the form `model:<what>`, which are never loaded.

use std::ffi::{OsStr, OsString};
use std::io::{Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use triage_host::control::{self, Applied};
use triage_host::llm;
use triage_host::relay;
use triage_host::settings::{self, HostConfig, Session};

use crate::accounts::{STYLE, decode, encode};
use crate::pages::{escape, page};

/// The program that runs another one inside a sandbox. Outside macOS there is none; the name
/// is looked for on the search path there, so that the rest can be tried with a stand-in.
#[cfg(target_os = "macos")]
pub const SANDBOX: &str = "/usr/bin/sandbox-exec";
#[cfg(not(target_os = "macos"))]
pub const SANDBOX: &str = "sandbox-exec";

/// The sandbox profile, as reviewed together with this program.
const PROFILE: &str = include_str!("../../llm/llama-server.sb");

/// The model server's program, looked for on the search path.
pub const PROGRAM: &str = "llama-server";

/// The argument with which this program runs [`supervise`]: after it come the file for the
/// record of the server's process, the port to listen on, the socket that the server listens
/// on, and then the command.
pub const SUPERVISE: &str = "--model-server";

/// How long a server is given to end when it is asked to.
const PATIENCE: Duration = Duration::from_secs(5);

/// The variable in which `llama-server` takes the key that requests must carry. (Not an
/// argument, so that the key does not show up in the list of processes.)
const KEY_VARIABLE: &str = "LLAMA_API_KEY";

/// The file in the data directory that receives what the server prints, from its last start.
pub const LOG: &str = "llm.log";

/// The address that shows the state of the model; where the window starts.
pub const SHOW: &str = "model:show";

// ---------------------------------------------------------------------------------------------
// The command

/// The first file called `program` in the directories of `path` that can be executed.
pub fn find_in_path(program: &str, path: &OsStr) -> Option<PathBuf> {
    use std::os::unix::fs::PermissionsExt;
    std::env::split_paths(path)
        .filter(|directory| directory.is_absolute())
        .map(|directory| directory.join(program))
        .find(|file| {
            file.metadata()
                .is_ok_and(|data| data.is_file() && data.permissions().mode() & 0o111 != 0)
        })
}

/// The options that the server is started with.
///
/// * `--host <socket>`: listen on this Unix socket (the server takes a path that ends in
///   `.sock` for one), and on no port. The sandbox allows nothing else.
/// * `--jinja`: use the model's chat template, which is what makes tool calls work.
/// * `--offline`: never download anything.
/// * `--no-webui`: only the API is needed.
/// * `--cache-ram`: the server keeps the state of earlier prompts in memory to answer
///   faster, by default up to 8 GB on top of the model itself. That is limited to 2 GB.
pub fn server_options(model: &Path, socket: &Path) -> Vec<OsString> {
    let mut options: Vec<OsString> = vec![
        "--model".into(),
        model.into(),
        "--host".into(),
        socket.into(),
    ];
    let rest = [
        "--jinja",
        "--offline",
        "--no-webui",
        "--ctx-size",
        "16384",
        "--cache-ram",
        "2048",
    ];
    options.extend(rest.iter().map(OsString::from));
    options
}

/// The whole command that runs `server` with `model` inside the sandbox, listening on
/// `socket`. All three must be real paths (without symbolic links), which is what the
/// sandbox profile compares with.
pub fn sandboxed(
    sandbox: &Path,
    server: &Path,
    model: &Path,
    socket: &Path,
) -> Result<Vec<OsString>, String> {
    let directory = model
        .parent()
        .ok_or_else(|| format!("{} is in no directory", model.display()))?;
    let parameter = |name: &str, value: &OsStr| {
        let mut parameter = OsString::from(format!("{name}="));
        parameter.push(value);
        parameter
    };
    let mut command: Vec<OsString> = vec![
        sandbox.into(),
        "-D".into(),
        parameter("SOCKET", socket.as_os_str()),
        "-D".into(),
        parameter("MODEL_DIR", directory.as_os_str()),
        "-D".into(),
        parameter("SERVER", server.as_os_str()),
        "-p".into(),
        PROFILE.into(),
        server.into(),
    ];
    command.extend(server_options(model, socket));
    Ok(command)
}

/// The name of the socket's file in its directory. The server takes a path for a socket by
/// this ending.
const SOCKET: &str = "llm.sock";

/// Makes a new directory that only the user can enter, for the socket that a server listens
/// on, and returns the socket's path in it (real, without symbolic links). It is made in a
/// temporary directory, because those are the only places where the sandbox lets the server
/// make a file: the user's own one, or failing that the system's.
pub fn socket_path() -> Result<PathBuf, String> {
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::fs::DirBuilderExt;

    let name = format!("triage-llm-{}", &settings::random_token()?[..12]);
    let mut reasons = Vec::new();
    for base in [std::env::temp_dir(), PathBuf::from("/tmp")] {
        let Ok(base) = base.canonicalize() else {
            continue;
        };
        if !writable_in_the_sandbox(&base) {
            reasons.push(format!("{} is not a temporary directory", base.display()));
            continue;
        }
        let directory = base.join(&name);
        let socket = directory.join(SOCKET);
        if socket.as_os_str().as_bytes().len() > relay::MAX_SOCKET_PATH {
            reasons.push(format!("{} is too long a path", socket.display()));
            continue;
        }
        // Not `create_all`: a directory that is there already is somebody else's.
        match std::fs::DirBuilder::new().mode(0o700).create(&directory) {
            Ok(()) => return Ok(socket),
            Err(error) => reasons.push(format!("{}: {error}", directory.display())),
        }
    }
    Err(format!(
        "no place for the model server's socket ({})",
        reasons.join("; ")
    ))
}

/// Whether the sandbox profile lets the server make a file under `directory` (see its rules
/// for writing). Elsewhere than on macOS there is no such sandbox, and no such limit.
fn writable_in_the_sandbox(directory: &Path) -> bool {
    !cfg!(target_os = "macos")
        || directory.starts_with("/private/tmp")
        || directory.starts_with("/private/var/folders")
}

/// Removes the socket and the directory that was made for it.
fn remove_socket(socket: &Path) {
    std::fs::remove_file(socket).ok();
    if let Some(directory) = socket.parent() {
        std::fs::remove_dir(directory).ok();
    }
}

// ---------------------------------------------------------------------------------------------
// The process that keeps the server from outliving the wrapper

/// Runs `command`, and ends it as soon as this process's standard input is closed. Which
/// process it is, is noted in the file `record` for as long as it runs. Meanwhile the
/// connections that arrive at `port` of this machine are passed on to `socket`, which is
/// where the command listens. Returns the status to exit with. This is all that the program
/// does when it is started with [`SUPERVISE`]; it never opens a window or reads a secret
/// then.
pub fn supervise(record: &Path, port: u16, socket: &Path, command: &[OsString]) -> i32 {
    let Some((program, arguments)) = command.split_first() else {
        return 2;
    };
    // First the port: if it cannot be had, no model is read into memory for nothing.
    let listener = match relay::listen(port) {
        Ok(listener) => listener,
        Err(error) => {
            eprintln!("{error}");
            remove_socket(socket);
            return 125;
        }
    };
    let mut child = match Command::new(program)
        .args(arguments)
        .stdin(Stdio::null())
        .spawn()
    {
        Ok(child) => child,
        Err(error) => {
            eprintln!("{}: {error}", Path::new(program).display());
            remove_socket(socket);
            return 127;
        }
    };
    relay::serve(listener, socket.to_path_buf());
    // The sandbox does not start the server as a process of its own but becomes it, so
    // this is the server. Without the record, the server is run all the same.
    let server = child.id();
    if let Err(error) = llm::record_server(record, server) {
        eprintln!("the server's process could not be noted: {error}");
    }
    let closed = Arc::new(AtomicBool::new(false));
    {
        let closed = closed.clone();
        std::thread::spawn(move || {
            let mut input = std::io::stdin().lock();
            let mut ignored = [0u8; 256];
            loop {
                match input.read(&mut ignored) {
                    Ok(0) => break,
                    Ok(_) => {}
                    Err(error) if error.kind() == std::io::ErrorKind::Interrupted => {}
                    Err(_) => break,
                }
            }
            closed.store(true, Ordering::SeqCst);
        });
    }
    loop {
        match child.try_wait() {
            // Ended by a signal: reported the way a shell does.
            Ok(Some(status)) => {
                use std::os::unix::process::ExitStatusExt;
                llm::forget_server(record, server);
                remove_socket(socket);
                return status
                    .code()
                    .or(status.signal().map(|signal| 128 + signal))
                    .unwrap_or(1);
            }
            Ok(None) => {}
            Err(_) => return 1,
        }
        if closed.load(Ordering::SeqCst) {
            child.kill().ok();
            child.wait().ok();
            llm::forget_server(record, server);
            remove_socket(socket);
            return 0;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}

// ---------------------------------------------------------------------------------------------
// A running server

/// A port on which nothing listens at the moment.
fn free_port() -> Result<u16, String> {
    TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
        .and_then(|listener| listener.local_addr())
        .map(|address| address.port())
        .map_err(|error| format!("no free port: {error}"))
}

/// Whether something accepts connections on this port of this machine.
fn listening(port: u16) -> bool {
    let address = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    TcpStream::connect_timeout(&address, Duration::from_secs(1)).is_ok()
}

/// What a server says about itself when asked.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Health {
    Ready,
    /// It answers, but is still reading the model into memory.
    Loading,
    NotAnswering,
}

/// Asks the server on `port` how it is (`GET /health`, which needs no key).
pub fn health(port: u16) -> Health {
    let ask = || -> std::io::Result<String> {
        let address = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
        let mut connection = TcpStream::connect_timeout(&address, Duration::from_secs(1))?;
        connection.set_read_timeout(Some(Duration::from_secs(2)))?;
        connection.set_write_timeout(Some(Duration::from_secs(2)))?;
        connection.write_all(b"GET /health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")?;
        let mut answer = [0u8; 64];
        let mut length = 0;
        while length < 12 {
            match connection.read(&mut answer[length..])? {
                0 => break,
                n => length += n,
            }
        }
        Ok(String::from_utf8_lossy(&answer[..length]).into_owned())
    };
    match ask() {
        Ok(answer) if answer.starts_with("HTTP/1.") => match answer.get(9..12) {
            Some("200") => Health::Ready,
            _ => Health::Loading,
        },
        _ => Health::NotAnswering,
    }
}

/// How the server ended, once it has.
#[derive(Default)]
struct End {
    /// Set before the wrapper ends the server itself.
    expected: AtomicBool,
    status: Mutex<Option<String>>,
}

/// A model server that this program has started.
pub struct Server {
    pub port: u16,
    key: String,
    pub model: PathBuf,
    /// The wrapper's end of the pipe; closing it ends the server.
    hold: Option<ChildStdin>,
    end: Arc<End>,
}

/// What is needed to start a server.
pub struct Start<'a> {
    /// This program's own file, which is started again to supervise the server.
    pub supervisor: &'a Path,
    pub sandbox: &'a str,
    /// The directories in which the model server's program is looked for.
    pub search_path: &'a OsStr,
    /// The model file, as checked by `triage_host::llm::check_model`.
    pub model: &'a Path,
    /// The file that receives what the server prints.
    pub log: &'a Path,
    /// The file in which the server's process is noted (`triage_host::llm::SERVER_RECORD`
    /// in the data directory).
    pub record: &'a Path,
}

impl Server {
    /// Starts the server. `ended` is called if it ends without having been stopped.
    pub fn start(start: &Start, ended: impl FnOnce() + Send + 'static) -> Result<Server, String> {
        use std::os::unix::fs::OpenOptionsExt;

        let sandbox = if Path::new(start.sandbox).is_absolute() {
            Some(PathBuf::from(start.sandbox)).filter(|sandbox| sandbox.is_file())
        } else {
            find_in_path(start.sandbox, start.search_path)
        }
        .ok_or(
            "the model's server is only ever run inside a sandbox, and this system has no \
             `sandbox-exec` to make one (that needs macOS)",
        )?;
        let server = find_in_path(PROGRAM, start.search_path)
            .ok_or("`llama-server` was not found. Install it with: brew install llama.cpp")?;
        let real = |file: &Path| {
            file.canonicalize()
                .map_err(|error| format!("{}: {error}", file.display()))
        };
        let (server, model) = (real(&server)?, real(start.model)?);
        // A server that an earlier run left behind would keep its memory next to this one.
        llm::end_recorded_server(start.record, PATIENCE);
        let port = free_port()?;
        let key = settings::random_token()?;
        let socket = socket_path()?;
        let command = sandboxed(&sandbox, &server, &model, &socket)?;

        let log = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(start.log)
            .map_err(|error| format!("{}: {error}", start.log.display()))?;
        let also_log = log
            .try_clone()
            .map_err(|error| format!("{}: {error}", start.log.display()))?;
        let mut child = Command::new(start.supervisor)
            .arg(SUPERVISE)
            .arg(start.record)
            .arg(port.to_string())
            .arg(&socket)
            .args(&command)
            .env(KEY_VARIABLE, &key)
            .stdin(Stdio::piped())
            .stdout(log)
            .stderr(also_log)
            .spawn()
            .map_err(|error| {
                remove_socket(&socket);
                format!("{}: {error}", start.supervisor.display())
            })?;
        let hold = child.stdin.take();
        let end = Arc::new(End::default());
        {
            let end = end.clone();
            std::thread::spawn(move || {
                let status = match child.wait() {
                    Ok(status) => match status.code() {
                        // What the supervising process reports for a signal.
                        Some(137) => "ended by the system (signal 9), which is what happens \
                                      when memory runs out"
                            .to_string(),
                        Some(code) if code > 128 => format!("ended by signal {}", code - 128),
                        Some(code) => format!("with status {code}"),
                        None => "after a signal".to_string(),
                    },
                    Err(error) => format!("in an unknown way ({error})"),
                };
                *end.status.lock().expect("status lock") = Some(status);
                if !end.expected.load(Ordering::SeqCst) {
                    ended();
                }
            });
        }
        Ok(Server {
            port,
            key,
            model,
            hold,
            end,
        })
    }

    /// How the server ended, if it has.
    pub fn ended(&self) -> Option<String> {
        self.end.status.lock().expect("status lock").clone()
    }

    /// Ends the server. Does not wait for it.
    pub fn stop(&mut self) {
        self.end.expected.store(true, Ordering::SeqCst);
        self.hold = None;
    }

    /// Ends the server and waits (for a limited time) until it has gone, so that a second
    /// one is not started while the first still holds its memory.
    fn stop_and_wait(mut self) {
        self.stop();
        let patience = Instant::now();
        while self.ended().is_none() && patience.elapsed() < Duration::from_secs(10) {
            std::thread::sleep(Duration::from_millis(50));
        }
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        self.stop();
    }
}

// ---------------------------------------------------------------------------------------------
// The model as the wrapper runs it

/// Where things stand.
enum State {
    /// No model file has been chosen. The app uses a server that the user starts by hand, if
    /// the port of one is configured.
    NotSetUp,
    /// A server that the user started by hand answers on the configured port. It is left
    /// alone and used, with the key from the secret store, as without this module.
    ByHand(u16),
    /// The wrapper's own server (which may have ended by itself in the meantime).
    Own(Server),
    /// The server could not be started, for this reason.
    Failed(String),
    /// The user has stopped the server in the window.
    Stopped,
}

/// The local model, started and stopped by the wrapper. All of its functions can take a
/// moment, and are meant to be called away from the window thread.
pub struct Local {
    data: PathBuf,
    supervisor: PathBuf,
    sandbox: String,
    search_path: OsString,
    home: Option<PathBuf>,
    /// Called when the server has ended by itself.
    ended: Arc<dyn Fn() + Send + Sync>,
    state: Mutex<State>,
}

impl Local {
    /// `data` is the data directory, `supervisor` this program's own file, and `search_path`
    /// the directories in which programs are looked for.
    pub fn new(
        data: PathBuf,
        supervisor: PathBuf,
        sandbox: &str,
        search_path: OsString,
        home: Option<PathBuf>,
        ended: impl Fn() + Send + Sync + 'static,
    ) -> Local {
        Local {
            data,
            supervisor,
            sandbox: sandbox.to_string(),
            search_path,
            home,
            ended: Arc::new(ended),
            state: Mutex::new(State::NotSetUp),
        }
    }

    fn config(&self) -> Result<HostConfig, String> {
        settings::read(&self.data.join("host.json"))?.ok_or_else(|| {
            "Email Triage has not been set up yet (`triage init`, see README.md).".to_string()
        })
    }

    /// Brings the state in line with the configuration: starts the server if a model file
    /// is chosen and no server runs yet.
    fn begin(&self, state: &mut State) {
        if let State::Own(server) = &*state
            && server.ended().is_none()
        {
            return;
        }
        let config = match self.config() {
            Ok(config) => config,
            Err(error) => {
                *state = State::Failed(error);
                return;
            }
        };
        let Some(model) = &config.llm_model else {
            *state = State::NotSetUp;
            return;
        };
        if let Some(port) = config.llm_port
            && listening(port)
        {
            *state = State::ByHand(port);
            return;
        }
        let ended = self.ended.clone();
        let start = Start {
            supervisor: &self.supervisor,
            sandbox: &self.sandbox,
            search_path: &self.search_path,
            model,
            log: &self.data.join(LOG),
            record: &self.data.join(llm::SERVER_RECORD),
        };
        *state = match llm::check_model(model, self.home.as_deref())
            .and_then(|_| Server::start(&start, move || ended()))
        {
            Ok(server) => State::Own(server),
            Err(error) => State::Failed(error),
        };
    }

    /// Starts the server if a model file has been chosen. Returns a line that says what was
    /// done, for the progress shown while everything starts (nothing if no file is chosen).
    pub fn start(&self) -> Option<String> {
        let mut state = self.state.lock().expect("model lock");
        self.begin(&mut state);
        match &*state {
            State::NotSetUp | State::Stopped => None,
            State::ByHand(port) => Some(format!(
                "A model server that was started by hand answers on port {port}; it is used \
                 as it is."
            )),
            State::Own(server) => Some(format!(
                "Started the local model ({}); it needs a moment to load.",
                name(&server.model)
            )),
            State::Failed(error) => Some(format!("The local model was not started: {error}")),
        }
    }

    /// Tells the running gateway where the wrapper's own server is. Without such a server,
    /// the gateway keeps what it was started with.
    pub fn tell_gateway(&self) -> Result<Applied, String> {
        let state = self.state.lock().expect("model lock");
        self.tell(&state)
    }

    fn tell(&self, state: &State) -> Result<Applied, String> {
        let State::Own(server) = state else {
            return Ok(Applied::AtNextStart);
        };
        let config = self.config()?;
        let session: Option<Session> = settings::read(&self.data.join("session.json"))?;
        let address = llm::gateway_config(server.port, &server.key);
        control::apply_llm(&config, session.as_ref(), &address)
    }

    /// Ends the wrapper's own server, if there is one. Waits for nothing, so that it can be
    /// called from the window thread: if something else is being done with the server at
    /// this moment, it is left to end when this program does (see the top of this file).
    pub fn stop(&self) {
        if let Ok(mut state) = self.state.try_lock()
            && let State::Own(server) = &mut *state
        {
            server.stop();
        }
    }

    // ----- the window

    /// The page that answers the request in `url`, or `None` if it is not an address of the
    /// model's pages.
    pub fn respond(&self, url: &str) -> Option<String> {
        if url.len() > 8192 {
            return None;
        }
        let rest = url.strip_prefix("model:")?;
        let (what, query) = rest.split_once('?').unwrap_or((rest, ""));
        let fields = decode(query)?;
        let mut state = self.state.lock().expect("model lock");
        let notice = match what {
            "show" => None,
            "start" => {
                self.begin(&mut state);
                Some(self.told(&state))
            }
            "stop" => {
                if let State::Own(server) = std::mem::replace(&mut *state, State::Stopped) {
                    server.stop_and_wait();
                }
                Some(Ok(
                    "Until the model is started again, the app cannot answer questions."
                        .to_string(),
                ))
            }
            "save" => {
                let [(name, file)] = &fields[..] else {
                    return None;
                };
                if name != "file" {
                    return None;
                }
                Some(self.save(&mut state, file.trim()))
            }
            _ => return None,
        };
        Some(self.show(&state, notice))
    }

    /// What telling the gateway came to, in words for the user.
    fn told(&self, state: &State) -> Result<String, String> {
        match (state, self.tell(state)) {
            (State::Own(_), Ok(Applied::Now)) => Ok(
                "The model's server has been started. It needs a moment to load the model."
                    .to_string(),
            ),
            (State::Own(_), Ok(Applied::AtNextStart)) => Ok(
                "The model's server has been started. The app is not running at the moment."
                    .to_string(),
            ),
            (State::Own(_), Ok(Applied::NotNow(reason))) | (State::Own(_), Err(reason)) => {
                Err(format!(
                    "The model's server has been started, but the gateway could not be told \
                     where it is ({reason}). Quit Email Triage and start it again."
                ))
            }
            // What the state is, the page says anyway.
            _ => Ok(String::new()),
        }
    }

    /// Takes a new model file (or none, for an empty field) and starts the server with it.
    fn save(&self, state: &mut State, file: &str) -> Result<String, String> {
        let mut config = self.config()?;
        let chosen = if file.is_empty() {
            None
        } else {
            let file = match (file.strip_prefix("~/"), &self.home) {
                (Some(rest), Some(home)) => home.join(rest),
                _ => PathBuf::from(file),
            };
            Some(llm::check_model(&file, self.home.as_deref())?)
        };
        config.llm_model = chosen;
        settings::write(&self.data.join("host.json"), &config)?;
        if let State::Own(server) = std::mem::replace(state, State::NotSetUp) {
            server.stop_and_wait();
        }
        self.begin(state);
        if config.llm_model.is_none() {
            return Ok(
                "No model file is chosen any more, and Email Triage does not start a model."
                    .to_string(),
            );
        }
        self.told(state)
    }

    /// The model files in the usual place and next to the chosen one, as a suggestion.
    fn found(&self, chosen: Option<&Path>) -> Vec<PathBuf> {
        let mut directories: Vec<PathBuf> = Vec::new();
        directories.extend(self.home.as_ref().map(|home| home.join("models")));
        directories.extend(chosen.and_then(Path::parent).map(Path::to_path_buf));
        let mut found: Vec<PathBuf> = directories
            .iter()
            .filter_map(|directory| std::fs::read_dir(directory).ok())
            .flat_map(|entries| entries.flatten().map(|entry| entry.path()))
            .filter(|file| {
                file.extension()
                    .is_some_and(|extension| extension.eq_ignore_ascii_case("gguf"))
                    && file.is_file()
            })
            .collect();
        found.sort();
        found.dedup();
        found.truncate(20);
        found
    }

    fn show(&self, state: &State, notice: Option<Result<String, String>>) -> String {
        let chosen = self.config().ok().and_then(|config| config.llm_model);
        let by_hand = self.config().ok().and_then(|config| config.llm_port);
        let link = |what: &str, text: &str| {
            format!("<a class=\"button\" href=\"model:{what}\">{text}</a>")
        };
        let (description, output, actions) = match state {
            State::NotSetUp => (
                match by_hand {
                    Some(port) => format!(
                        "No model file is chosen. The app uses a model server that you start \
                         by hand, on port {port}."
                    ),
                    None => {
                        "No model file is chosen, so the app cannot answer questions.".to_string()
                    }
                },
                false,
                String::new(),
            ),
            State::ByHand(port) => (
                format!(
                    "A model server that was started by hand answers on port {port}. It is \
                     used as it is. To have Email Triage run the model, stop that server and \
                     choose \"Start the model\"."
                ),
                false,
                link("start", "Start the model"),
            ),
            State::Own(server) => match server.ended() {
                Some(how) => (
                    format!(
                        "The model's server has stopped by itself ({how}). Below is what it \
                         printed last."
                    ),
                    true,
                    link("start", "Start the model again"),
                ),
                None => (
                    match health(server.port) {
                        Health::Ready => "The model is running and ready.",
                        Health::Loading => {
                            "The model's server is running, and is still loading the model. \
                             That can take a minute."
                        }
                        Health::NotAnswering => {
                            "The model's server has been started, but does not answer yet."
                        }
                    }
                    .to_string(),
                    false,
                    link("stop", "Stop the model") + &link("show", "Check again"),
                ),
            },
            State::Failed(error) => (
                format!("The model's server could not be started: {error}"),
                false,
                link("start", "Try again"),
            ),
            State::Stopped => (
                "The model's server has been stopped.".to_string(),
                false,
                link("start", "Start the model"),
            ),
        };
        let failed = matches!(state, State::Failed(_))
            || matches!(state, State::Own(server) if server.ended().is_some());
        let class = if failed { "error" } else { "state" };
        let notice = match notice {
            Some(Ok(text)) if !text.is_empty() => {
                format!("<p class=\"notice\">{}</p>\n", escape(&text))
            }
            Some(Err(text)) => format!("<p class=\"error\">{}</p>\n", escape(&text)),
            _ => String::new(),
        };
        let output = if output {
            format!("<pre>{}</pre>\n", escape(&self.last_output()))
        } else {
            String::new()
        };
        let suggestions: String = self
            .found(chosen.as_deref())
            .iter()
            .filter(|file| Some(file.as_path()) != chosen.as_deref())
            .filter_map(|file| file.to_str())
            .map(|file| {
                format!(
                    "<li><a href=\"model:save?file={}\">{}</a></li>\n",
                    encode(file),
                    escape(file)
                )
            })
            .collect();
        let suggestions = if suggestions.is_empty() {
            String::new()
        } else {
            format!(
                "<p>Other model files on this machine (choosing one starts it):</p>\n\
                 <ul>\n{suggestions}</ul>\n"
            )
        };
        let file = chosen
            .as_deref()
            .and_then(Path::to_str)
            .map(escape)
            .unwrap_or_default();
        page(
            "Local model",
            &format!(
                "{STYLE}<h1>Local model</h1>\n{notice}<p class=\"{class}\">{}</p>\n{output}\
                 <div class=\"buttons\">{actions}</div>\n\
                 <form action=\"model:save\" method=\"get\">\n\
                 <label><span>Model file (GGUF)</span>\
                 <input type=\"text\" name=\"file\" value=\"{file}\" \
                 placeholder=\"~/models/name-of-the-model.gguf\" spellcheck=\"false\" \
                 autocapitalize=\"off\" autocorrect=\"off\"></label>\n\
                 <div class=\"buttons\"><button type=\"submit\">Save and start</button></div>\n\
                 </form>\n{suggestions}\
                 <p class=\"note\">The model runs on this machine, in a sandbox: it cannot \
                 connect to anything, write anything, or read your files, except that it can \
                 read everything in the directory of the model file. Keep nothing but models \
                 there. What its server prints is in {}.</p>",
                escape(&description),
                escape(&self.data.join(LOG).display().to_string()),
            ),
        )
    }

    /// The end of what the server has printed.
    fn last_output(&self) -> String {
        const SHOWN: usize = 3000;
        let Ok(bytes) = std::fs::read(self.data.join(LOG)) else {
            return String::new();
        };
        let text = String::from_utf8_lossy(&bytes[bytes.len().saturating_sub(SHOWN)..]);
        let lines: Vec<&str> = text.lines().collect();
        // The first line is probably cut.
        let from = if bytes.len() > SHOWN { 1 } else { 0 };
        let lines = &lines[from.min(lines.len())..];
        lines[lines.len().saturating_sub(25)..].join("\n")
    }
}

/// The name of a model file, without its directory.
fn name(model: &Path) -> String {
    model
        .file_name()
        .unwrap_or(model.as_os_str())
        .to_string_lossy()
        .into_owned()
}

/// What the window shows until the first answer is there.
pub fn waiting_page() -> String {
    page(
        "Local model",
        "<h1>Local model</h1>\n<p class=\"note\">Looking at the model ...</p>",
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_server_is_started_with_the_options_of_the_script() {
        // `llm/run-llm.sh` starts the server by hand. Whoever changes one must change both.
        let script = include_str!("../../llm/run-llm.sh");
        let options = server_options(Path::new("/models/m.gguf"), Path::new("/tmp/x/llm.sock"));
        let fixed: Vec<String> = options
            .iter()
            .map(|option| option.to_string_lossy().into_owned())
            .filter(|option| option != "/models/m.gguf" && option != "/tmp/x/llm.sock")
            .collect();
        assert_eq!(
            fixed,
            [
                "--model",
                "--host",
                "--jinja",
                "--offline",
                "--no-webui",
                "--ctx-size",
                "16384",
                "--cache-ram",
                "2048"
            ]
        );
        for line in [
            "--model \"$model\" \\",
            "--host \"$socket\" \\",
            "--jinja --offline --no-webui \\",
            "--ctx-size 16384 --cache-ram 2048",
        ] {
            assert!(script.contains(line), "the script no longer has: {line}");
        }
        assert!(script.contains("export LLAMA_API_KEY="));
        assert_eq!(KEY_VARIABLE, "LLAMA_API_KEY");
        // No port for the server, there as here: the port is the relay's.
        assert!(!script.contains("--port"));
        assert!(!options.iter().any(|option| option == "--port"));
        assert!(script.contains("model-server \"$port\" \"$socket\" -- \\"));
        assert!(script.contains("-D \"SOCKET=$socket\" \\"));
        // The socket's name is one that the server takes for a socket.
        assert!(SOCKET.ends_with(".sock"));
        assert!(script.contains("socket=\"$socket_dir/llm.sock\""));
    }

    #[test]
    fn the_server_only_ever_runs_inside_the_sandbox() {
        let command = sandboxed(
            Path::new("/usr/bin/sandbox-exec"),
            Path::new("/opt/homebrew/Cellar/llama.cpp/1/bin/llama-server"),
            Path::new("/Users/robin/models/small model.gguf"),
            Path::new("/private/tmp/triage-llm-0123456789ab/llm.sock"),
        )
        .unwrap();
        let text: Vec<String> = command
            .iter()
            .map(|part| part.to_string_lossy().into_owned())
            .collect();
        assert_eq!(text[0], "/usr/bin/sandbox-exec");
        // The parameters that the profile refers to, and the profile itself.
        assert_eq!(
            text[1..7],
            [
                "-D",
                "SOCKET=/private/tmp/triage-llm-0123456789ab/llm.sock",
                "-D",
                "MODEL_DIR=/Users/robin/models",
                "-D",
                "SERVER=/opt/homebrew/Cellar/llama.cpp/1/bin/llama-server"
            ]
        );
        assert_eq!(text[7], "-p");
        assert_eq!(text[8], PROFILE);
        for parameter in ["SOCKET", "MODEL_DIR", "SERVER"] {
            assert!(PROFILE.contains(&format!("(param \"{parameter}\")")));
        }
        // No network but the socket: the only rules about the network are these three.
        let network: Vec<&str> = PROFILE
            .lines()
            .filter(|line| line.contains("network") && !line.starts_with(";;"))
            .collect();
        assert_eq!(
            network,
            [
                "(deny network*)",
                "(allow network-bind (literal (param \"SOCKET\")))",
                "(allow network-inbound (literal (param \"SOCKET\")))"
            ]
        );
        // Nothing is opened in other programs.
        assert!(PROFILE.contains("(deny lsopen)"));
        assert!(PROFILE.contains("(deny appleevent-send)"));
        // Of the system's services, only the compiler for the GPU and the maker of the
        // user's directory for caches can be reached. A later rule wins, so the refusal has
        // to come before the exceptions.
        let lookups: Vec<&str> = PROFILE
            .lines()
            .filter(|line| line.contains("mach-lookup") && !line.starts_with(";;"))
            .collect();
        assert_eq!(
            lookups,
            [
                "(deny mach-lookup)",
                "(allow mach-lookup (xpc-service-name \"com.apple.MTLCompilerService\"))",
                "(allow mach-lookup (global-name \"com.apple.bsd.dirhelper\"))"
            ]
        );
        assert_eq!(PROFILE.matches("global-name").count(), 1);
        assert!(PROFILE.contains("(deny file-write*)"));
        assert!(PROFILE.contains("(deny file-read* (subpath \"/Users\"))"));
        // Then the server and its options; the key is not among the arguments.
        assert_eq!(text[9], "/opt/homebrew/Cellar/llama.cpp/1/bin/llama-server");
        assert_eq!(
            text[10..12],
            ["--model", "/Users/robin/models/small model.gguf"]
        );
        assert_eq!(
            text[12..14],
            ["--host", "/private/tmp/triage-llm-0123456789ab/llm.sock"]
        );
        assert!(!text.iter().any(|part| part == "--port"));
        assert!(!text.iter().any(|part| part.contains("API_KEY")));
    }

    #[test]
    fn a_program_is_found_only_where_it_can_be_executed() {
        use std::os::unix::fs::PermissionsExt;
        let directory = std::env::temp_dir().join(format!("triage-find-{}", std::process::id()));
        let (first, second) = (directory.join("first"), directory.join("second"));
        std::fs::create_dir_all(&first).unwrap();
        std::fs::create_dir_all(&second).unwrap();
        // In the first directory it is a plain file, in the second a program.
        std::fs::write(first.join("tool"), "").unwrap();
        std::fs::write(second.join("tool"), "").unwrap();
        let executable = std::fs::Permissions::from_mode(0o755);
        std::fs::set_permissions(second.join("tool"), executable).unwrap();
        let path = std::env::join_paths([Path::new("relative"), &first, &second]).unwrap();
        assert_eq!(find_in_path("tool", &path), Some(second.join("tool")));
        assert_eq!(find_in_path("other", &path), None);
        std::fs::remove_dir_all(&directory).ok();
    }

    #[test]
    fn a_server_says_whether_it_is_ready() {
        let serve = |answer: &'static str| {
            let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
            let port = listener.local_addr().unwrap().port();
            std::thread::spawn(move || {
                let (mut connection, _) = listener.accept().unwrap();
                let mut request = [0u8; 256];
                let read = connection.read(&mut request).unwrap();
                assert!(request[..read].starts_with(b"GET /health HTTP/1.0\r\n"));
                connection.write_all(answer.as_bytes()).unwrap();
            });
            port
        };
        let ready = serve("HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\n{\"status\":\"ok\"}");
        assert_eq!(health(ready), Health::Ready);
        let loading = serve("HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n");
        assert_eq!(health(loading), Health::Loading);
        let nothing = free_port().unwrap();
        assert_eq!(health(nothing), Health::NotAnswering);
        assert!(!listening(nothing));
    }
}
