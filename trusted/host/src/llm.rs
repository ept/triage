//! The local model, as far as the host side has to do with it: which file may be given to
//! the model's server, and how the gateway is told where the server is.
//!
//! The server itself is started by the wrapper app (see `wrapper/src/model.rs`), or by hand
//! with `llm/run-llm.sh`.

use std::path::{Path, PathBuf};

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

#[cfg(test)]
mod tests {
    use super::*;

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
