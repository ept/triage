//! Passing connections on to the local model's server.
//!
//! The model's server runs in a sandbox without any network, and listens on a Unix socket,
//! which is a file. (With a port to listen on, a program in that sandbox could listen on
//! every interface of the machine, and so hand what it knows to another machine in the local
//! network: the sandbox limits the port, not the address.) The gateway reaches the model at
//! a port of this machine, so something outside the sandbox has to listen there and pass each
//! connection on to the socket. This is it.
//!
//! It listens on 127.0.0.1 and nowhere else. It does not look at what passes through: the
//! key that requests must carry is checked by the server, as it was when the server listened
//! on the port itself.

use std::ffi::OsString;
use std::io::{Read, Write};
use std::net::{Ipv4Addr, Shutdown, TcpListener, TcpStream};
use std::os::unix::net::UnixStream;
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicUsize, Ordering};
use std::time::Duration;

/// How many connections are passed on at the same time; further ones are closed at once.
/// The gateway is the only one that has a use for the model, and uses a handful.
pub const MAX_CONNECTIONS: usize = 64;

/// The longest path that a Unix socket can have on macOS (104 bytes, with the zero at the
/// end). Linux allows a little more.
pub const MAX_SOCKET_PATH: usize = 103;

/// Starts to listen on `port` of this machine's loopback interface, and on no other.
pub fn listen(port: u16) -> Result<TcpListener, String> {
    TcpListener::bind((Ipv4Addr::LOCALHOST, port))
        .map_err(|error| format!("cannot listen on 127.0.0.1:{port}: {error}"))
}

/// Passes every connection that arrives at `listener` on to the Unix socket `socket`, on a
/// thread of its own, for as long as the process lives. A connection that arrives while
/// nothing listens on the socket (the server has not got that far, or has ended) is closed.
pub fn serve(listener: TcpListener, socket: PathBuf) {
    std::thread::spawn(move || {
        let open = Arc::new(AtomicUsize::new(0));
        for client in listener.incoming() {
            let Ok(client) = client else {
                // Out of file descriptors, most likely: wait for some to be given back.
                std::thread::sleep(Duration::from_millis(100));
                continue;
            };
            if open.fetch_add(1, Ordering::SeqCst) >= MAX_CONNECTIONS {
                open.fetch_sub(1, Ordering::SeqCst);
                continue;
            }
            let (open, socket) = (open.clone(), socket.clone());
            std::thread::spawn(move || {
                pass(client, &socket);
                open.fetch_sub(1, Ordering::SeqCst);
            });
        }
    });
}

/// Runs `command`, which is to listen on the Unix socket `socket`, with the relay in front of
/// it on `port`, until the command ends. Returns the status to exit with. This is what
/// `triage model-server` does, for a server that is started by hand (`llm/run-llm.sh`).
pub fn run_behind(port: u16, socket: &Path, command: &[OsString]) -> Result<i32, String> {
    let (program, arguments) = command.split_first().ok_or("no command was given")?;
    // First the port: if it is taken, no model is read into memory for nothing.
    let listener = listen(port)?;
    pass_signals_on();
    let mut child = Command::new(program)
        .args(arguments)
        .spawn()
        .map_err(|error| format!("{}: {error}", Path::new(program).display()))?;
    CHILD.store(child.id() as i32, Ordering::SeqCst);
    if ASKED_TO_END.load(Ordering::SeqCst) {
        // The signal came before it was known whom to pass it on to.
        pass_on(libc::SIGTERM);
    }
    serve(listener, socket.to_path_buf());
    let status = child.wait();
    CHILD.store(0, Ordering::SeqCst);
    let status = status.map_err(|error| format!("{}: {error}", Path::new(program).display()))?;
    // Ended by a signal: reported the way a shell does.
    Ok(status
        .code()
        .or(status.signal().map(|signal| 128 + signal))
        .unwrap_or(1))
}

/// The command that [`run_behind`] is waiting for, or 0.
static CHILD: AtomicI32 = AtomicI32::new(0);
/// A signal to end has come while there was no command to pass it on to.
static ASKED_TO_END: AtomicBool = AtomicBool::new(false);

/// Has a signal that asks this process to end (SIGTERM, or SIGHUP) passed on to the command
/// instead. The command then ends, and this process with it, as [`run_behind`] returns.
///
/// Without this, ending `triage model-server` left the model's server running, with nothing
/// listening for it any more: found on a Mac, by ending the one and looking for the other.
/// An interrupt from the keyboard is not passed on: it goes to the command as well, since
/// both are in the foreground, and the model's server takes a second one to mean "at once".
fn pass_signals_on() {
    for signal in [libc::SIGTERM, libc::SIGHUP] {
        // SAFETY: `action` is filled in completely before it is used, and the handler does
        // only what a signal handler may do (see `pass_on`).
        unsafe {
            let mut action: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = pass_on as extern "C" fn(libc::c_int) as libc::sighandler_t;
            action.sa_flags = libc::SA_RESTART;
            libc::sigemptyset(&mut action.sa_mask);
            libc::sigaction(signal, &action, std::ptr::null_mut());
        }
    }
}

