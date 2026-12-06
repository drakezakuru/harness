use std::fs::{self, Metadata};
use std::io;
use std::os::unix::fs::{DirBuilderExt, MetadataExt};
use std::path::{Path, PathBuf};

const LEGACY_IDENTIFIER: &str = "com.drakuru.harness-desktop";

fn invalid_data() -> io::Error {
    io::Error::new(io::ErrorKind::PermissionDenied, "Sqwidix desktop data contains an unsafe path or permissions")
}

fn metadata(path: &Path) -> io::Result<Option<Metadata>> {
    match fs::symlink_metadata(path) {
        Ok(meta) => Ok(Some(meta)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    }
}

fn check_entry(meta: &Metadata, uid: u32, directory: bool) -> io::Result<()> {
    let valid = if directory { meta.is_dir() } else { meta.is_file() && meta.nlink() == 1 };
    let required = if directory { 0o700 } else { 0o400 };
    if !valid || meta.uid() != uid || meta.mode() & 0o022 != 0 || meta.mode() & required != required {
        return Err(invalid_data());
    }
    Ok(())
}

fn checked_parent(mut parent: &Path, uid: u32) -> io::Result<PathBuf> {
    // Resolve platform aliases (e.g., /var on macOS), not a desktop profile or its contents.
    let mut missing = Vec::new();
    while metadata(parent)?.is_none() {
        missing.push(parent.file_name().ok_or_else(invalid_data)?);
        parent = parent.parent().ok_or_else(invalid_data)?;
    }
    let mut base = fs::canonicalize(parent)?;
    for (index, entry) in base.ancestors().enumerate() {
        let meta = fs::symlink_metadata(entry)?;
        // /tmp may contain an already-owned config base, but don't create one in a shared directory.
        let sticky_ancestor = index > 0 && meta.uid() == 0 && meta.mode() & 0o1000 != 0;
        if !meta.is_dir() || (meta.uid() != uid && meta.uid() != 0) || (meta.mode() & 0o022 != 0 && !sticky_ancestor) {
            return Err(invalid_data());
        }
    }
    for entry in missing.into_iter().rev() {
        base.push(entry);
    }
    Ok(base)
}

fn has_desktop_state(path: &Path, uid: u32) -> io::Result<bool> {
    let Some(root) = metadata(path)? else { return Ok(false) };
    check_entry(&root, uid, true)?;
    let mut found = false;
    for (name, directory) in [("shell.json", false), ("owner.json", false), ("sessions", true), ("bin", true)] {
        let child = path.join(name);
        let Some(meta) = metadata(&child)? else { continue };
        check_entry(&meta, uid, directory)?;
        found = true;
        if name == "bin" {
            if let Some(executable) = metadata(&child.join("harness"))? {
                check_entry(&executable, uid, false)?;
            }
        } else if name == "sessions" {
            let mut dirs = vec![child];
            while let Some(dir) = dirs.pop() {
                for entry in fs::read_dir(dir)? {
                    let subpath = entry?.path();
                    let meta = fs::symlink_metadata(&subpath)?;
                    check_entry(&meta, uid, meta.is_dir())?;
                    if meta.is_dir() {
                        dirs.push(subpath);
                    }
                }
            }
        }
    }
    Ok(found)
}

/// Select the v0.0.3 app_data_dir in place if there is no Sqwidix application state yet.
/// The new identifier's directory may already exist for WebKit's data at setup time.
pub(crate) fn prepare_data_dir(current: &Path) -> io::Result<PathBuf> {
    extern "C" {
        fn geteuid() -> std::ffi::c_uint;
    }
    // SAFETY: POSIX geteuid takes no arguments and returns the effective process UID.
    let uid = unsafe { geteuid() };
    if !current.is_absolute() {
        return Err(invalid_data());
    }
    let parent = checked_parent(current.parent().ok_or_else(invalid_data)?, uid)?;
    let current = parent.join(current.file_name().ok_or_else(invalid_data)?);
    if !has_desktop_state(&current, uid)? {
        let legacy = parent.join(LEGACY_IDENTIFIER);
        if legacy != current && has_desktop_state(&legacy, uid)? {
            return Ok(legacy);
        }
    }
    fs::DirBuilder::new().recursive(true).mode(0o700).create(&current)?;
    Ok(current)
}

#[allow(dead_code)]
pub(crate) fn desktop_env(current: &str, legacy: &str) -> Option<String> {
    let value = |key| std::env::var(key).ok().filter(|value| !value.is_empty());
    value(current).or_else(|| value(legacy))
}
