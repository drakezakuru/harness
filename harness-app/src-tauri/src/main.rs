#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

fn main() {
    // Wry creates its own WebKit context. Set WebKit's process default on
    // the main thread before GTK, Tauri or the async runtime starts.
    #[cfg(target_os = "linux")]
    {
        std::env::set_var("WEBKIT_FORCE_SANDBOX", "1");
        // Preserve stricter user masks; new engine session entries must not be
        // group/world writable or the profile will correctly reject them on reopen.
        // SAFETY: We are still in main, before any application threads start.
        unsafe {
            let inherited = libc::umask(0o077);
            libc::umask(inherited | 0o022);
        }
    }
    harness_desktop_lib::run()
}
