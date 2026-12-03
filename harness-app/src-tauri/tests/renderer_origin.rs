use harness_desktop_lib::{is_allowed_tauri_url, matches_renderer_url};
use tauri::Url;

#[test]
fn only_the_exact_renderer_document_can_reach_the_native_bridge() {
    let expected = Url::parse("http://127.0.0.1:5173/index.html").unwrap();
    assert!(matches_renderer_url("http://127.0.0.1:5173/index.html?lang=en#/settings", &expected));
    for url in [
        "http://localhost:5173/index.html",
        "http://127.0.0.1:12040/index.html",
        "http://127.0.0.1:5173/other.html",
        "http://user@127.0.0.1:5173/index.html",
        "https://127.0.0.1:5173/index.html",
        "http://127.0.0.1.example.test:5173/index.html",
    ] {
        assert!(!matches_renderer_url(url, &expected), "allowed {url}");
    }
}

#[test]
fn a_different_local_site_is_not_the_packaged_renderer() {
    assert!(!is_allowed_tauri_url("http://127.0.0.1:12040/"));
    assert!(!is_allowed_tauri_url("http://localhost:12040/"));
}
