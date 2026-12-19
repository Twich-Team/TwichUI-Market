//! User-requested "start fresh" for this PC's Companion.
//!
//! The Companion keeps its saved connection, offline cache and settings in one data folder and
//! its credentials in the Windows vault. Reinstalling deliberately preserves both, so a stale or
//! unreadable saved connection could never be cleared by reinstalling. A reset is *requested*
//! while the app runs, but *performed at the next start*, before anything opens the cache
//! database: Windows cannot delete files that are still open.
//!
//! Safety properties, all covered by tests:
//! * only a folder literally named after the app identifier is ever touched;
//! * credentials are removed first and a failure stops the reset, because leaving a credential
//!   behind would let the app rebuild the same stale connection;
//! * the `exports` folder (files the user asked for) is never deleted;
//! * symbolic links are removed, never followed;
//! * nothing outside the data folder is deleted, including files installed in the game.
use crate::{settings::PRODUCTION_ORIGIN, Error, Result};
use std::{
    fs,
    io::Read,
    path::{Path, PathBuf},
};

/// Must equal `identifier` in `tauri.conf.json`. The folder name doubles as a safety check.
pub const DATA_FOLDER: &str = "team.twich.market";
/// The private development build (`tauri.dev.conf.json`) keeps its data beside the release data.
pub const DEV_DATA_FOLDER: &str = "team.twich.market.dev";
/// Presence of this file asks the next start to perform a reset.
pub const MARKER: &str = "reset-requested-v1";
/// User-requested exports live here and survive a reset.
pub const KEEP: &str = "exports";
const MAX_SETTINGS_BYTES: u64 = 8192;
const MAX_SERVER_CHARS: usize = 512;

/// Confirms `dir` is the Companion's own data folder. Returns whether it exists.
fn validate(dir: &Path) -> Result<bool> {
    let name = dir.file_name().and_then(|name| name.to_str());
    if !dir.is_absolute() || !matches!(name, Some(DATA_FOLDER | DEV_DATA_FOLDER)) {
        return Err(Error::Invalid("unexpected Companion data folder"));
    }
    match fs::symlink_metadata(dir) {
        Ok(meta) if meta.file_type().is_dir() => Ok(true),
        Ok(_) => Err(Error::Invalid("Companion data folder is not a plain folder")),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error.into()),
    }
}

/// Records that the next start should clear this PC's saved Companion data.
pub fn request(dir: &Path) -> Result<()> {
    validate(dir)?;
    fs::create_dir_all(dir)?;
    fs::write(dir.join(MARKER), b"reset requested\n")?;
    Ok(())
}

/// Withdraws a request, for example when the app could not begin closing.
pub fn cancel(dir: &Path) {
    let _ = fs::remove_file(dir.join(MARKER));
}

/// True when a plain marker file is present.
pub fn pending(dir: &Path) -> bool {
    fs::symlink_metadata(dir.join(MARKER)).is_ok_and(|meta| meta.file_type().is_file())
}

/// Performs a requested reset. Returns `Ok(false)` when none was requested. A failed reset
/// withdraws its request so one persistent failure can never trap every future start.
pub fn apply_pending(dir: &Path, remove_credential: &dyn Fn(&str) -> Result<()>) -> Result<bool> {
    if !pending(dir) {
        return Ok(false);
    }
    let result = reset(dir, remove_credential);
    if result.is_err() {
        cancel(dir);
    }
    result.map(|()| true)
}

/// Removes saved credentials, then everything in the data folder except [`KEEP`].
pub fn reset(dir: &Path, remove_credential: &dyn Fn(&str) -> Result<()>) -> Result<()> {
    if !validate(dir)? {
        return Ok(());
    }
    for server in servers(dir) {
        match remove_credential(&server) {
            // Nothing stored, or not a server address that could own a stored credential.
            Ok(()) | Err(Error::CredentialMissing) | Err(Error::Invalid(_)) => {}
            Err(error) => return Err(error),
        }
    }
    let mut first_failure = None;
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        if entry.file_name() == KEEP {
            continue;
        }
        if let Err(error) = remove_entry(&entry.path()) {
            first_failure.get_or_insert(error);
        }
    }
    match first_failure {
        Some(error) => Err(error.into()),
        None => Ok(()),
    }
}

fn remove_entry(path: &PathBuf) -> std::io::Result<()> {
    let kind = fs::symlink_metadata(path)?.file_type();
    if kind.is_symlink() {
        // Never follow a link out of the data folder. Directory links need remove_dir on Windows.
        fs::remove_file(path).or_else(|_| fs::remove_dir(path))
    } else if kind.is_dir() {
        fs::remove_dir_all(path)
    } else {
        fs::remove_file(path)
    }
}

