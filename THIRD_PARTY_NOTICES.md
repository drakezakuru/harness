# Third-Party Notices & Role Provenance

## Repository Component Licenses

- `harness/` (OSS core CLI & sidecar engine): **MIT** (`harness/LICENSE`, `harness/NOTICE`)
- `roles/local/` (local clean-room desktop/CLI role prompts & manifest): **MIT** (`roles/local/manifest.json`)
- `harness-app/` (Desktop Studio, Electron/Tauri host & bridge): **AGPL-3.0-or-later** (`harness-app/LICENSE`, `harness-app/src-tauri/Cargo.toml`)
- `backend/` (Server/guard backend): **AGPL-3.0-or-later** (`backend/LICENSE`)

## Quarantined Server Roles

- Files under `roles/*.md` and `roles/manifest.json` are **quarantined reference-only** server role definitions from the original server catalog.
- They are **not** copied into `roles/local/` and are excluded from local role loading (`SubagentRegistry.load(LOCAL_ROLES_DIR)`).

## Clean-Room & Attribution Verification

- Local roles in `roles/local/` (`critic-general`, `critic-adversarial`, `reviewer`, `security-auditor`, `qa-engineer`, `idea-architect`, `client-first-run`, `client-impatient`, `client-accessibility`, `client-maintainer`, `implementer`, `lead`, `arbiter`) are clean-room MIT-licensed prompts created for `sqwidix` v0.0.2.
- No hoplite source code was copied into this repository.
- Behavioral patterns inspired by external MIT OSS projects (such as Nous Research Hermes, MIT) are documented in `harness/NOTICE` without unattributed code copying.
