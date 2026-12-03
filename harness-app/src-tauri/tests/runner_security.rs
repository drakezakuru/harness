use std::collections::HashMap;

use harness_desktop_lib::contract::{safe_rel_path, BuiltCommand};
use harness_desktop_lib::runner::invoke_cli;
use serde_json::json;

#[test]
fn protected_paths_use_compatibility_normalization() {
    for path in [".ｅｎｖ", "src/．ｅｎｖ", "keys/ｉｄ＿ｅｄ２５５１９", "src/．ｇｉｔ/config", "src/．．/other", "src/file：secret"] {
        assert!(!safe_rel_path(path), "allowed {path}");
    }
    assert!(safe_rel_path("src/имя.txt"));
}

#[tokio::test]
async fn cli_stdin_still_returns_safe_nested_frames_and_live_callback() {
    let secret = ["fixture", "-actual-", "literal"].concat();
    let env = HashMap::from([("TEST_SECRET".to_string(), secret.clone())]);
    let request = json!({"nested": [secret], "entry": "привет", "url": "https://user:token@example.test/path"});
    let built = BuiltCommand { argv: vec![], stdin: Some(request.to_string()) };
    let mut streamed = vec![];
    let result = invoke_cli::<_, fn(_, _)>(
        "/bin/cat", "commands.preview", &built, 1_000, std::path::Path::new("/"), &env,
        None, Some(|value| streamed.push(value)), None,
    ).await;

    assert!(result.ok, "{:?}", result.error);
    assert_eq!(result.exit_code, Some(0));
    let expected = json!({"nested": ["[секрет вырезан]"], "entry": "привет", "url": "https://[секрет вырезан]@example.test/path"});
    assert_eq!(result.frames, vec![expected.clone()]);
    assert_eq!(streamed, vec![expected]);
    assert!(!result.text.contains(&secret));
    assert!(!result.text.contains("user:token"));
}