/// Server addresses that may own stored credentials: the production origin and, when the saved
/// settings can still be read, whichever server they name.
fn servers(dir: &Path) -> Vec<String> {
    let mut servers = vec![PRODUCTION_ORIGIN.to_string()];
    if let Some(saved) = saved_server(dir) {
        if !servers.contains(&saved) {
            servers.push(saved);
        }
    }
    servers
}

fn saved_server(dir: &Path) -> Option<String> {
    let path = dir.join("settings.json");
    let meta = fs::symlink_metadata(&path).ok()?;
    if !meta.file_type().is_file() || meta.len() > MAX_SETTINGS_BYTES {
        return None;
    }
    let mut text = String::new();
    fs::File::open(&path).ok()?.take(MAX_SETTINGS_BYTES).read_to_string(&mut text).ok()?;
    let value: serde_json::Value = serde_json::from_str(&text).ok()?;
    let server = value.get("server")?.as_str()?;
    (server.len() <= MAX_SERVER_CHARS).then(|| server.to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    fn data_dir(root: &Path) -> PathBuf {
        let dir = root.join(DATA_FOLDER);
        fs::create_dir_all(&dir).unwrap();
        dir
    }
    fn populate(dir: &Path) {
        fs::write(dir.join("settings.json"), r#"{"server":"https://other.example/"}"#).unwrap();
        fs::write(dir.join("market-v1.sqlite"), b"cache").unwrap();
        fs::write(dir.join("market-v1.sqlite-wal"), b"wal").unwrap();
        fs::create_dir_all(dir.join("archive/nested")).unwrap();
        fs::write(dir.join("archive/nested/page.json"), b"{}").unwrap();
        fs::create_dir_all(dir.join(KEEP)).unwrap();
        fs::write(dir.join(KEEP).join("prices.csv"), b"keep me").unwrap();
    }
    fn names(dir: &Path) -> Vec<String> {
        let mut names: Vec<_> = fs::read_dir(dir)
            .unwrap()
            .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        names.sort();
        names
    }

    #[test]
    fn requested_reset_clears_saved_data_and_credentials_but_keeps_exports() {
        let root = tempfile::tempdir().unwrap();
        let dir = data_dir(root.path());
        populate(&dir);
        request(&dir).unwrap();
        assert!(pending(&dir));
        let removed = RefCell::new(Vec::new());
        let done = apply_pending(&dir, &|server| {
            removed.borrow_mut().push(server.to_string());
            Ok(())
        })
        .unwrap();
        assert!(done);
        assert_eq!(names(&dir), vec![KEEP.to_string()]);
        assert_eq!(fs::read(dir.join(KEEP).join("prices.csv")).unwrap(), b"keep me");
        assert_eq!(*removed.borrow(), vec![PRODUCTION_ORIGIN.to_string(), "https://other.example/".to_string()]);
        // The marker went with the data, so the next start is a normal start.
        assert!(!pending(&dir));
        assert!(!apply_pending(&dir, &|_| Ok(())).unwrap());
    }

    #[test]
    fn nothing_happens_without_a_request() {
        let root = tempfile::tempdir().unwrap();
        let dir = data_dir(root.path());
        populate(&dir);
        let before = names(&dir);
        assert!(!apply_pending(&dir, &|_| panic!("no credential may be touched")).unwrap());
        assert_eq!(names(&dir), before);
    }

    #[test]
    fn only_the_companion_data_folder_can_be_reset() {
        let root = tempfile::tempdir().unwrap();
        let wrong = root.path().join("Documents");
        fs::create_dir_all(&wrong).unwrap();
        fs::write(wrong.join("important.txt"), b"mine").unwrap();
        assert!(request(&wrong).is_err());
        assert!(reset(&wrong, &|_| Ok(())).is_err());
        assert!(reset(Path::new("relative").join(DATA_FOLDER).as_path(), &|_| Ok(())).is_err());
        assert_eq!(fs::read(wrong.join("important.txt")).unwrap(), b"mine");
        // Even a forged marker inside the wrong folder is ignored.
        fs::write(wrong.join(MARKER), b"x").unwrap();
        assert!(apply_pending(&wrong, &|_| Ok(())).is_err());
        assert_eq!(fs::read(wrong.join("important.txt")).unwrap(), b"mine");
    }

    #[test]
    fn a_credential_failure_keeps_the_data_and_withdraws_the_request() {
        let root = tempfile::tempdir().unwrap();
        let dir = data_dir(root.path());
        populate(&dir);
        let before = names(&dir);
        request(&dir).unwrap();
        let outcome = apply_pending(&dir, &|_| Err(Error::Vault));
        assert!(matches!(outcome, Err(Error::Vault)));
        // Data must stay: with the credential still present the app would rebuild the stale connection.
        let mut after = names(&dir);
        after.retain(|name| name != MARKER);
        let mut expected = before;
        expected.retain(|name| name != MARKER);
        assert_eq!(after, expected);
        assert!(!pending(&dir), "a failing reset must not repeat on every start");
    }

    #[test]
    fn missing_credentials_and_unusable_server_names_are_not_failures() {
        let root = tempfile::tempdir().unwrap();
        let dir = data_dir(root.path());
        fs::write(dir.join("settings.json"), r#"{"server":"not a url"}"#).unwrap();
        fs::write(dir.join("market-v1.sqlite"), b"cache").unwrap();
        reset(&dir, &|server| {
            if server == PRODUCTION_ORIGIN {
                Err(Error::CredentialMissing)
            } else {
                Err(Error::Invalid("server URL"))
            }
        })
        .unwrap();
        assert!(names(&dir).is_empty());
    }

    #[test]
    fn unreadable_settings_still_clear_the_production_credential() {
        let root = tempfile::tempdir().unwrap();
        let dir = data_dir(root.path());
        fs::write(dir.join("settings.json"), b"{ truncated").unwrap();
        let removed = RefCell::new(Vec::new());
        reset(&dir, &|server| {
            removed.borrow_mut().push(server.to_string());
            Ok(())
        })
        .unwrap();
        assert_eq!(*removed.borrow(), vec![PRODUCTION_ORIGIN.to_string()]);
        assert!(names(&dir).is_empty());
    }

    #[test]
    fn the_private_development_folder_is_accepted_but_lookalikes_are_not() {
        let root = tempfile::tempdir().unwrap();
        let dev = root.path().join(DEV_DATA_FOLDER);
        fs::create_dir_all(&dev).unwrap();
        fs::write(dev.join("settings.json"), b"{}").unwrap();
        reset(&dev, &|_| Ok(())).unwrap();
        assert!(names(&dev).is_empty());
        for lookalike in ["team.twich.market.other", "team.twich", "Team.Twich.Market", "market"] {
            let folder = root.path().join(lookalike);
            fs::create_dir_all(&folder).unwrap();
            fs::write(folder.join("keep.txt"), b"mine").unwrap();
            assert!(reset(&folder, &|_| Ok(())).is_err(), "{lookalike}");
            assert!(folder.join("keep.txt").exists());
        }
    }

    #[test]
    fn a_missing_data_folder_is_already_fresh() {
        let root = tempfile::tempdir().unwrap();
        let dir = root.path().join(DATA_FOLDER);
        reset(&dir, &|_| panic!("nothing to remove")).unwrap();
        assert!(!apply_pending(&dir, &|_| Ok(())).unwrap());
        // Requesting creates the folder only so the marker has somewhere to live.
        request(&dir).unwrap();
        assert!(pending(&dir));
    }

    #[cfg(unix)]
    #[test]
    fn links_are_removed_without_following_them_out_of_the_data_folder() {
        let root = tempfile::tempdir().unwrap();
        let dir = data_dir(root.path());
        let outside = root.path().join("outside");
        fs::create_dir_all(&outside).unwrap();
        fs::write(outside.join("precious.txt"), b"mine").unwrap();
        std::os::unix::fs::symlink(&outside, dir.join("link-to-outside")).unwrap();
        std::os::unix::fs::symlink(outside.join("precious.txt"), dir.join("link-to-file")).unwrap();
        reset(&dir, &|_| Ok(())).unwrap();
        assert!(names(&dir).is_empty());
        assert_eq!(fs::read(outside.join("precious.txt")).unwrap(), b"mine");
    }

    #[test]
    fn a_saved_server_name_is_bounded() {
        let root = tempfile::tempdir().unwrap();
        let dir = data_dir(root.path());
        fs::write(dir.join("settings.json"), format!(r#"{{"server":"{}"}}"#, "a".repeat(600))).unwrap();
        assert_eq!(servers(&dir), vec![PRODUCTION_ORIGIN.to_string()]);
    }
}
