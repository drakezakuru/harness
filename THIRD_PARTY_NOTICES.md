# Third-Party Notices & Role Provenance

## Repository Component Licenses

**Package licenses (owner decision Q2, 2026-12-15, Sqwidix 0.1.4.5):** the Python packages
`sqwidix` (`harness/`) and `sqwidix-remote` (`harness-remote/`) are **MIT**; the Desktop app
`harness-app/` (Sqwidix Electron, the `.deb` release artifacts) stays **AGPL-3.0-or-later**.
Moving the Desktop to MIT requires a separate owner decision.

- `harness/` (OSS core CLI & engine, package `sqwidix`): **MIT** (`harness/LICENSE`, `harness/NOTICE`, `license = "MIT"` in `harness/pyproject.toml`)
- `harness-remote/` (remote/server/sidecar/web plane, package `sqwidix-remote`): **MIT** (`harness-remote/LICENSE`, `harness-remote/NOTICE`, `license = "MIT"` in `harness-remote/pyproject.toml`)
- `roles/local/` (local clean-room desktop/CLI role prompts & manifest): **MIT** (`roles/local/manifest.json`)
- `harness-app/` (Desktop, Electron-only host & bridge; Tauri removed in 0.1.4.0.7): **AGPL-3.0-or-later** (`harness-app/LICENSE`, `"license"` in `harness-app/package.json`)
- `backend/` (Server/guard backend): **AGPL-3.0-or-later** (`backend/LICENSE`)

## Quarantined Server Roles

- Files under `roles/*.md` and `roles/manifest.json` are **quarantined reference-only** server role definitions from the original server catalog.
- They are **not** copied into `roles/local/` and are excluded from local role loading (`SubagentRegistry.load(LOCAL_ROLES_DIR)`).

## Clean-Room & Attribution Verification

- Local roles in `roles/local/` (`critic-general`, `critic-adversarial`, `reviewer`, `security-auditor`, `qa-engineer`, `idea-architect`, `client-first-run`, `client-impatient`, `client-accessibility`, `client-maintainer`, `implementer`, `lead`, `arbiter`) are clean-room MIT-licensed prompts created for `sqwidix` v0.0.2.
- No hoplite source code was copied into this repository.
- Behavioral patterns inspired by external MIT OSS projects (such as Nous Research Hermes, MIT) are documented in `harness/NOTICE` without unattributed code copying.
