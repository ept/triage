//! The local model's server as the wrapper starts it, tried with stand-ins for `sandbox-exec`
//! and `llama-server` (shell scripts that record how they were started), and with the real
//! program in its role of supervising the server.

use std::ffi::OsString;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixListener;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, mpsc};
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use triage_host::llm::SERVER_RECORD;
use triage_wrapper::model::{LOG, Local, Server, Start};

const PROGRAM: &str = env!("CARGO_BIN_EXE_email-triage");

/// Directories of one test: a home with a directory of models, a data directory, and a
/// directory of programs.
struct Setup {
    root: PathBuf,
}

static NEXT: AtomicU32 = AtomicU32::new(0);

impl Setup {
    fn new() -> Setup {
        let root = std::env::temp_dir().join(format!(
            "triage-model-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::SeqCst)
        ));
        std::fs::remove_dir_all(&root).ok();
        for directory in ["home/models", "data", "bin", "out"] {
            std::fs::create_dir_all(root.join(directory)).unwrap();
        }
        let root = root.canonicalize().unwrap();
        let setup = Setup { root };
        std::fs::write(setup.model("small.gguf"), b"GGUF").unwrap();
        std::fs::write(setup.model("large.gguf"), b"GGUF").unwrap();
        // The stand-in for the sandbox records its parameters and runs the command.
        setup.program(
            "sandbox-exec",
            &format!(
                "#!/bin/sh\n: > '{out}/sandbox'\n\
                 while [ \"$1\" = -D ] || [ \"$1\" = -p ]; do\n\
                 if [ \"$1\" = -D ]; then echo \"$2\" >> '{out}/sandbox'; fi\nshift 2\ndone\n\
                 exec \"$@\"\n",
                out = setup.out().display()
            ),
        );
        // The stand-in for the server records how it was started, and stays.
        setup.program(
            "llama-server",
            &format!(
                "#!/bin/sh\necho server output\n\
                 printf '%s\\n' \"$@\" > '{out}/arguments'\n\
                 printf '%s' \"$LLAMA_API_KEY\" > '{out}/key'\n\
                 echo $$ > '{out}/pid'\nexec sleep 600\n",
                out = setup.out().display()
            ),
        );
        setup
    }

    fn out(&self) -> PathBuf {
        self.root.join("out")
    }

    /// The socket that the server which was started last was told to listen on.
    fn socket(&self) -> PathBuf {
        let parameters = std::fs::read_to_string(self.out().join("sandbox")).unwrap();
        let socket = parameters
            .lines()
            .find_map(|line| line.strip_prefix("SOCKET="));
        PathBuf::from(socket.expect("the sandbox was given no socket"))
    }

    fn data(&self) -> PathBuf {
        self.root.join("data")
    }

    fn home(&self) -> PathBuf {
        self.root.join("home")
    }

    fn model(&self, name: &str) -> PathBuf {
        self.home().join("models").join(name)
    }

    fn program(&self, name: &str, text: &str) {
        let file = self.root.join("bin").join(name);
        std::fs::write(&file, text).unwrap();
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o755)).unwrap();
    }

    /// Where the programs are looked for: among the stand-ins only. (On a Mac, `/usr/bin`
    /// has a real `sandbox-exec`.)
    fn search_path(&self) -> OsString {
        OsString::from(self.root.join("bin"))
    }

    fn record(&self) -> PathBuf {
        self.data().join(SERVER_RECORD)
    }

    fn configure(&self, settings: Value) {
        let mut config = json!({"repo": "/nowhere"});
        for (name, value) in settings.as_object().unwrap() {
            config[name] = value.clone();
        }
        std::fs::write(self.data().join("host.json"), config.to_string()).unwrap();
    }

    fn config(&self) -> Value {
        serde_json::from_slice(&std::fs::read(self.data().join("host.json")).unwrap()).unwrap()
    }

    fn local(&self, ended: impl Fn() + Send + Sync + 'static) -> Local {
        Local::new(
            self.data(),
            PathBuf::from(PROGRAM),
            "sandbox-exec",
            self.search_path(),
            Some(self.home()),
            ended,
        )
    }

    /// What the stand-in for the server has recorded, once it has started (again).
    fn recorded(&self, what: &str) -> String {
        let file = self.out().join(what);
        wait_for(|| {
            file.exists()
                .then(|| std::fs::read_to_string(&file).ok())
                .flatten()
        })
        .trim_end()
        .to_string()
    }

    /// The process id of the stand-in for the server, once it has started. The record is
    /// removed, so that the next call waits for the next start.
    fn server(&self) -> u32 {
        let pid = self.recorded("pid").parse().unwrap();
        std::fs::remove_file(self.out().join("pid")).unwrap();
        pid
    }
}

