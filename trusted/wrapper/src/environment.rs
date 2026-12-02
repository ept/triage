//! The environment of the wrapper when it is started as an application.
//!
//! A program that is started from the Finder or the Dock does not get the search path of a
//! terminal: only the system's own directories are on it, and `docker` is in none of them.
//! So the usual places for it are added, behind what is already there.

use std::ffi::{OsStr, OsString};
use std::path::{Path, PathBuf};

/// Where Docker's command line and its helpers are usually installed on macOS.
const USUAL_PLACES: &[&str] = &[
    "/usr/local/bin",
    "/opt/homebrew/bin",
    "/Applications/Docker.app/Contents/Resources/bin",
];

/// The search path `path` with the usual places added that exist (according to `exists`) and
/// are not on it yet; `home` is the user's home directory. What is on the path already keeps
/// its place before them.
pub fn search_path(
    path: &OsStr,
    home: Option<&Path>,
    exists: impl Fn(&Path) -> bool,
) -> Option<OsString> {
    let mut directories: Vec<PathBuf> = std::env::split_paths(path).collect();
    let usual = USUAL_PLACES
        .iter()
        .map(PathBuf::from)
        .chain(home.map(|home| home.join(".docker/bin")));
    for place in usual {
        if exists(&place) && !directories.contains(&place) {
            directories.push(place);
        }
    }
    std::env::join_paths(directories).ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_usual_places_are_added_behind_what_is_there() {
        let all = |_: &Path| true;
        let path = search_path(
            OsStr::new("/usr/bin:/bin"),
            Some(Path::new("/Users/robin")),
            all,
        );
        assert_eq!(
            path.unwrap(),
            "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin:\
             /Applications/Docker.app/Contents/Resources/bin:/Users/robin/.docker/bin"
        );
    }

    #[test]
    fn nothing_is_added_twice_and_nothing_that_is_not_there() {
        let some = |place: &Path| place == Path::new("/opt/homebrew/bin");
        let path = search_path(OsStr::new("/opt/homebrew/bin:/usr/bin"), None, some);
        assert_eq!(path.unwrap(), "/opt/homebrew/bin:/usr/bin");
        let path = search_path(OsStr::new("/usr/bin"), None, some);
        assert_eq!(path.unwrap(), "/usr/bin:/opt/homebrew/bin");
        let none = |_: &Path| false;
        let path = search_path(OsStr::new("/usr/bin"), Some(Path::new("/home/robin")), none);
        assert_eq!(path.unwrap(), "/usr/bin");
    }
}
