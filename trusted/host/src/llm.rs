//! The local model, as far as the host side has to do with it: which file may be given to
//! the model's server, and how the gateway is told where the server is.
//!
//! The server itself is started by the wrapper app (see `wrapper/src/model.rs`), or by hand
//! with `llm/run-llm.sh`.
//!
//! The wrapper's server takes many gigabytes of memory, and must not stay behind when the
//! wrapper has gone. The wrapper sees to that as long as the process that it has supervise
//! the server lives (see there). If that process is ended at the same moment as the wrapper,
//! and without warning (`kill -KILL` of everything called `email-triage`, as tried on a Mac
//! in December 2026), nothing is left to end the server. For that case the supervising
//! process notes which process the server is ([`record_server`]), and whoever starts the next
//! server, or runs `triage down`, ends the one that was left ([`end_recorded_server`]).

use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, Instant};

use serde_json::{Value, json};

/// Checks a model file that the user has chosen, and returns its real path (without symbolic
/// links, which the sandbox profile of the model's server needs).
///
/// The server's sandbox lets it read the directory that the model is in, and nothing else
/// under `/Users`. That is worth nothing if the directory is the user's home directory or
/// contains it, so such a file is refused. `home` is the user's home directory.
pub fn check_model(file: &Path, home: Option<&Path>) -> Result<PathBuf, String> {
    if !file.is_absolute() {
        return Err("Give the whole path of the model file, starting with a slash.".into());
    }
    let real = file.canonicalize().map_err(|error| match error.kind() {
        std::io::ErrorKind::NotFound => format!("There is no file {}.", file.display()),
        _ => format!("{}: {error}", file.display()),
    })?;
    if !real.is_file() {
        return Err(format!("{} is not a file.", real.display()));
    }
    let gguf = real
        .extension()
        .is_some_and(|extension| extension.eq_ignore_ascii_case("gguf"));
    if !gguf {
        return Err("The model must be a file in GGUF format (its name ends in .gguf).".into());
    }
    let directory = real.parent().ok_or("The model file is in no directory.")?;
    let home = home.map(|home| home.canonicalize().unwrap_or_else(|_| home.to_path_buf()));
    if directory == Path::new("/") || home.is_some_and(|home| home.starts_with(directory)) {
        return Err(format!(
            "The model's server may read everything in the directory of the model file, so \
             that must be a directory for models only, not {}. Move the file into a directory \
             of its own (~/models, say).",
            directory.display()
        ));
    }
    Ok(real)
}

/// What the gateway is told about a model server on this machine that listens on `port` and
/// expects `key`: the gateway runs in a container, from which this machine has this name.
pub fn gateway_config(port: u16, key: &str) -> Value {
    json!({"base_url": format!("http://host.docker.internal:{port}"), "api_key": key})
}

// ---------------------------------------------------------------------------------------------
// A server that was left behind

/// The file in the data directory that says which process the wrapper's model server is.
pub const SERVER_RECORD: &str = "llm.pid";

/// When the process `pid` was started, as `ps` prints it (to the second), or `None` if there
/// is no such process. A process that has ended and only waits to be collected counts as
/// not there.
fn started(pid: u32) -> Option<String> {
    let output = Command::new("/bin/ps")
        .args(["-o", "stat=", "-o", "lstart=", "-p", &pid.to_string()])
        .env("LC_ALL", "C")
        .output()
        .ok()?;
    let text = String::from_utf8_lossy(&output.stdout);
    let (state, started) = text.trim().split_once(char::is_whitespace)?;
    (!state.starts_with('Z')).then(|| started.trim().to_string())
}

/// Notes in `record` that the model's server is the process `pid`, together with the time
/// at which that process was started: a number alone would, later, be the number of some
/// other process.
pub fn record_server(record: &Path, pid: u32) -> Result<(), String> {
    let started = started(pid).ok_or_else(|| format!("there is no process {pid}"))?;
    // Written next to it and moved into place, so that the record is never there in part.
    let unfinished = record.with_extension("unfinished");
    std::fs::write(&unfinished, format!("{pid}\n{started}\n"))
        .and_then(|_| std::fs::rename(&unfinished, record))
        .map_err(|error| format!("{}: {error}", record.display()))
}

/// Removes `record` if it is about the process `pid` (and not about a server that was
/// started since).
pub fn forget_server(record: &Path, pid: u32) {
    if recorded(record).is_some_and(|(recorded, _)| recorded == pid) {
        std::fs::remove_file(record).ok();
    }
}

fn recorded(record: &Path) -> Option<(u32, String)> {
    let text = std::fs::read_to_string(record).ok()?;
    let mut lines = text.lines();
    let pid: u32 = lines.next()?.parse().ok()?;
    let started = lines.next()?.to_string();
    // Not a process of the user's: 0 and 1 mean other things to `kill`.
    (pid > 1).then_some((pid, started))
}