/// The signal handler: reads and writes atomic values and calls `kill`, nothing else.
extern "C" fn pass_on(signal: libc::c_int) {
    let child = CHILD.load(Ordering::SeqCst);
    if child > 0 {
        // SAFETY: `kill` may be called from a signal handler. The number is that of a child
        // of this process that has not been waited for, so it cannot be another's by now.
        unsafe { libc::kill(child, signal) };
    } else {
        ASKED_TO_END.store(true, Ordering::SeqCst);
    }
}

/// Passes one connection on, until the server has said all it has to say.
fn pass(client: TcpStream, socket: &Path) {
    let Ok(server) = UnixStream::connect(socket) else {
        return;
    };
    // What the model writes is passed on as it comes, not collected into larger pieces.
    client.set_nodelay(true).ok();
    let (Ok(from_client), Ok(to_server)) = (client.try_clone(), server.try_clone()) else {
        return;
    };
    let up = std::thread::spawn(move || {
        copy(from_client, &to_server);
        // The client has nothing more to send. The server is told, which is also how it
        // learns that a client has gone away and an answer is no longer wanted.
        to_server.shutdown(Shutdown::Write).ok();
    });
    if let Ok(from_server) = server.try_clone() {
        copy(from_server, &client);
    }
    // The server has closed the connection, or the client no longer takes what it sends.
    client.shutdown(Shutdown::Both).ok();
    server.shutdown(Shutdown::Both).ok();
    up.join().ok();
}