impl Drop for Setup {
    fn drop(&mut self) {
        std::fs::remove_dir_all(&self.root).ok();
    }
}

fn wait_for<T>(mut what: impl FnMut() -> Option<T>) -> T {
    let patience = Instant::now();
    loop {
        if let Some(value) = what() {
            return value;
        }
        assert!(
            patience.elapsed() < Duration::from_secs(20),
            "waited in vain"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// Whether the process runs. One that has ended and that nobody has collected (which is
/// what becomes of a process whose parent was ended, where nothing adopts it) does not.
fn alive(pid: u32) -> bool {
    let output = Command::new("ps")
        .args(["-o", "stat=", "-p", &pid.to_string()])
        .output()
        .unwrap();
    let state = String::from_utf8_lossy(&output.stdout);
    !state.trim().is_empty() && !state.trim().starts_with('Z')
}

fn parent(pid: u32) -> u32 {
    let output = Command::new("ps")
        .args(["-o", "ppid=", "-p", &pid.to_string()])
        .output()
        .unwrap();
    String::from_utf8_lossy(&output.stdout)
        .trim()
        .parse()
        .unwrap()
}

fn wait_until_gone(pid: u32) {
    wait_for(|| (!alive(pid)).then_some(()));
}

/// Stands in for the gateway's control port: answers every request with `{}` and passes on
/// what it received (the request line and the body).
fn control_port() -> (u16, mpsc::Receiver<(String, Value)>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let (sender, receiver) = mpsc::channel();
    std::thread::spawn(move || {
        for connection in listener.incoming() {
            let mut reader = BufReader::new(connection.unwrap());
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
            let mut body = vec![0; length];
            reader.read_exact(&mut body).unwrap();
            reader
                .get_mut()
                .write_all(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\
                      Content-Length: 2\r\nConnection: close\r\n\r\n{}",
                )
                .unwrap();
            let body = serde_json::from_slice(&body).unwrap_or(Value::Null);
            if sender
                .send((request_line.trim_end().to_string(), body))
                .is_err()
            {
                return;
            }
        }
    });
    (port, receiver)
}

#[test]
fn the_server_runs_in_the_sandbox_and_ends_when_it_is_let_go() {
    let setup = Setup::new();
    let log = setup.data().join(LOG);
    let model = setup.model("small.gguf");
    let search_path = setup.search_path();
    let start = Start {
        supervisor: Path::new(PROGRAM),
        sandbox: "sandbox-exec",
        search_path: &search_path,
        model: &model,
        log: &log,
        record: &setup.record(),
    };
    let server = Server::start(&start, || panic!("it did not end by itself")).unwrap();
    let pid = setup.server();
    assert!(alive(pid));
    assert_eq!(server.ended(), None);

    // The sandbox was given the socket, the directory of the model, and the real program.
    let bin = setup.root.join("bin");
    let recorded = setup.recorded("sandbox");
    let socket = PathBuf::from(
        recorded
            .lines()
            .next()
            .and_then(|line| line.strip_prefix("SOCKET="))
            .expect("the socket comes first"),
    );
    assert_eq!(
        recorded,
        format!(
            "SOCKET={}\nMODEL_DIR={}\nSERVER={}",
            socket.display(),
            setup.home().join("models").display(),
            bin.join("llama-server").display()
        )
    );
    // The server is told to listen on the socket, and is given no port.
    let arguments = setup.recorded("arguments");
    let expected = format!(
        "--model\n{}\n--host\n{}\n--jinja",
        model.display(),
        socket.display()
    );
    assert!(arguments.starts_with(&expected), "{arguments}");
    assert!(!arguments.contains("--port"));
    assert!(!arguments.contains(&server.port.to_string()));
    // The socket is to be in a new directory that only the user can enter, with a real
    // path (which is what the sandbox compares with).
    assert!(socket.ends_with("llm.sock"));
    let directory = socket.parent().unwrap().to_path_buf();
    assert_eq!(directory.canonicalize().unwrap(), directory);
    assert_eq!(
        directory.metadata().unwrap().permissions().mode() & 0o777,
        0o700
    );
    assert_eq!(std::fs::read_dir(&directory).unwrap().count(), 0);

    // The port is open on the loopback interface, and what arrives there reaches the
    // socket. Before the server listens on it, a connection is closed again.
    let connect = || {
        let client = TcpStream::connect(("127.0.0.1", server.port)).unwrap();
        client
            .set_read_timeout(Some(Duration::from_secs(10)))
            .unwrap();
        client
    };
    let mut early = Vec::new();
    connect().read_to_end(&mut early).ok();
    assert!(early.is_empty());
    // The stand-in does not listen; the test does, in the server's place.
    let listener = UnixListener::bind(&socket).unwrap();
    let mut client = connect();
    client.write_all(b"GET /health HTTP/1.0\r\n\r\n").unwrap();
    let (mut connection, _) = listener.accept().unwrap();
    let mut request = [0u8; 24];
    connection.read_exact(&mut request).unwrap();
    assert_eq!(&request, b"GET /health HTTP/1.0\r\n\r\n");
    connection.write_all(b"HTTP/1.0 200 OK\r\n\r\n").unwrap();
    drop(connection);
    let mut answer = String::new();
    client.read_to_string(&mut answer).unwrap();
    assert_eq!(answer, "HTTP/1.0 200 OK\r\n\r\n");
    // Which is what the wrapper asks to learn whether the model is ready.
    let asking = std::thread::spawn({
        let port = server.port;
        move || triage_wrapper::model::health(port)
    });
    let (mut connection, _) = listener.accept().unwrap();
    connection.write_all(b"HTTP/1.1 200 OK\r\n\r\n").unwrap();
    drop(connection);
    assert_eq!(asking.join().unwrap(), triage_wrapper::model::Health::Ready);
    drop(listener);
    // A key was made up, and reached the server through its environment only.
    let key = setup.recorded("key");
    assert_eq!(key.len(), 64);
    assert!(!arguments.contains(&key));
    // What the server prints is kept, readable by the user only.
    wait_for(|| {
        std::fs::read_to_string(&log)
            .ok()
            .filter(|text| text.contains("server output"))
    });
    assert_eq!(log.metadata().unwrap().permissions().mode() & 0o777, 0o600);

    // While it runs, which process it is, is on record.
    let record = wait_for(|| std::fs::read_to_string(setup.record()).ok());
    assert!(record.starts_with(&format!("{pid}\n")), "{record}");

    // Letting go of the server (as happens to all of a program's pipes when it ends, in
    // whatever manner) ends it.
    let port = server.port;
    drop(server);
    wait_until_gone(pid);
    wait_for(|| (!setup.record().exists()).then_some(()));
    // With it go the port, the socket and its directory.
    wait_for(|| {
        TcpStream::connect(("127.0.0.1", port))
            .is_err()
            .then_some(())
    });
    wait_for(|| (!directory.exists()).then_some(()));
}

#[test]
fn a_server_whose_supervisor_was_ended_too_is_ended_before_the_next_start() {
    let setup = Setup::new();
    let log = setup.data().join(LOG);
    let model = setup.model("small.gguf");
    let search_path = setup.search_path();
    let start = Start {
        supervisor: Path::new(PROGRAM),
        sandbox: "sandbox-exec",
        search_path: &search_path,
        model: &model,
        log: &log,
        record: &setup.record(),
    };
    let (sender, ended) = mpsc::channel();
    let first = Server::start(&start, move || sender.send(()).unwrap()).unwrap();
    let left_behind = setup.server();
    wait_for(|| setup.record().exists().then_some(()));
    assert!(alive(left_behind));
    let socket_of_the_first = setup.socket();

    // What `kill -KILL` of everything called `email-triage` does to the process that is
    // there to end the server: it gets no chance to.
    let supervisor = parent(left_behind);
    assert_ne!(supervisor, std::process::id());
    Command::new("kill")
        .args(["-KILL", &supervisor.to_string()])
        .status()
        .unwrap();
    ended.recv_timeout(Duration::from_secs(20)).unwrap();
    assert!(first.ended().is_some());
    std::thread::sleep(Duration::from_millis(300));
    assert!(alive(left_behind), "nothing has ended the server");

    // The next start ends it first, and then runs a server of its own.
    let second = Server::start(&start, || panic!("it did not end by itself")).unwrap();
    assert!(!alive(left_behind));
    let pid = setup.server();
    assert_ne!(pid, left_behind);
    let record = wait_for(|| {
        std::fs::read_to_string(setup.record())
            .ok()
            .filter(|record| record.starts_with(&format!("{pid}\n")))
    });
    assert!(!record.is_empty());
    drop(second);
    wait_until_gone(pid);
    // The directory of the first server's socket is still there: the process that would
    // have removed it was ended. (The second one's is gone.) Not left behind by the test.
    let directory = socket_of_the_first.parent().unwrap();
    assert!(directory.is_dir());
    assert!(!setup.socket().parent().unwrap().exists());
    std::fs::remove_dir(directory).unwrap();
}

#[test]
fn a_server_that_ends_by_itself_is_reported() {
    let setup = Setup::new();
    setup.program(
        "llama-server",
        "#!/bin/sh\necho cannot load the model\nexit 3\n",
    );
    let log = setup.data().join(LOG);
    let model = setup.model("small.gguf");
    let search_path = setup.search_path();
    let start = Start {
        supervisor: Path::new(PROGRAM),
        sandbox: "sandbox-exec",
        search_path: &search_path,
        model: &model,
        log: &log,
        record: &setup.record(),
    };
    let (sender, ended) = mpsc::channel();
    let server = Server::start(&start, move || sender.send(()).unwrap()).unwrap();
    ended.recv_timeout(Duration::from_secs(20)).unwrap();
    assert_eq!(server.ended().as_deref(), Some("with status 3"));

    // A server that the system ends (as it does when memory runs out) is reported as such.
    let setup = Setup::new();
    let log = setup.data().join(LOG);
    let model = setup.model("small.gguf");
    let search_path = setup.search_path();
    let start = Start {
        supervisor: Path::new(PROGRAM),
        sandbox: "sandbox-exec",
        search_path: &search_path,
        model: &model,
        log: &log,
        record: &setup.record(),
    };
    let (sender, ended) = mpsc::channel();
    let server = Server::start(&start, move || sender.send(()).unwrap()).unwrap();
    let pid = setup.server();
    Command::new("kill")
        .args(["-9", &pid.to_string()])
        .status()
        .unwrap();
    ended.recv_timeout(Duration::from_secs(20)).unwrap();
    assert!(server.ended().unwrap().contains("signal 9"));
}

#[test]
fn without_a_sandbox_the_server_is_not_started() {
    let setup = Setup::new();
    std::fs::remove_file(setup.root.join("bin/sandbox-exec")).unwrap();
    setup.configure(json!({"llm_model": setup.model("small.gguf")}));
    let local = setup.local(|| {});
    let line = local.start().unwrap();
    assert!(line.contains("was not started"), "{line}");
    assert!(line.contains("only ever run inside a sandbox"), "{line}");
    std::thread::sleep(Duration::from_millis(300));
    assert!(!setup.out().join("pid").exists());
    let page = local.respond("model:show").unwrap();
    assert!(page.contains("could not be started"), "{page}");

    // Likewise without the server's program.
    let setup = Setup::new();
    std::fs::remove_file(setup.root.join("bin/llama-server")).unwrap();
    setup.configure(json!({"llm_model": setup.model("small.gguf")}));
    let line = setup.local(|| {}).start().unwrap();
    assert!(line.contains("brew install llama.cpp"), "{line}");
}

#[test]
fn the_gateway_is_told_the_port_and_the_key_of_this_start() {
    let setup = Setup::new();
    let (control, received) = control_port();
    setup.configure(json!({
        "llm_model": setup.model("small.gguf"), "control_port": control, "ui_port": 1,
    }));
    let local = setup.local(|| {});
    // Without a model file, nothing is started.
    let nothing = Setup::new();
    nothing.configure(json!({}));
    assert_eq!(nothing.local(|| {}).start(), None);

    let line = local.start().unwrap();
    assert!(
        line.contains("Started the local model (small.gguf)"),
        "{line}"
    );
    let pid = setup.server();
    // Nothing is running yet that could be told.
    assert_eq!(
        local.tell_gateway(),
        Ok(triage_host::control::Applied::AtNextStart)
    );
    std::fs::write(
        setup.data().join("session.json"),
        json!({"control_token": "control-token", "ui_token": "ui-token"}).to_string(),
    )
    .unwrap();
    assert_eq!(local.tell_gateway(), Ok(triage_host::control::Applied::Now));
    let (request, body) = received.recv().unwrap();
    assert_eq!(request, "PUT /control/v1/llm HTTP/1.1");
    // The gateway is told a port of this machine, as before: the one on which connections
    // are taken and passed on to the server's socket.
    let port: u16 = body["base_url"]
        .as_str()
        .and_then(|url| url.strip_prefix("http://host.docker.internal:"))
        .and_then(|port| port.parse().ok())
        .expect("a port of this machine");
    assert!(TcpStream::connect(("127.0.0.1", port)).is_ok());
    assert_eq!(
        body,
        json!({"base_url": format!("http://host.docker.internal:{port}"),
               "api_key": setup.recorded("key")})
    );
    // No page shows the key.
    let page = local.respond("model:show").unwrap();
    assert!(!page.contains(&setup.recorded("key")));
    assert!(page.contains("does not answer yet"), "{page}");

    local.stop();
    wait_until_gone(pid);
}

#[test]
fn the_window_stops_starts_and_changes_the_model() {
    let setup = Setup::new();
    let (control, received) = control_port();
    setup.configure(json!({
        "llm_model": setup.model("small.gguf"), "control_port": control, "ui_port": 1,
    }));
    std::fs::write(
        setup.data().join("session.json"),
        json!({"control_token": "control-token", "ui_token": "ui-token"}).to_string(),
    )
    .unwrap();
    let local = setup.local(|| panic!("the server did not end by itself"));
    local.start().unwrap();
    let first = setup.server();
    let first_key = setup.recorded("key");

    // Stopping waits until the server has gone.
    let page = local.respond("model:stop").unwrap();
    assert!(page.contains("has been stopped"), "{page}");
    assert!(!alive(first));
    assert!(page.contains("href=\"model:start\""));

    // Starting again: another process, another key, and the gateway is told.
    let page = local.respond("model:start").unwrap();
    assert!(page.contains("has been started"), "{page}");
    let second = setup.server();
    assert_ne!(second, first);
    let (_, body) = received.recv().unwrap();
    assert_ne!(body["api_key"], first_key);
    assert_eq!(body["api_key"], setup.recorded("key"));

    // A file that will not do changes nothing: the server keeps running.
    for (file, reason) in [
        ("~/models/missing.gguf", "missing.gguf"),
        ("models/small.gguf", "whole path"),
        ("/etc/hosts", "GGUF format"),
    ] {
        let page = local
            .respond(&format!("model:save?file={}", file.replace('/', "%2F")))
            .unwrap();
        assert!(page.contains("class=\"error\""), "{file}: {page}");
        assert!(page.contains(reason), "{file}: {page}");
    }
    assert!(alive(second));
    assert_eq!(
        setup.config()["llm_model"],
        json!(setup.model("small.gguf"))
    );

    // Another model: the first server ends before the second one starts.
    let page = local
        .respond("model:save?file=%7E%2Fmodels%2Flarge.gguf")
        .unwrap();
    assert!(page.contains("has been started"), "{page}");
    assert!(!alive(second));
    let third = setup.server();
    assert_eq!(
        setup.config()["llm_model"],
        json!(setup.model("large.gguf"))
    );
    assert!(setup.recorded("arguments").contains("large.gguf"));
    let (_, body) = received.recv().unwrap();
    assert_eq!(body["api_key"], setup.recorded("key"));
    // The page offers the other file, and has the chosen one in its field.
    assert!(page.contains("small.gguf</a>"), "{page}");
    assert!(page.contains(&format!(
        "value=\"{}\"",
        setup.model("large.gguf").display()
    )));

    // No model at all.
    let page = local.respond("model:save?file=").unwrap();
    assert!(page.contains("No model file is chosen"), "{page}");
    assert!(!alive(third));
    assert_eq!(setup.config()["llm_model"], Value::Null);

    // Not requests of these pages.
    for other in [
        "model:save",
        "model:save?other=x",
        "model:save?file=a&file=b",
        "model:delete",
        "accounts:list",
        "model:save?file=%zz",
    ] {
        assert_eq!(local.respond(other), None, "{other}");
    }
}

#[test]
fn a_server_started_by_hand_is_left_alone() {
    let setup = Setup::new();
    let by_hand = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = by_hand.local_addr().unwrap().port();
    setup.configure(json!({"llm_model": setup.model("small.gguf"), "llm_port": port}));
    let local = setup.local(|| {});
    let line = local.start().unwrap();
    assert!(
        line.contains(&format!("started by hand answers on port {port}")),
        "{line}"
    );
    std::thread::sleep(Duration::from_millis(300));
    assert!(!setup.out().join("pid").exists());
    // The gateway keeps the address and key that it was started with.
    assert_eq!(
        local.tell_gateway(),
        Ok(triage_host::control::Applied::AtNextStart)
    );

    // Once that server has gone, the wrapper's own can be started from the window.
    drop(by_hand);
    let page = local.respond("model:start").unwrap();
    assert!(page.contains("has been started"), "{page}");
    let pid = setup.server();
    drop(local);
    wait_until_gone(pid);
}

#[test]
fn a_server_that_has_ended_shows_what_it_printed() {
    let setup = Setup::new();
    setup.program(
        "llama-server",
        "#!/bin/sh\necho 'error: the model could not be <loaded>'\nexit 1\n",
    );
    setup.configure(json!({"llm_model": setup.model("small.gguf")}));
    let (sender, ended) = mpsc::channel();
    let sender = Arc::new(std::sync::Mutex::new(sender));
    let local = setup.local(move || sender.lock().unwrap().send(()).unwrap());
    local.start().unwrap();
    ended.recv_timeout(Duration::from_secs(20)).unwrap();
    let page = local.respond("model:show").unwrap();
    assert!(
        page.contains("has stopped by itself (with status 1)"),
        "{page}"
    );
    assert!(
        page.contains("error: the model could not be &lt;loaded&gt;"),
        "{page}"
    );
    assert!(page.contains("href=\"model:start\""));
}
