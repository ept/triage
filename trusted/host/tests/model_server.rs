//! `triage model-server`, as a program: what happens to the command when it is ended.

use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

fn wait_for(what: &str, mut done: impl FnMut() -> bool) {
    let start = Instant::now();
    while !done() {
        assert!(
            start.elapsed() < Duration::from_secs(20),
            "waited in vain for {what}"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
}

fn alive(pid: i32) -> bool {
    Command::new("/bin/kill")
        .args(["-0", &pid.to_string()])
        .stderr(Stdio::null())
        .status()
        .unwrap()
        .success()
}

fn free_port() -> u16 {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    listener.local_addr().unwrap().port()
}

/// The command that was started. It is ended when the test is over, however the test went:
/// left running, it would keep whoever waits for the test's output waiting as well.
struct Started(i32);

impl Drop for Started {
    fn drop(&mut self) {
        if alive(self.0) {
            signal("-KILL", self.0 as u32);
        }
    }
}

/// Starts `triage model-server` with a command that writes its process number to a file and
/// then stays (as the model's server does), and returns both once the command runs.
fn start(directory: &Path, ignoring: Option<&str>) -> (std::process::Child, Started) {
    let pid_file = directory.join("pid");
    let ignore = ignoring
        .map(|signal| format!("trap '' {signal}; "))
        .unwrap_or_default();
    let script = format!(
        "{ignore}echo $$ > '{}.new' && mv '{}.new' '{}' && exec sleep 600",
        pid_file.display(),
        pid_file.display(),
        pid_file.display()
    );
    let triage = Command::new(env!("CARGO_BIN_EXE_triage"))
        .arg("model-server")
        .arg(free_port().to_string())
        .arg(directory.join("llm.sock"))
        .args(["--", "/bin/sh", "-c", &script])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    wait_for("the command to start", || pid_file.exists());
    let pid = std::fs::read_to_string(&pid_file).unwrap();
    (triage, Started(pid.trim().parse().unwrap()))
}

fn signal(name: &str, pid: u32) {
    let sent = Command::new("/bin/kill")
        .args([name, &pid.to_string()])
        .status()
        .unwrap();
    assert!(sent.success());
}

#[test]
fn ending_it_ends_the_command_too() {
    // Found on a Mac: `triage model-server` was ended with SIGTERM, and the model's server
    // that it had started kept running, with nothing listening for it any more.
    for name in ["-TERM", "-HUP"] {
        let directory = tempfile::tempdir().unwrap();
        let (mut triage, command) = start(directory.path(), None);
        assert!(alive(command.0));
        signal(name, triage.id());
        let status = triage.wait().unwrap();
        // It reports how the command ended, as it does when the command ends by itself.
        let expected = if name == "-TERM" { 128 + 15 } else { 128 + 1 };
        assert_eq!(status.code(), Some(expected), "{name}");
        assert!(!alive(command.0), "{name}: the command is still running");
    }
}

#[test]
fn it_stays_for_as_long_as_the_command_does() {
    // A command that does not end when asked to: then `triage model-server` does not end
    // either, and goes on passing connections to it, so that nothing is left behind unseen.
    let directory = tempfile::tempdir().unwrap();
    let (mut triage, command) = start(directory.path(), Some("TERM"));
    signal("-TERM", triage.id());
    std::thread::sleep(Duration::from_millis(300));
    assert!(alive(command.0));
    assert!(
        triage.try_wait().unwrap().is_none(),
        "it ended before its command"
    );
    signal("-KILL", command.0 as u32);
    assert_eq!(triage.wait().unwrap().code(), Some(128 + 9));
}
