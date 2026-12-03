use std::fs;
use std::path::{Component, Path, PathBuf};

use regex::Regex;

use crate::contract::{is_secret_path, is_vcs_or_config_path};
use crate::ipc::BridgeError;

const MAX_PATH: usize = 4096;

/// A bound folder must be an existing, real directory — never a symlink to somewhere else.
pub fn assert_bound_folder(input: &str) -> Result<PathBuf, BridgeError> {
    if input.is_empty()
        || input.len() > MAX_PATH
        || !Path::new(input).is_absolute()
        || input.contains('\0')
    {
        return Err(BridgeError::forbidden(
            "forbidden",
            "folder: absolute path expected",
        ));
    }

    let path = Path::new(input);
    let meta = fs::symlink_metadata(path).map_err(|_| {
        BridgeError::forbidden("forbidden", "folder: does not exist")
    })?;

    if meta.file_type().is_symlink() || !meta.is_dir() {
        return Err(BridgeError::forbidden(
            "forbidden",
            "folder: real directory expected",
        ));
    }

    fs::canonicalize(path)
        .map_err(|_| BridgeError::forbidden("forbidden", "folder: does not exist"))
}

/// Exclusion rule the bridge adds to every preview: canonical secrets, VCS internals, and build caches are never staged.
pub fn is_excluded(relative_path: &str) -> bool {
    if is_secret_path(relative_path) || is_vcs_or_config_path(relative_path) {
        return true;
    }
    let parts: Vec<String> = relative_path
        .replace('\\', "/")
        .split('/')
        .map(|p| p.to_lowercase().trim_end_matches(&['.', ' '][..]).to_string())
        .filter(|p| !p.is_empty())
        .collect();
    parts
        .iter()
        .any(|part| part.starts_with(".harness-") || part == "node_modules" || part == ".git")
}

/// The bind target for rsync is always a literal host from the server profile; the renderer supplies no host.
pub fn assert_pinned_target<'a>(
    host: &'a str,
    expected_fingerprint: &str,
) -> Result<&'a str, BridgeError> {
    let host_re = Regex::new(r"^[A-Za-z0-9._-]{1,253}$").expect("valid host regex");
    let fp_re = Regex::new(r"^SHA256:[A-Za-z0-9+/]{43}$").expect("valid fingerprint regex");
    if !host_re.is_match(host) {
        return Err(BridgeError::forbidden("forbidden", "server: invalid host"));
    }
    if !fp_re.is_match(expected_fingerprint) {
        return Err(BridgeError::forbidden(
            "forbidden",
            "server: pinned SHA256 fingerprint expected",
        ));
    }
    Ok(host)
}

pub fn within_root(root: &Path, candidate: &Path) -> bool {
    let mut r_comps = root.components();
    let mut c_comps = candidate.components();
    loop {
        match (r_comps.next(), c_comps.next()) {
            (None, _) => return true,
            (Some(a), Some(b)) if a == b => continue,
            (Some(Component::CurDir), _) => continue,
            _ => return false,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn rejects_non_absolute_or_missing_or_symlink() {
        assert!(assert_bound_folder("relative/path").is_err());
        assert!(assert_bound_folder("/nonexistent-harness-test-dir-xyz").is_err());

        let tmp = std::env::temp_dir().join(format!("harness-guard-{}", uuid::Uuid::new_v4()));
        let real_dir = tmp.join("real");
        let link_dir = tmp.join("link");
        fs::create_dir_all(&real_dir).unwrap();
        symlink(&real_dir, &link_dir).unwrap();

        let resolved = assert_bound_folder(real_dir.to_str().unwrap()).unwrap();
        assert_eq!(resolved, fs::canonicalize(&real_dir).unwrap());
        assert!(assert_bound_folder(link_dir.to_str().unwrap()).is_err());

        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn excludes_secrets_and_caches() {
        assert!(is_excluded(".env"));
        assert!(is_excluded("sub/.git/config"));
        assert!(is_excluded("node_modules/pkg/index.js"));
        assert!(is_excluded(".harness-staging/123"));
        assert!(!is_excluded("src/main.rs"));
    }
}