/// Ends the model server that `record` is about, if that process still exists, and removes
/// the record. Returns whether a server was ended. It is asked to end first, and made to
/// after `patience`.
pub fn end_recorded_server(record: &Path, patience: Duration) -> bool {
    let Some((pid, at)) = recorded(record) else {
        // Nothing, or nothing that can be read: either way, nothing to keep.
        std::fs::remove_file(record).ok();
        return false;
    };
    let there = || started(pid).as_deref() == Some(at.as_str());
    let found = there();
    if found {
        for (signal, patience) in [("-TERM", patience), ("-KILL", Duration::from_secs(2))] {
            Command::new("/bin/kill")
                .args([signal, &pid.to_string()])
                .status()
                .ok();
            let since = Instant::now();
            while there() && since.elapsed() < patience {
                std::thread::sleep(Duration::from_millis(50));
            }
            if !there() {
                break;
            }
        }
    }
    std::fs::remove_file(record).ok();
    found
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A process that does nothing for a long time; with `stubborn`, one that does not end
    /// when asked to.
    fn idle(stubborn: bool) -> std::process::Child {
        let script = if stubborn {
            "trap '' TERM; while :; do sleep 1; done"
        } else {
            "exec sleep 600"
        };
        let child = Command::new("/bin/sh")
            .args(["-c", script])
            .spawn()
            .unwrap();
        // Until the shell has got as far as the script, it would still end when asked to.
        std::thread::sleep(Duration::from_millis(300));
        child
    }

    #[test]
    fn a_server_that_was_left_behind_is_ended() {
        use std::os::unix::process::ExitStatusExt;
        let directory = tempfile::tempdir().unwrap();
        let record = directory.path().join(SERVER_RECORD);
        // Without a record there is nothing to do.
        assert!(!end_recorded_server(&record, Duration::from_secs(5)));

        let mut server = idle(false);
        record_server(&record, server.id()).unwrap();
        let text = std::fs::read_to_string(&record).unwrap();
        assert!(text.starts_with(&format!("{}\n", server.id())), "{text}");
        assert!(end_recorded_server(&record, Duration::from_secs(5)));
        assert_eq!(server.wait().unwrap().signal(), Some(15));
        assert!(!record.exists());

        // One that does not end when asked is made to.
        let mut server = idle(true);
        record_server(&record, server.id()).unwrap();
        assert!(end_recorded_server(&record, Duration::from_millis(300)));
        assert_eq!(server.wait().unwrap().signal(), Some(9));
    }

    #[test]
    fn only_the_recorded_process_is_ended() {
        let directory = tempfile::tempdir().unwrap();
        let record = directory.path().join(SERVER_RECORD);
        let mut other = idle(false);
        // The number of a process that exists, but which was started at another time: the
        // server has gone, and its number has been given to something else since.
        std::fs::write(
            &record,
            format!("{}\nMon Jan  1 00:00:00 2001\n", other.id()),
        )
        .unwrap();
        assert!(!end_recorded_server(&record, Duration::from_secs(1)));
        assert!(!record.exists());
        // Nor is anything done with what is not the number of a process of the user's.
        for text in ["", "0\nx\n", "1\nx\n", "-1\nx\n", "many\n", "12 13\nx\n"] {
            std::fs::write(&record, text).unwrap();
            assert!(
                !end_recorded_server(&record, Duration::from_secs(1)),
                "{text:?}"
            );
            assert!(!record.exists());
        }
        assert_eq!(other.try_wait().unwrap(), None, "it was left alone");

        // A record is forgotten only by the one whose process it is about.
        record_server(&record, other.id()).unwrap();
        forget_server(&record, other.id() + 1);
        assert!(record.exists());
        forget_server(&record, other.id());
        assert!(!record.exists());
        other.kill().unwrap();
        other.wait().unwrap();
        assert!(record_server(&record, other.id()).is_err());
    }

    #[test]
    fn a_model_file_in_a_directory_of_its_own_is_accepted() {
        let home = tempfile::tempdir().unwrap();
        let models = home.path().join("models");
        std::fs::create_dir(&models).unwrap();
        let file = models.join("small.GGUF");
        std::fs::write(&file, b"GGUF").unwrap();
        // Through a symbolic link, the real path is returned.
        let link = home.path().join("models-link");
        std::os::unix::fs::symlink(&models, &link).unwrap();
        let checked = check_model(&link.join("small.GGUF"), Some(home.path())).unwrap();
        assert_eq!(checked, file.canonicalize().unwrap());
    }

    #[test]
    fn other_files_are_refused() {
        let home = tempfile::tempdir().unwrap();
        let models = home.path().join("models");
        std::fs::create_dir(&models).unwrap();
        std::fs::write(models.join("notes.txt"), b"x").unwrap();
        std::fs::write(home.path().join("loose.gguf"), b"GGUF").unwrap();
        std::fs::create_dir(models.join("directory.gguf")).unwrap();
        let refused = |file: &Path| check_model(file, Some(home.path())).unwrap_err();

        assert!(refused(Path::new("models/small.gguf")).contains("whole path"));
        assert!(refused(&models.join("missing.gguf")).contains("missing.gguf"));
        assert!(refused(&models.join("notes.txt")).contains("GGUF"));
        assert!(refused(&models.join("directory.gguf")).contains("not a file"));
        // In the home directory itself, the server could read all of it.
        assert!(refused(&home.path().join("loose.gguf")).contains("models only"));
        // Likewise in a directory that contains the home directory.
        let above = home.path().join("above.gguf");
        std::fs::write(&above, b"GGUF").unwrap();
        let inner_home = models.clone();
        assert!(
            check_model(&above, Some(&inner_home))
                .unwrap_err()
                .contains("models only")
        );
    }

    #[test]
    fn the_gateway_reaches_the_server_under_the_name_of_this_machine() {
        assert_eq!(
            gateway_config(8012, "secret"),
            json!({"base_url": "http://host.docker.internal:8012", "api_key": "secret"})
        );
    }
}