/// Copies from one connection to the other until the first has ended or either fails.
fn copy(mut from: impl Read, mut to: impl Write) {
    let mut buffer = [0u8; 16 * 1024];
    loop {
        match from.read(&mut buffer) {
            Ok(0) => return,
            Ok(length) => {
                if to.write_all(&buffer[..length]).is_err() {
                    return;
                }
            }
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => {}
            Err(_) => return,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader};
    use std::os::unix::net::UnixListener;

    /// A relay in front of a socket in a new directory; nothing listens on the socket yet.
    fn relay() -> (tempfile::TempDir, PathBuf, u16) {
        let directory = tempfile::tempdir().unwrap();
        let socket = directory.path().join("llm.sock");
        let listener = listen(0).unwrap();
        let port = listener.local_addr().unwrap().port();
        serve(listener, socket.clone());
        (directory, socket, port)
    }

    fn connect(port: u16) -> TcpStream {
        let client = TcpStream::connect((Ipv4Addr::LOCALHOST, port)).unwrap();
        client
            .set_read_timeout(Some(Duration::from_secs(10)))
            .unwrap();
        client
    }

    #[test]
    fn it_listens_on_the_loopback_interface_only() {
        let listener = listen(0).unwrap();
        let address = listener.local_addr().unwrap();
        assert_eq!(address.ip(), Ipv4Addr::LOCALHOST);
        // A port that is taken is an error with the port in it, not a panic.
        let error = listen(address.port()).unwrap_err();
        assert!(
            error.starts_with(&format!("cannot listen on 127.0.0.1:{}", address.port())),
            "{error}"
        );
    }

    #[test]
    fn a_command_is_run_behind_the_relay_and_its_status_is_passed_on() {
        let directory = tempfile::tempdir().unwrap();
        let socket = directory.path().join("llm.sock");
        // A new port each time: the relay keeps a port for as long as the process lives,
        // which outside a test is as long as the command runs.
        let free = || listen(0).unwrap().local_addr().unwrap().port();
        let shell = |script: &str| -> Vec<OsString> {
            ["/bin/sh", "-c", script]
                .iter()
                .map(OsString::from)
                .collect()
        };
        assert_eq!(run_behind(free(), &socket, &shell("exit 3")), Ok(3));
        assert_eq!(
            run_behind(free(), &socket, &shell("kill -TERM $$")),
            Ok(143)
        );
        assert!(run_behind(free(), &socket, &[]).is_err());
        let error = run_behind(free(), &socket, &["/nowhere/llama-server".into()]).unwrap_err();
        assert!(error.starts_with("/nowhere/llama-server: "), "{error}");
        // A port that is taken: the command is not started at all.
        let taken = listen(0).unwrap();
        let port = taken.local_addr().unwrap().port();
        let mark = directory.path().join("started");
        let error =
            run_behind(port, &socket, &shell(&format!(": > '{}'", mark.display()))).unwrap_err();
        assert!(error.starts_with("cannot listen on 127.0.0.1:"), "{error}");
        assert!(!mark.exists());
    }

    #[test]
    fn what_a_client_sends_reaches_the_server_and_the_answer_comes_back() {
        let (_directory, socket, port) = relay();
        let server = UnixListener::bind(&socket).unwrap();
        let answering = std::thread::spawn(move || {
            let (mut connection, _) = server.accept().unwrap();
            let mut reader = BufReader::new(connection.try_clone().unwrap());
            // Two requests on one connection, each answered before the next is read.
            for _ in 0..2 {
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                connection
                    .write_all(format!("you said: {line}").as_bytes())
                    .unwrap();
            }
            // Then the server closes, and the client must see that.
        });
        let mut client = connect(port);
        let mut reader = BufReader::new(client.try_clone().unwrap());
        for request in ["first\n", "second\n"] {
            client.write_all(request.as_bytes()).unwrap();
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            assert_eq!(line, format!("you said: {request}"));
        }
        answering.join().unwrap();
        let mut rest = Vec::new();
        reader.read_to_end(&mut rest).unwrap();
        assert!(rest.is_empty());
    }

    #[test]
    fn a_large_answer_arrives_whole_after_the_client_has_stopped_sending() {
        let (_directory, socket, port) = relay();
        let server = UnixListener::bind(&socket).unwrap();
        let large: Vec<u8> = (0..3_000_000u32).map(|n| (n % 251) as u8).collect();
        let expected = large.clone();
        std::thread::spawn(move || {
            let (mut connection, _) = server.accept().unwrap();
            // The request ends when the client has stopped sending.
            let mut request = Vec::new();
            connection.read_to_end(&mut request).unwrap();
            assert_eq!(request, b"all of it, please");
            connection.write_all(&large).unwrap();
        });
        let mut client = connect(port);
        client.write_all(b"all of it, please").unwrap();
        client.shutdown(Shutdown::Write).unwrap();
        let mut answer = Vec::new();
        client.read_to_end(&mut answer).unwrap();
        assert!(answer == expected, "{} bytes arrived", answer.len());
    }

    #[test]
    fn the_server_learns_that_a_client_has_gone_away() {
        let (_directory, socket, port) = relay();
        let server = UnixListener::bind(&socket).unwrap();
        let client = connect(port);
        let (mut connection, _) = server.accept().unwrap();
        connection
            .set_read_timeout(Some(Duration::from_secs(10)))
            .unwrap();
        drop(client);
        // The end of the client's side arrives: a read returns nothing, without an error.
        let mut byte = [0u8; 1];
        assert_eq!(connection.read(&mut byte).unwrap(), 0);
    }

    #[test]
    fn a_connection_is_closed_while_nothing_listens_on_the_socket() {
        let (_directory, socket, port) = relay();
        // Before the server has made its socket, and after it has gone: closed, and the
        // relay goes on listening.
        for _ in 0..2 {
            let mut client = connect(port);
            let mut answer = Vec::new();
            // Closed properly or reset; nothing arrives either way.
            client.read_to_end(&mut answer).ok();
            assert!(answer.is_empty());
        }
        let server = UnixListener::bind(&socket).unwrap();
        std::thread::spawn(move || {
            let (mut connection, _) = server.accept().unwrap();
            connection.write_all(b"here now").unwrap();
        });
        let mut answer = String::new();
        connect(port).read_to_string(&mut answer).unwrap();
        assert_eq!(answer, "here now");
    }

    #[test]
    fn connections_beyond_the_limit_are_closed_and_the_earlier_ones_go_on() {
        let (_directory, socket, port) = relay();
        let server = UnixListener::bind(&socket).unwrap();
        let mut held = Vec::new();
        let mut accepted = Vec::new();
        for _ in 0..MAX_CONNECTIONS {
            held.push(connect(port));
            accepted.push(server.accept().unwrap().0);
        }
        // One too many: closed without reaching the server.
        let mut extra = connect(port);
        let mut answer = Vec::new();
        extra.read_to_end(&mut answer).ok();
        assert!(answer.is_empty());
        server.set_nonblocking(true).unwrap();
        assert!(server.accept().is_err());
        // The earlier ones still work.
        accepted[0].write_all(b"still here\n").unwrap();
        let mut line = String::new();
        BufReader::new(&held[0]).read_line(&mut line).unwrap();
        assert_eq!(line, "still here\n");
        // And when one of them ends, there is room again (once the relay has noticed).
        drop(held.pop());
        drop(accepted.pop());
        let patience = std::time::Instant::now();
        loop {
            let _again = connect(port);
            std::thread::sleep(Duration::from_millis(50));
            if server.accept().is_ok() {
                break;
            }
            assert!(patience.elapsed() < Duration::from_secs(10));
        }
    }
}
