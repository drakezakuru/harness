# Sqwidix v0.1.4.0.7 (`0.1.11`) — декомпозиция по зонам (вариант A: Electron-only Desktop)

Основа: [PLAN.md](./PLAN.md), [decisions.json](./decisions.json), вершина `v0.1.4.0-work` после закрытия `0.1.4.0.6`.
Решение владельца: **вариант A** — полное удаление Tauri/Rust Desktop (`harness-app/src-tauri/` и всех Tauri-шагов CI/матрицы/сборки), сохранение Electron единственным десктопом и сохранение точечного системного Rust вне GUI (`harness/src/harness/rust_supervisor.rs` и `backend/scripts/h_rust_supervisor.rs` без Cargo/Tauri).

## Волны и непересекающиеся зоны

| Волна | Зона | Пункты | Владение файлами | Зависимости |
|---|---|---|---|---|
| W1 (∥) | `A1-APP-REMOVE-TAURI` | Вариант A | `harness-app/` (`src-tauri/` удаление, `e2e-tauri/` удаление, Tauri-скрипты/файлы `packaging/`, `scripts/test-e2e-tauri.mjs`, `package.json` + `pnpm-lock.yaml`, `tests/` в `harness-app/`, `src/renderer/**`) | — |
| W1 (∥) | `C1-CI-SCRIPTS-GUARDS` | Вариант A | `.github/workflows/{acceptance,nightly,release-desktop}.yml`, `scripts/{run-bench-matrix.sh,vps-sync-and-test.sh,gen_secret_paths.py,rename-baseline.json}`, `dontdo/tests/fixtures/repository-secret-fixtures.json`, `harness/tests/{test_desktop_bridge_protocol.py,test_bench_scripts.py}`, `docs/harness/РАСШИРЕНИЯ.md`, `README.md` | — |
| W2 | `D1` | — | Манифесты `0.1.11` (`harness`, `harness-remote`, `harness-app`, `Sqwidix.appdata.xml`), `CHANGELOG.md`, `scripts/check-docs`, полный гейт, docs `0.1.4.0.7`, тег `v0.1.4.0.7`, Draft Release (8 вложений: 4 строки `SHA256SUMS`) | W1 |

## Пересчитанный состав матрицы и релиза (вариант A)

- **Матрица (`scripts/run-bench-matrix.sh`)**: `8/8` сьютов (`core`, `wheel`, `server`, `backend`, `pg_roundtrip`, `frontend`, `desktop_engine`, `electron`); сьюты `rust` и `tauri` удалены.
- **Draft Release (`release-desktop.yml`)**: **8 вложений** (Electron `.deb` для `x64` и `arm64`, 2 SBOM `Sqwidix-Electron-{x64,arm64}-deb.spdx.json`, `SHA256SUMS` из **4** строк, `SHA256SUMS.sigstore.json`, `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`).
- **Точечный системный Rust вне GUI**: `harness/src/harness/rust_supervisor.rs`, `backend/scripts/h_rust_supervisor.rs`, `harness/tests/test_rust_supervisor.py` сохраняются (компиляция напрямую через `rustc`, без Cargo/Tauri).
