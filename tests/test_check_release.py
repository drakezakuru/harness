"""Exercise the real release-contract guard against disposable fixture checkouts."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

GUARD = Path(__file__).resolve().parents[1] / "scripts" / "check-release"

BASE_DONE_DETAIL = (
    "гейт `e6f3361` run `50647869763` **5/5 success**; тег `v0.1.5.1` "
    "(Draft Release проверка)."
)
TARGET_DONE_DETAIL = (
    "гейт run `50647869763` **5/5 success**; тег `v0.1.5.2` "
    "(Draft Release проверка)."
)
IN_PROGRESS_DETAIL = "W1–W6 выполняются; релиз ещё не выпущен."
HISTORICAL_SNAPSHOT_DATE = "2026-12-30"
FIXTURE_AS_OF_COMMIT = "a" * 40
FIXTURE_TAG_OID = "b" * 40
FIXTURE_TARGET_COMMIT = "c" * 40
FIXTURE_HISTORICAL_TAG_OID = "d" * 40
FIXTURE_HISTORICAL_DRAFT_ID = "40000000001"
FIXTURE_DRAFT_ID = "50000000001"
FIXTURE_WORKFLOW_RUN_ID = "50000000002"
RELEASE_STATE_DOCS = ("PLAN.md", "WORK.md", "ACCEPTANCE-EVIDENCE.md")
MAX_METADATA_BYTES = 1024 * 1024
OVERSIZE_BYTES = 2 * 1024 * 1024
EIGHT_MIB_BYTES = 8 * 1024 * 1024


def write_outside(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def symlink_replacing(path: Path, outside: Path) -> None:
    shutil.move(str(path), str(outside))
    path.symlink_to(outside)


def write_version_files(root: Path, version: str) -> None:
    def put(relative: str, text: str) -> None:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    put("harness/pyproject.toml", f'[project]\nname = "sqwidix"\nversion = "{version}"\n')
    put("harness/src/harness/__init__.py", f'__version__ = "{version}"\n')
    put("harness-remote/pyproject.toml", f'[project]\nname = "sqwidix-remote"\nversion = "{version}"\n')
    put("harness-remote/src/harness_remote/__init__.py", f'__version__ = "{version}"\n')
    put("harness-app/package.json", json.dumps({"name": "sqwidix-desktop", "version": version}) + "\n")


def write_fixture(
    root: Path,
    *,
    internal: str = "0.1.52",
    tag: str = "v0.1.5.2",
    status: str = "in_progress",
    detail: str = IN_PROGRESS_DETAIL,
    docs_files: tuple[str, ...] = ("PLAN.md", "WORK.md", "ACCEPTANCE-EVIDENCE.md", "USER-GUIDE.md"),
) -> None:
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(GUARD, root / "scripts" / "check-release")
    write_version_files(root, internal)

    (root / "CHANGELOG.md").write_text(
        "# Changelog Sqwidix\n\n"
        f"## {tag}\n\n"
        f"Внутренняя версия `{internal}`.\n\n"
        "- **W1 — fixture release:** guard fixture content.\n",
        encoding="utf-8",
    )

    version_dir = root / "docs" / f"sqwidix-{tag}"
    version_dir.mkdir(parents=True, exist_ok=True)
    for name in docs_files:
        (version_dir / name).write_text(
            f"# {tag} {name}\n\nNon-empty fixture document.\n", encoding="utf-8"
        )

    version = tag.removeprefix("v")
    (root / "docs" / "PLAN-QUEUE.md").write_text(
        "# PLAN-QUEUE — очередь версий Sqwidix\n\n"
        "| # | Версия | План | Статус | Вход-критерий | Что внутри |\n"
        "|---|---|---|---|---|---|\n"
        f"| 20 | {version} | `docs/sqwidix-{tag}/PLAN.md` | {status} | 19 закрыта | {detail} |\n",
        encoding="utf-8",
    )
    (root / "docs" / "README.md").write_text(
        "# Документация Sqwidix — индекс\n\n"
        "| Версия | Папка | Внутр. версия | Статус | Главный документ |\n"
        "|---|---|---|---|---|\n"
        f"| `{version}` | `sqwidix-{tag}/` | `{internal}` | {status} | "
        f"[sqwidix-{tag}/PLAN.md](./sqwidix-{tag}/PLAN.md) |\n",
        encoding="utf-8",
    )


def write_baseline_fixture(root: Path) -> None:
    write_fixture(
        root,
        internal="0.1.51",
        tag="v0.1.5.1",
        status="done",
        detail=BASE_DONE_DETAIL,
    )


def run_guard(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run_guard_script(root / "scripts" / "check-release", *args)


def run_guard_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    if not script.is_file():
        raise AssertionError(f"guard script missing in fixture: {script}")
    return subprocess.run(
        [sys.executable, "-I", "-B", str(script), *args],
        cwd=script.parent.parent,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def combined(result: subprocess.CompletedProcess[str]) -> str:
    return f"{result.stdout}\n{result.stderr}"


def set_queue_status(root: Path, status: str, detail: str) -> None:
    path = root / "docs" / "PLAN-QUEUE.md"
    lines = path.read_text(encoding="utf-8").splitlines()
    version = "0.1.5.2" if "0.1.5.2" in path.read_text(encoding="utf-8") else "0.1.5.1"
    path.write_text(
        "\n".join(
            (
                f"| 20 | {version} | `docs/sqwidix-v{version}/PLAN.md` | {status} | "
                f"19 закрыта | {detail} |"
                if line.startswith("| 20 |")
                else line
            )
            for line in lines
        )
        + "\n",
        encoding="utf-8",
    )


def set_readme_row(root: Path, *, status: str | None = None, internal: str | None = None, folder: str | None = None) -> None:
    path = root / "docs" / "README.md"
    lines = path.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    for line in lines:
        if line.startswith("| `0.1.5."):
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            cells[1] = f"`{folder}`" if folder is not None else cells[1]
            cells[2] = f"`{internal}`" if internal is not None else cells[2]
            cells[3] = status if status is not None else cells[3]
            out.append("| " + " | ".join(cells) + " |")
        else:
            out.append(line)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def release_doc_path(root: Path, name: str, tag: str = "v0.1.5.2") -> Path:
    return root / "docs" / f"sqwidix-{tag}" / name


def write_release_doc(
    root: Path, name: str, text: str, *, tag: str = "v0.1.5.2"
) -> Path:
    path = release_doc_path(root, name, tag)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_release_doc_bytes(
    root: Path, name: str, data: bytes, *, tag: str = "v0.1.5.2"
) -> Path:
    path = release_doc_path(root, name, tag)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def append_release_doc(
    root: Path, name: str, addition: str, *, tag: str = "v0.1.5.2"
) -> Path:
    path = release_doc_path(root, name, tag)
    existing = path.read_text(encoding="utf-8").rstrip("\n")
    return write_release_doc(root, name, existing + "\n\n" + addition.strip("\n") + "\n", tag=tag)


def release_state_marker(data: dict[str, object]) -> str:
    return (
        "<!-- sqwidix-release-doc-state:v1\n"
        + json.dumps(data, ensure_ascii=False)
        + "\n-->\n"
    )


def release_doc_state(
    version: str = "0.1.5.2",
    *,
    receipt_state: str = "not-yet-recorded",
) -> dict[str, object]:
    data: dict[str, object] = {
        "schema": "sqwidix-release-doc-state.v1",
        "kind": "pre-tag-snapshot",
        "version": version,
        "snapshot": {
            "as_of_commit": FIXTURE_AS_OF_COMMIT,
            "recorded_at": HISTORICAL_SNAPSHOT_DATE,
            "tag_at_snapshot": "not-created",
            "draft_at_snapshot": "not-created",
        },
        "historical_record": {
            "tag_oid": FIXTURE_HISTORICAL_TAG_OID,
            "main_commit": FIXTURE_AS_OF_COMMIT,
            "draft_id": FIXTURE_HISTORICAL_DRAFT_ID,
            "status": "historical-record-only-not-verified",
        },
        "replacement": {
            "status": "planned-conditional",
            "condition": "fixture repaired main + fixture full gate + fixture owner action",
        },
        "post_verification_receipt": {"state": "not-yet-recorded"},
    }
    if receipt_state == "recorded":
        data["replacement"] = {
            "status": "completed",
            "condition": "fixture-only recorded receipt for accepted replacement",
        }
        data["post_verification_receipt"] = {
            "state": "recorded",
            "verified_at": HISTORICAL_SNAPSHOT_DATE,
            "tag_oid": FIXTURE_TAG_OID,
            "target_commit": FIXTURE_TARGET_COMMIT,
            "draft_id": FIXTURE_DRAFT_ID,
            "workflow_run_id": FIXTURE_WORKFLOW_RUN_ID,
            "is_draft": True,
            "asset_count": 8,
            "sha256sum": "fixture sha256sum --check --strict 4/4 OK",
            "cosign_verify_blob": "fixture cosign verify-blob Verified OK",
            "docs_cmp_tag": True,
        }
    return data


def write_state_doc(
    root: Path,
    name: str,
    data: dict[str, object],
    *,
    tag: str = "v0.1.5.2",
    body: str | None = None,
) -> Path:
    if body is None:
        body = (
            f"# Sqwidix {tag} {name}\n\n"
            "Dated fixture release document; historical wording is fixture-only.\n"
        )
    return write_release_doc(
        root, name, release_state_marker(data) + "\n" + body, tag=tag
    )


def install_release_doc_state(
    root: Path,
    data: dict[str, object],
    *,
    docs: tuple[str, ...] = RELEASE_STATE_DOCS,
    tag: str = "v0.1.5.2",
    bodies: dict[str, str] | None = None,
) -> None:
    for name in docs:
        write_state_doc(
            root,
            name,
            data,
            tag=tag,
            body=(bodies or {}).get(name),
        )


def evergreen_user_guide(tag: str = "v0.1.5.2") -> str:
    version = tag.removeprefix("v")
    return (
        f"# Sqwidix {tag} — руководство пользователя (`USER-GUIDE.md`)\n\n"
        f"Целевая внутренняя версия: `{version}`.\n\n"
        "## Установка и проверка\n\n"
        "- Linux `.deb` для архитектур `x64` и `arm64`; установка и provenance.\n"
        "- Проверка вложений: `sha256sum --check --strict` и `cosign verify-blob`.\n"
        "- Draft Release и вложения ищутся через release discovery; публикация — отдельно.\n"
    )


class CheckReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        if not GUARD.is_file():
            raise AssertionError(f"scripts/check-release is missing: {GUARD}")
        self._tmp = TemporaryDirectory(prefix="sqwidix-release-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name) / "base"
        write_fixture(self.base)

    def clone(self, name: str) -> Path:
        target = Path(self._tmp.name) / name
        shutil.copytree(self.base, target)
        return target

    def baseline_clone(self, name: str) -> Path:
        target = self.clone(name)
        shutil.rmtree(target)
        write_baseline_fixture(target)
        return target

    def assert_contract_failure(self, result: subprocess.CompletedProcess[str], *needles: str) -> None:
        self.assertEqual(result.returncode, 1, result)
        self.assertNotIn("Traceback", combined(result))
        self.assertIn("FAIL:", result.stderr)
        for needle in needles:
            self.assertIn(needle, combined(result))

    def assert_cli_error(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 2, result)
        self.assertNotIn("Traceback", combined(result))
        text = combined(result)
        self.assertTrue("ERROR:" in text or "Usage:" in text, text)

    def assert_passed(self, result: subprocess.CompletedProcess[str], tag: str, internal: str) -> None:
        self.assertEqual(result.returncode, 0, result)
        self.assertNotIn("Traceback", combined(result))
        self.assertNotIn("FAIL:", result.stderr)
        self.assertIn(
            f"OK: release contract verified for {tag} (internal {internal}); "
            "local metadata only, no publication claim.",
            result.stdout,
        )

    def test_help_lists_usage_and_options(self) -> None:
        result = run_guard(self.base, "--help")
        self.assertEqual(result.returncode, 0, result)
        self.assertNotIn("Traceback", combined(result))
        self.assertIn("Usage", result.stdout)
        self.assertIn("--tag", result.stdout)
        self.assertIn("--next", result.stdout)

    def test_help_documents_metadata_limit_and_symlink_policy(self) -> None:
        result = run_guard(self.base, "--help")
        self.assertEqual(result.returncode, 0, result)
        help_text = result.stdout
        self.assertIn(str(MAX_METADATA_BYTES), help_text)
        self.assertIn("1 MiB", help_text)
        lowered = help_text.lower()
        self.assertIn("symlink", lowered)
        self.assertTrue("lstat" in lowered or "no-follow" in lowered, help_text)

    def test_default_passes_current_target_fixture(self) -> None:
        result = run_guard(self.base)
        self.assert_passed(result, "v0.1.5.2", "0.1.52")
        for line in (
            "OK: version manifests agree: 0.1.52 (target tag v0.1.5.2)",
            "OK: CHANGELOG top heading v0.1.5.2 matches internal version 0.1.52",
            "OK: release docs complete for v0.1.5.2: PLAN.md, WORK.md, ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md",
            "OK: PLAN-QUEUE row 0.1.5.2 status in_progress (prepared release)",
            "OK: docs/README row 0.1.5.2 status in_progress, internal 0.1.52",
        ):
            self.assertIn(line, result.stdout)

    def test_default_passes_released_baseline_fixture(self) -> None:
        root = self.baseline_clone("baseline_default")
        result = run_guard(root)
        self.assert_passed(result, "v0.1.5.1", "0.1.51")
        for line in (
            "OK: version manifests agree: 0.1.51 (target tag v0.1.5.1)",
            "OK: CHANGELOG top heading v0.1.5.1 matches internal version 0.1.51",
            "OK: release docs complete for v0.1.5.1: PLAN.md, WORK.md, ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md",
            "OK: PLAN-QUEUE row 0.1.5.1 status done with tag+Draft evidence",
            "OK: docs/README row 0.1.5.1 status done, internal 0.1.51",
        ):
            self.assertIn(line, result.stdout)

    def test_tag_v0_1_5_2_passes_consistent_fixture(self) -> None:
        for args in (("--tag", "v0.1.5.2"), ("--tag=v0.1.5.2",)):
            with self.subTest(args=args):
                result = run_guard(self.base, *args)
                self.assert_passed(result, "v0.1.5.2", "0.1.52")

    def test_tag_v0_1_5_1_passes_released_baseline_fixture(self) -> None:
        root = self.baseline_clone("baseline_tag")
        result = run_guard(root, "--tag", "v0.1.5.1")
        self.assert_passed(result, "v0.1.5.1", "0.1.51")

    def test_next_reports_absent_next_version_from_baseline(self) -> None:
        root = self.baseline_clone("next_baseline")
        result = run_guard(root, "--next")
        self.assertEqual(result.returncode, 0, result)
        self.assertNotIn("Traceback", combined(result))
        self.assertIn("NEXT: v0.1.5.2 (internal 0.1.52) is absent; ready to prepare.", result.stdout)

    def test_next_reports_absent_next_version_from_target_fixture(self) -> None:
        result = run_guard(self.base, "--next")
        self.assertEqual(result.returncode, 0, result)
        self.assertNotIn("Traceback", combined(result))
        self.assertIn("NEXT: v0.1.5.3 (internal 0.1.53) is absent; ready to prepare.", result.stdout)

    def test_next_fails_when_next_artifact_already_exists(self) -> None:
        root = self.baseline_clone("next_present")
        extra = root / "docs" / "sqwidix-v0.1.5.2" / "PLAN.md"
        extra.parent.mkdir(parents=True)
        extra.write_text("# next already exists\n", encoding="utf-8")
        result = run_guard(root, "--next")
        self.assert_contract_failure(result, "v0.1.5.2")

    def test_next_fails_when_next_changelog_heading_present(self) -> None:
        appended_section = (
            "\n## v0.1.5.2\n\n"
            "Внутренняя версия `0.1.52`.\n\n"
            "- **W1 — next release entry:** heading already exists.\n"
        )
        cases = {
            "appended_section_with_body": appended_section,
            "appended_bare_heading": "\n## v0.1.5.2\n",
        }
        for label, addition in cases.items():
            with self.subTest(case=label):
                root = self.baseline_clone("next_heading_" + label)
                changelog = root / "CHANGELOG.md"
                text = changelog.read_text(encoding="utf-8").rstrip("\n") + "\n" + addition
                changelog.write_text(text, encoding="utf-8")
                result = run_guard(root, "--next")
                self.assert_contract_failure(result, "CHANGELOG.md", "v0.1.5.2", "heading")

    def test_next_fails_when_next_heading_is_lower_in_multiline_changelog(self) -> None:
        root = self.baseline_clone("next_heading_lower_in_body")
        changelog = root / "CHANGELOG.md"
        text = changelog.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Changelog Sqwidix\n\n## v0.1.5.1\n"), text)
        marker = "- **W1 — fixture release:** guard fixture content."
        self.assertIn(marker, text)
        replacement = (
            marker
            + "\n\n## v0.1.5.2\n\nВнутренняя версия `0.1.52`.\n\n"
            + "- **W1 — next release entry:** lower in body away from top.\n"
        )
        changelog.write_text(text.replace(marker, replacement, 1), encoding="utf-8")
        updated = changelog.read_text(encoding="utf-8")
        self.assertLess(updated.index("## v0.1.5.1"), updated.index("## v0.1.5.2"))
        result = run_guard(root, "--next")
        self.assert_contract_failure(result, "CHANGELOG.md", "v0.1.5.2", "heading")
        self.assertNotIn("NEXT:", result.stdout)

    def test_next_fails_when_next_queue_row_present(self) -> None:
        root = self.baseline_clone("next_queue_row")
        queue = root / "docs" / "PLAN-QUEUE.md"
        queue.write_text(
            queue.read_text(encoding="utf-8").rstrip("\n")
            + "\n| 20 | 0.1.5.2 | `docs/sqwidix-v0.1.5.2/PLAN.md` | in_progress | 19 закрыта | W1 идёт. |\n",
            encoding="utf-8",
        )
        result = run_guard(root, "--next")
        self.assert_contract_failure(result, "docs/PLAN-QUEUE.md", "0.1.5.2")

    def test_next_fails_when_next_readme_row_present(self) -> None:
        root = self.baseline_clone("next_readme_row")
        readme = root / "docs" / "README.md"
        readme.write_text(
            readme.read_text(encoding="utf-8").rstrip("\n")
            + "\n| `0.1.5.2` | `sqwidix-v0.1.5.2/` | `0.1.52` | in_progress | "
            "[sqwidix-v0.1.5.2/PLAN.md](./sqwidix-v0.1.5.2/PLAN.md) |\n",
            encoding="utf-8",
        )
        result = run_guard(root, "--next")
        self.assert_contract_failure(result, "docs/README.md", "0.1.5.2")

    def test_each_single_version_literal_drift_fails(self) -> None:
        drift = {
            "harness/pyproject.toml": ('version = "0.1.52"', 'version = "0.1.53"'),
            "harness/src/harness/__init__.py": ('__version__ = "0.1.52"', '__version__ = "0.1.53"'),
            "harness-remote/pyproject.toml": ('version = "0.1.52"', 'version = "0.1.53"'),
            "harness-remote/src/harness_remote/__init__.py": (
                '__version__ = "0.1.52"',
                '__version__ = "0.1.53"',
            ),
            "harness-app/package.json": ('"version": "0.1.52"', '"version": "0.1.53"'),
        }
        for relative, (old, new) in drift.items():
            with self.subTest(relative=relative):
                root = self.clone("drift_" + relative.replace("/", "_"))
                path = root / relative
                path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
                result = run_guard(root)
                self.assert_contract_failure(result, "0.1.53")

    def test_malformed_or_path_like_tags_rejected_without_traceback(self) -> None:
        bad_tags = (
            "v0.1.5.x",
            "v0.2.0",
            "0.1.5.2",
            "../../etc/passwd",
            "/etc/passwd",
            "v0.1.5.2/../../etc/passwd",
            "v1.2.3.4",
            "v0.1.5.02",
            "v0.1.5.1000",
            "v0.1.5.2\n",
            "v0.1.5.2 extra",
            "x" * 300,
            "",
        )
        for tag in bad_tags:
            with self.subTest(tag=repr(tag[:40])):
                result = run_guard(self.base, "--tag", tag)
                self.assert_cli_error(result)

    def test_bad_cli_combinations_exit_2(self) -> None:
        for args in (
            ("--tag", "v0.1.5.2", "--next"),
            ("--next", "--tag", "v0.1.5.2"),
            ("--bogus",),
            ("--tag",),
            ("--tag", "v0.1.5.2", "extra"),
            ("--next", "extra"),
            ("--next", "--next"),
            ("-h", "extra"),
        ):
            with self.subTest(args=args):
                result = run_guard(self.base, *args)
                self.assert_cli_error(result)

    def test_valid_boundary_tags_reach_contract_check(self) -> None:
        for tag in ("v0.1.5.0", "v0.1.5.999"):
            with self.subTest(tag=tag):
                result = run_guard(self.base, "--tag", tag)
                self.assert_contract_failure(result)

    def test_tag_and_internal_version_mismatch_fails(self) -> None:
        result = run_guard(self.base, "--tag", "v0.1.5.1")
        self.assert_contract_failure(result, "0.1.51")
        result = run_guard(self.base, "--tag", "v0.1.5.3")
        self.assert_contract_failure(result, "0.1.53")
        baseline = self.baseline_clone("tag_baseline_mismatch")
        result = run_guard(baseline, "--tag", "v0.1.5.2")
        self.assert_contract_failure(result, "0.1.52")

    def test_changelog_top_heading_mismatch_fails(self) -> None:
        root = self.clone("changelog_heading")
        path = root / "CHANGELOG.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace("## v0.1.5.2", "## v0.1.5.1", 1),
            encoding="utf-8",
        )
        result = run_guard(root)
        self.assert_contract_failure(result, "CHANGELOG.md")

    def test_changelog_top_internal_version_mismatch_fails(self) -> None:
        root = self.clone("changelog_internal")
        path = root / "CHANGELOG.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "Внутренняя версия `0.1.52`.", "Внутренняя версия `0.1.51`.", 1
            ),
            encoding="utf-8",
        )
        result = run_guard(root)
        self.assert_contract_failure(result, "CHANGELOG.md")

    def test_changelog_missing_internal_version_line_fails(self) -> None:
        root = self.clone("changelog_no_internal")
        path = root / "CHANGELOG.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "Внутренняя версия `0.1.52`.", "Внутренняя версия отсутствует.", 1
            ),
            encoding="utf-8",
        )
        result = run_guard(root)
        self.assert_contract_failure(result, "CHANGELOG.md")

    def test_missing_or_empty_required_release_docs_fail(self) -> None:
        for name in ("PLAN.md", "WORK.md", "ACCEPTANCE-EVIDENCE.md", "USER-GUIDE.md"):
            with self.subTest(missing=name):
                root = self.clone("missing_" + name.replace("-", "_"))
                (root / "docs" / "sqwidix-v0.1.5.2" / name).unlink()
                result = run_guard(root)
                self.assert_contract_failure(result, name)
            with self.subTest(empty=name):
                root = self.clone("empty_" + name.replace("-", "_"))
                (root / "docs" / "sqwidix-v0.1.5.2" / name).write_text("", encoding="utf-8")
                result = run_guard(root)
                self.assert_contract_failure(result, name)

    def test_missing_release_docs_directory_fails(self) -> None:
        root = self.clone("missing_docs_dir")
        shutil.rmtree(root / "docs" / "sqwidix-v0.1.5.2")
        result = run_guard(root)
        self.assert_contract_failure(result, "sqwidix-v0.1.5.2")

    def test_missing_plan_queue_row_fails(self) -> None:
        root = self.clone("missing_queue_row")
        path = root / "docs" / "PLAN-QUEUE.md"
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if not line.startswith("| 20 |")]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = run_guard(root)
        self.assert_contract_failure(result, "PLAN-QUEUE")

    def test_missing_readme_row_fails(self) -> None:
        root = self.clone("missing_readme_row")
        path = root / "docs" / "README.md"
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if not line.startswith("| `0.1.5.")]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = run_guard(root)
        self.assert_contract_failure(result, "README")

    def test_waiting_target_status_is_stale_fails(self) -> None:
        root = self.clone("waiting_target")
        set_queue_status(root, "waiting", "ожидает старта.")
        set_readme_row(root, status="waiting")
        result = run_guard(root)
        self.assert_contract_failure(result, "PLAN-QUEUE")

    def test_readme_waiting_while_plan_queue_done_fails(self) -> None:
        root = self.baseline_clone("readme_waiting_queue_done")
        set_readme_row(root, status="waiting")
        result = run_guard(root)
        self.assert_contract_failure(result, "README")
        self.assertIn("OK: PLAN-QUEUE row 0.1.5.1 status done with tag+Draft evidence", result.stdout)

    def test_readme_done_while_plan_queue_in_progress_fails(self) -> None:
        root = self.clone("readme_done_queue_in_progress")
        set_readme_row(root, status="done")
        result = run_guard(root)
        self.assert_contract_failure(result, "README")
        self.assertIn("OK: PLAN-QUEUE row 0.1.5.2 status in_progress (prepared release)", result.stdout)

    def test_readme_internal_version_mismatch_fails(self) -> None:
        root = self.clone("readme_internal_mismatch")
        set_readme_row(root, internal="0.1.51")
        result = run_guard(root)
        self.assert_contract_failure(result, "README")

    def test_readme_folder_mismatch_fails(self) -> None:
        root = self.clone("readme_folder_mismatch")
        set_readme_row(root, folder="sqwidix-v0.1.5.1/")
        result = run_guard(root)
        self.assert_contract_failure(result, "README")

    def test_done_row_without_required_machine_evidence_fails(self) -> None:
        root = self.clone("done_no_evidence")
        set_queue_status(root, "done", "W1–W6 выполнены.")
        set_readme_row(root, status="done")
        result = run_guard(root)
        self.assert_contract_failure(result, "PLAN-QUEUE")

    def test_done_row_with_tag_but_missing_draft_token_fails(self) -> None:
        root = self.clone("done_missing_draft")
        set_queue_status(root, "done", "гейт run `50647869763` **5/5 success**; тег `v0.1.5.2`.")
        set_readme_row(root, status="done")
        result = run_guard(root)
        self.assert_contract_failure(result, "PLAN-QUEUE")

    def test_done_row_with_pending_wording_fails(self) -> None:
        root = self.clone("done_pending_wording")
        set_queue_status(root, "done", "тег `v0.1.5.2`; Draft Release не проверен.")
        set_readme_row(root, status="done")
        result = run_guard(root)
        self.assert_contract_failure(result, "PLAN-QUEUE")

    def test_done_row_with_contradictory_publication_claim_fails(self) -> None:
        root = self.clone("done_publication_claim")
        set_queue_status(root, "done", "опубликовано в main без доказательств.")
        set_readme_row(root, status="done")
        result = run_guard(root)
        self.assert_contract_failure(result, "PLAN-QUEUE")

    def test_done_row_with_valid_tag_and_draft_evidence_passes(self) -> None:
        root = self.clone("done_valid")
        set_queue_status(root, "done", TARGET_DONE_DETAIL)
        set_readme_row(root, status="done")
        result = run_guard(root)
        self.assert_passed(result, "v0.1.5.2", "0.1.52")
        self.assertIn("OK: PLAN-QUEUE row 0.1.5.2 status done with tag+Draft evidence", result.stdout)

    def test_help_documents_release_doc_state_and_stale_guide_checks(self) -> None:
        result = run_guard(self.base, "--help")
        self.assertEqual(result.returncode, 0, result)
        self.assertNotIn("Traceback", combined(result))
        for needle in (
            "sqwidix-release-doc-state:v1",
            "USER-GUIDE.md is current-guide copy",
            "stale lifecycle claims",
            "Historical docs",
            "outside the target release are not scanned.",
        ):
            self.assertIn(needle, result.stdout)

    def test_pre_tag_release_doc_snapshot_with_historical_record_is_accepted(self) -> None:
        root = self.clone("pre_tag_release_state_ok")
        historical_body = (
            "## Исторический снимок до тега (2026-12-30; не текущее состояние)\n\n"
            "Статус на момент снимка: `in_progress`; тег и Draft не создавались; "
            "Артефакты не существуют; Draft Release не проверен.\n"
        )
        install_release_doc_state(
            root,
            release_doc_state(),
            bodies={
                name: f"# sqwidix v0.1.5.2 {name}\n\n{historical_body}"
                for name in RELEASE_STATE_DOCS
            },
        )
        write_release_doc(
            root,
            "USER-GUIDE.md",
            "# Historical v0.1.5.1 guide\n\n"
            "Статус: `in_progress`; тег и Draft не создавались; Артефакты не существуют.\n",
            tag="v0.1.5.1",
        )
        for args in ((), ("--tag", "v0.1.5.2"), ("--tag=v0.1.5.2",)):
            with self.subTest(args=args):
                result = run_guard(root, *args)
                self.assert_passed(result, "v0.1.5.2", "0.1.52")
                self.assertIn(
                    "OK: USER-GUIDE has no stale lifecycle claims for v0.1.5.2",
                    result.stdout,
                )
                self.assertIn(
                    "OK: release-doc state verified for v0.1.5.2: pre-tag-snapshot "
                    f"as of {FIXTURE_AS_OF_COMMIT[:12]}, "
                    "post_verification_receipt not-yet-recorded",
                    result.stdout,
                )

    def test_post_verification_receipt_recorded_on_main_is_accepted(self) -> None:
        for label, args in (("default", ()), ("tag", ("--tag", "v0.1.5.2"))):
            with self.subTest(mode=label):
                root = self.clone("post_verification_receipt_" + label)
                set_queue_status(root, "done", TARGET_DONE_DETAIL)
                set_readme_row(root, status="done")
                write_release_doc(root, "USER-GUIDE.md", evergreen_user_guide())
                install_release_doc_state(
                    root,
                    release_doc_state(receipt_state="recorded"),
                    bodies={
                        name: (
                            f"# sqwidix v0.1.5.2 {name}\n\n"
                            "Recorded fixture post-verification receipt on main.\n"
                        )
                        for name in RELEASE_STATE_DOCS
                    },
                )
                result = run_guard(root, *args)
                self.assert_passed(result, "v0.1.5.2", "0.1.52")
                self.assertIn(
                    "OK: USER-GUIDE has no stale lifecycle claims for v0.1.5.2",
                    result.stdout,
                )
                self.assertIn(
                    "OK: release-doc state verified for v0.1.5.2: pre-tag-snapshot "
                    f"as of {FIXTURE_AS_OF_COMMIT[:12]}, "
                    "post_verification_receipt recorded",
                    result.stdout,
                )

    def test_current_user_guide_stale_lifecycle_claims_are_rejected(self) -> None:
        stale_claims = (
            (
                "in_progress_current_status",
                "in_progress",
                "Статус: release candidate, `in_progress` до финального гейта.",
            ),
            (
                "tag_and_draft_not_created",
                "tag/Draft not-created",
                "Статус: тег и Draft не создавались.",
            ),
            (
                "tag_not_verified",
                "tag/Draft not-verified",
                "Аннотированный тег не выполнен; вложения не подтверждены.",
            ),
            (
                "draft_not_verified",
                "tag/Draft not-verified",
                "Draft Release не проверен.",
            ),
            (
                "artifacts_and_pending_tag_draft",
                "tag/Draft not-verified",
                "Артефакты не существуют; тег и Draft не проверены.",
            ),
            (
                "english_not_created",
                "tag/Draft not-created",
                "Tag not created; Draft not verified.",
            ),
        )
        rel = "docs/sqwidix-v0.1.5.2/USER-GUIDE.md"
        for args in ((), ("--tag", "v0.1.5.2")):
            for label, expected_label, claim in stale_claims:
                with self.subTest(args=args, claim=label):
                    root = self.clone(
                        "stale_current_guide_" + label + ("_tag" if args else "")
                    )
                    write_release_doc(
                        root,
                        "USER-GUIDE.md",
                        "# Sqwidix v0.1.5.2 — руководство пользователя (`USER-GUIDE.md`)\n\n"
                        "Целевая внутренняя версия: `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`).\n"
                        f"{claim}\n",
                    )
                    result = run_guard(root, *args)
                    self.assert_contract_failure(
                        result,
                        rel,
                        f"stale lifecycle claim ({expected_label})",
                        "keep dated pre-tag snapshot state in PLAN/WORK/ACCEPTANCE-EVIDENCE",
                    )
                    self.assertNotIn(
                        "OK: USER-GUIDE has no stale lifecycle claims", result.stdout
                    )

    def test_historical_labeled_lifecycle_wording_is_not_globally_banned(self) -> None:
        root = self.clone("historical_labeled_wording_allowed")
        historical_body = (
            "## Исторический снимок до тега (2026-12-30; не текущее состояние)\n\n"
            "Исторический статус: `in_progress`; тег и Draft не создавались; "
            "Артефакты не существуют; Draft Release не проверен.\n"
        )
        install_release_doc_state(
            root,
            release_doc_state(),
            bodies={
                name: f"# sqwidix v0.1.5.2 {name}\n\n{historical_body}"
                for name in RELEASE_STATE_DOCS
            },
        )
        write_release_doc(
            root,
            "USER-GUIDE.md",
            evergreen_user_guide() + "\nИдентификатор поля: `sync_in_progress_flag`.\n",
        )
        for historical_tag in ("v0.1.5.0", "v0.1.5.1"):
            write_release_doc(
                root,
                "USER-GUIDE.md",
                f"# Historical {historical_tag} guide\n\n{historical_body}",
                tag=historical_tag,
            )
        result = run_guard(root)
        self.assert_passed(result, "v0.1.5.2", "0.1.52")
        self.assertIn(
            "OK: USER-GUIDE has no stale lifecycle claims for v0.1.5.2", result.stdout
        )

    def test_release_checks_follow_current_target_tag_context(self) -> None:
        root = self.baseline_clone("target_context_baseline_ok")
        write_release_doc(
            root, "USER-GUIDE.md", evergreen_user_guide("v0.1.5.1"), tag="v0.1.5.1"
        )
        install_release_doc_state(
            root,
            release_doc_state("0.1.5.1", receipt_state="recorded"),
            tag="v0.1.5.1",
        )
        for args in ((), ("--tag", "v0.1.5.1")):
            with self.subTest(args=args):
                result = run_guard(root, *args)
                self.assert_passed(result, "v0.1.5.1", "0.1.51")
                self.assertIn(
                    "OK: USER-GUIDE has no stale lifecycle claims for v0.1.5.1",
                    result.stdout,
                )
                self.assertIn(
                    "OK: release-doc state verified for v0.1.5.1: pre-tag-snapshot "
                    f"as of {FIXTURE_AS_OF_COMMIT[:12]}, "
                    "post_verification_receipt recorded",
                    result.stdout,
                )

        stale_root = self.baseline_clone("target_context_baseline_stale")
        write_release_doc(
            stale_root,
            "USER-GUIDE.md",
            "# Sqwidix v0.1.5.1 — руководство пользователя (`USER-GUIDE.md`)\n\n"
            "Целевая внутренняя версия: `0.1.51` (тег `v0.1.5.1` ↔ `0.1.51`).\n"
            "Статус: `in_progress`; тег и Draft не создавались.\n",
            tag="v0.1.5.1",
        )
        for args in ((), ("--tag", "v0.1.5.1")):
            with self.subTest(stale_args=args):
                result = run_guard(stale_root, *args)
                self.assert_contract_failure(
                    result,
                    "docs/sqwidix-v0.1.5.1/USER-GUIDE.md",
                    "stale lifecycle claim (in_progress)",
                )

        wrong_version_root = self.baseline_clone("target_context_baseline_bad_version")
        write_release_doc(
            wrong_version_root,
            "USER-GUIDE.md",
            evergreen_user_guide("v0.1.5.1"),
            tag="v0.1.5.1",
        )
        install_release_doc_state(
            wrong_version_root,
            release_doc_state("0.1.5.2"),
            tag="v0.1.5.1",
        )
        result = run_guard(wrong_version_root)
        self.assert_contract_failure(
            result,
            "docs/sqwidix-v0.1.5.1/PLAN.md",
            "release-doc state version '0.1.5.2' != target '0.1.5.1'",
        )

    def test_release_doc_state_markers_require_identical_valid_blocks(self) -> None:
        with self.subTest(case="missing_in_work"):
            root = self.clone("state_missing_work")
            install_release_doc_state(
                root,
                release_doc_state(),
                docs=("PLAN.md", "ACCEPTANCE-EVIDENCE.md"),
            )
            result = run_guard(root)
            self.assert_contract_failure(
                result,
                "docs/sqwidix-v0.1.5.2/WORK.md: missing release-doc state marker "
                "(sqwidix-release-doc-state:v1)",
                "PLAN.md, WORK.md, ACCEPTANCE-EVIDENCE.md must all declare "
                "identical snapshot-vs-receipt state",
            )

        with self.subTest(case="duplicate_marker"):
            root = self.clone("state_duplicate_marker")
            data = release_doc_state()
            write_state_doc(root, "WORK.md", data)
            write_state_doc(root, "ACCEPTANCE-EVIDENCE.md", data)
            write_release_doc(
                root,
                "PLAN.md",
                release_state_marker(data)
                + "\n"
                + release_state_marker(data)
                + "\n# sqwidix v0.1.5.2 PLAN.md\n",
            )
            result = run_guard(root)
            self.assert_contract_failure(
                result,
                "docs/sqwidix-v0.1.5.2/PLAN.md: duplicate release-doc state marker "
                "(found 2, expected exactly one)",
            )

        with self.subTest(case="invalid_json"):
            root = self.clone("state_invalid_json")
            data = release_doc_state()
            write_state_doc(root, "WORK.md", data)
            write_state_doc(root, "ACCEPTANCE-EVIDENCE.md", data)
            write_release_doc(
                root,
                "PLAN.md",
                "<!-- sqwidix-release-doc-state:v1\n{not valid json\n-->\n\n"
                "# sqwidix v0.1.5.2 PLAN.md\n",
            )
            result = run_guard(root)
            self.assert_contract_failure(
                result,
                "docs/sqwidix-v0.1.5.2/PLAN.md: invalid release-doc state marker JSON",
            )

        with self.subTest(case="not_json_object"):
            root = self.clone("state_not_object")
            data = release_doc_state()
            write_state_doc(root, "WORK.md", data)
            write_state_doc(root, "ACCEPTANCE-EVIDENCE.md", data)
            write_release_doc(
                root,
                "PLAN.md",
                "<!-- sqwidix-release-doc-state:v1\n[]\n-->\n\n"
                "# sqwidix v0.1.5.2 PLAN.md\n",
            )
            result = run_guard(root)
            self.assert_contract_failure(
                result,
                "docs/sqwidix-v0.1.5.2/PLAN.md: release-doc state marker must be a JSON object",
            )

        with self.subTest(case="differs_from_plan"):
            root = self.clone("state_differs")
            data = release_doc_state()
            install_release_doc_state(root, data)
            changed = copy.deepcopy(data)
            changed["replacement"]["condition"] = "different fixture condition"
            write_state_doc(root, "WORK.md", changed)
            result = run_guard(root)
            self.assert_contract_failure(
                result,
                "docs/sqwidix-v0.1.5.2/WORK.md: release-doc state marker differs "
                "from docs/sqwidix-v0.1.5.2/PLAN.md",
            )

    def test_release_doc_state_marker_validation_rejects_invalid_schema(self) -> None:
        cases: tuple[tuple[str, object, str], ...] = (
            (
                "wrong_schema",
                lambda data: data.__setitem__("schema", "wrong.v1"),
                "release-doc state schema must be 'sqwidix-release-doc-state.v1'",
            ),
            (
                "wrong_kind",
                lambda data: data.__setitem__("kind", "post-tag"),
                "release-doc state kind must be 'pre-tag-snapshot'",
            ),
            (
                "wrong_version",
                lambda data: data.__setitem__("version", "0.1.5.1"),
                "release-doc state version '0.1.5.1' != target '0.1.5.2'",
            ),
            (
                "bad_as_of_commit",
                lambda data: data["snapshot"].__setitem__("as_of_commit", "A" * 40),
                "snapshot.as_of_commit must be 40 lowercase hex",
            ),
            (
                "bad_recorded_at",
                lambda data: data["snapshot"].__setitem__("recorded_at", "2026/12/30"),
                "snapshot.recorded_at must be YYYY-MM-DD",
            ),
            (
                "tag_created_at_snapshot",
                lambda data: data["snapshot"].__setitem__("tag_at_snapshot", "created"),
                "snapshot.tag_at_snapshot must be 'not-created' for kind 'pre-tag-snapshot'",
            ),
            (
                "draft_created_at_snapshot",
                lambda data: data["snapshot"].__setitem__("draft_at_snapshot", "created"),
                "snapshot.draft_at_snapshot must be 'not-created' for kind 'pre-tag-snapshot'",
            ),
            (
                "bad_historical_status",
                lambda data: data["historical_record"].__setitem__("status", "verified"),
                "historical_record.status must be 'historical-record-only' or "
                "'historical-record-only-not-verified'",
            ),
            (
                "bad_historical_tag_oid",
                lambda data: data["historical_record"].__setitem__("tag_oid", "not-hex"),
                "historical_record.tag_oid must be null or 40 lowercase hex",
            ),
            (
                "bad_replacement_status",
                lambda data: data["replacement"].__setitem__("status", "cancelled"),
                "replacement.status must be 'planned-conditional' or 'completed'",
            ),
            (
                "empty_replacement_condition",
                lambda data: data["replacement"].__setitem__("condition", "  "),
                "replacement.condition must be a non-empty string",
            ),
            (
                "not_recorded_with_evidence",
                lambda data: data.__setitem__(
                    "post_verification_receipt",
                    {"state": "not-yet-recorded", "verified_at": HISTORICAL_SNAPSHOT_DATE},
                ),
                "post_verification_receipt with state 'not-yet-recorded' must not "
                "contain receipt evidence keys: verified_at",
            ),
            (
                "completed_without_recorded_receipt",
                lambda data: data["replacement"].__setitem__("status", "completed"),
                "replacement.status 'completed' requires post_verification_receipt.state 'recorded'",
            ),
            (
                "bad_receipt_state",
                lambda data: data.__setitem__(
                    "post_verification_receipt", {"state": "pending"}
                ),
                "post_verification_receipt.state must be 'not-yet-recorded' or 'recorded'",
            ),
        )
        for label, mutate, expected in cases:
            with self.subTest(case=label):
                root = self.clone("state_invalid_" + label)
                data = release_doc_state()
                mutate(data)
                install_release_doc_state(root, data)
                result = run_guard(root)
                self.assert_contract_failure(
                    result, "docs/sqwidix-v0.1.5.2/PLAN.md", expected
                )

    def test_recorded_post_verification_receipt_schema_is_validated(self) -> None:
        cases: tuple[tuple[str, object, str], ...] = (
            (
                "missing_verified_at",
                lambda data: data["post_verification_receipt"].pop("verified_at"),
                "post_verification_receipt.verified_at must be YYYY-MM-DD",
            ),
            (
                "uppercase_tag_oid",
                lambda data: data["post_verification_receipt"].__setitem__(
                    "tag_oid", "A" * 40
                ),
                "post_verification_receipt.tag_oid must be 40 lowercase hex",
            ),
            (
                "short_target_commit",
                lambda data: data["post_verification_receipt"].__setitem__(
                    "target_commit", "abc"
                ),
                "post_verification_receipt.target_commit must be 40 lowercase hex",
            ),
            (
                "non_digit_draft_id",
                lambda data: data["post_verification_receipt"].__setitem__(
                    "draft_id", "draft-1"
                ),
                "post_verification_receipt.draft_id must be digits",
            ),
            (
                "non_digit_workflow_run_id",
                lambda data: data["post_verification_receipt"].__setitem__(
                    "workflow_run_id", "run-1"
                ),
                "post_verification_receipt.workflow_run_id must be digits",
            ),
            (
                "not_a_draft",
                lambda data: data["post_verification_receipt"].__setitem__(
                    "is_draft", False
                ),
                "post_verification_receipt.is_draft must be true",
            ),
            (
                "zero_asset_count",
                lambda data: data["post_verification_receipt"].__setitem__(
                    "asset_count", 0
                ),
                "post_verification_receipt.asset_count must be a positive integer",
            ),
            (
                "empty_sha256sum",
                lambda data: data["post_verification_receipt"].__setitem__(
                    "sha256sum", ""
                ),
                "post_verification_receipt.sha256sum must be a non-empty string",
            ),
            (
                "empty_cosign_verify_blob",
                lambda data: data["post_verification_receipt"].__setitem__(
                    "cosign_verify_blob", "  "
                ),
                "post_verification_receipt.cosign_verify_blob must be a non-empty string",
            ),
            (
                "docs_not_matching_tag",
                lambda data: data["post_verification_receipt"].__setitem__(
                    "docs_cmp_tag", False
                ),
                "post_verification_receipt.docs_cmp_tag must be true",
            ),
        )
        for label, mutate, expected in cases:
            with self.subTest(case=label):
                root = self.clone("recorded_receipt_invalid_" + label)
                data = release_doc_state(receipt_state="recorded")
                mutate(data)
                install_release_doc_state(root, data)
                result = run_guard(root)
                self.assert_contract_failure(
                    result, "docs/sqwidix-v0.1.5.2/PLAN.md", expected
                )

    def test_release_doc_read_errors_fail_closed(self) -> None:
        rel_dir = "docs/sqwidix-v0.1.5.2"
        with self.subTest(case="invalid_utf8_user_guide"):
            root = self.clone("read_error_user_guide")
            install_release_doc_state(root, release_doc_state())
            write_release_doc(
                root, "USER-GUIDE.md", evergreen_user_guide(), tag="v0.1.5.2"
            )
            write_release_doc_bytes(
                root, "USER-GUIDE.md", b"\xff\xfe\x00invalid-utf8-user-guide\n"
            )
            result = run_guard(root)
            self.assert_contract_failure(
                result,
                f"{rel_dir}/USER-GUIDE.md",
                "could not read (UnicodeDecodeError)",
            )
            self.assertNotIn("OK: USER-GUIDE has no stale lifecycle claims", result.stdout)

        for name in RELEASE_STATE_DOCS:
            label = name.replace("-", "_").replace(".", "_")
            with self.subTest(case="invalid_utf8_marker_doc_" + label):
                root = self.clone("read_error_state_" + label)
                install_release_doc_state(root, release_doc_state())
                write_release_doc_bytes(
                    root,
                    name,
                    b"\xff\xfe\x00invalid-utf8-release-doc\n",
                )
                result = run_guard(root)
                self.assert_contract_failure(
                    result,
                    f"{rel_dir}/{name}",
                    "could not read (UnicodeDecodeError)",
                )
                self.assertNotIn(
                    "OK: release-doc state verified for v0.1.5.2", result.stdout
                )

        with self.subTest(case="invalid_utf8_all_state_docs"):
            root = self.clone("read_error_all_state_docs")
            for name in RELEASE_STATE_DOCS:
                write_release_doc_bytes(
                    root,
                    name,
                    b"\xff\xfe\x00invalid-utf8-release-doc\n",
                )
            result = run_guard(root)
            self.assert_contract_failure(
                result,
                f"{rel_dir}/PLAN.md",
                "could not read (UnicodeDecodeError)",
            )

    def test_release_doc_symlink_and_oversize_fail_closed(self) -> None:
        cases = {
            "symlink_user_guide": "USER-GUIDE.md",
            "symlink_plan_marker": "PLAN.md",
            "oversize_user_guide": "USER-GUIDE.md",
            "oversize_plan_marker": "PLAN.md",
        }
        for label, name in cases.items():
            with self.subTest(case=label):
                root = self.clone("read_error_" + label)
                install_release_doc_state(root, release_doc_state())
                path = release_doc_path(root, name)
                if label.startswith("symlink_"):
                    outside = write_outside(
                        self._tmp_path() / ("outside_" + label),
                        path.read_text(encoding="utf-8"),
                    )
                    path.unlink()
                    path.symlink_to(outside)
                    result = run_guard(root)
                    self.assert_symlink_failure(
                        result, f"docs/sqwidix-v0.1.5.2/{name}"
                    )
                else:
                    with path.open("a", encoding="utf-8") as handle:
                        handle.write("x" * OVERSIZE_BYTES + "\n")
                    result = run_guard(root)
                    self.assert_oversize_failure(
                        result, f"docs/sqwidix-v0.1.5.2/{name}"
                    )
                self.assertNotIn("OK: release contract verified for v0.1.5.2", result.stdout)

    def test_next_mode_keeps_ignoring_release_doc_checks(self) -> None:
        root = self.clone("next_ignores_release_doc_checks")
        write_release_doc(
            root,
            "USER-GUIDE.md",
            "# Sqwidix v0.1.5.2 — руководство\n\nСтатус: `in_progress`; тег и Draft не создавались.\n",
        )
        data = release_doc_state()
        write_state_doc(root, "WORK.md", data)
        write_state_doc(root, "ACCEPTANCE-EVIDENCE.md", data)
        write_release_doc(
            root,
            "PLAN.md",
            release_state_marker(data)
            + "\n"
            + release_state_marker(data)
            + "\n# sqwidix v0.1.5.2 PLAN.md\n",
        )
        result = run_guard(root, "--next")
        self.assertEqual(result.returncode, 0, result)
        self.assertNotIn("Traceback", combined(result))
        self.assertIn(
            "NEXT: v0.1.5.3 (internal 0.1.53) is absent; ready to prepare.",
            result.stdout,
        )

    def test_malformed_version_files_fail_cleanly(self) -> None:
        cases = (
            ("missing toml field", "harness/pyproject.toml", '[project]\nname = "sqwidix"\n'),
            ("invalid toml syntax", "harness/pyproject.toml", '[project\nversion = "0.1.52"\n'),
            ("missing python literal", "harness/src/harness/__init__.py", "# missing version\n"),
            ("invalid semver", "harness-remote/pyproject.toml", '[project]\nname = "sqwidix-remote"\nversion = "0.1.x"\n'),
            ("non-string python literal", "harness-remote/src/harness_remote/__init__.py", "__version__ = 52\n"),
            ("missing json field", "harness-app/package.json", '{"name": "sqwidix-desktop"}\n'),
            ("invalid json", "harness-app/package.json", '{"version": '),
            ("path-like version", "harness/src/harness/__init__.py", '__version__ = "../../../etc/passwd"\n'),
            ("huge version", "harness/src/harness/__init__.py", '__version__ = "' + "9" * 5000 + '"\n'),
        )
        for label, relative, content in cases:
            with self.subTest(case=label):
                root = self.clone("malformed_" + label.replace(" ", "_"))
                (root / relative).write_text(content, encoding="utf-8")
                result = run_guard(root)
                self.assert_contract_failure(result, Path(relative).name)

    def test_eval_like_version_literal_is_not_executed(self) -> None:
        root = self.clone("eval_literal")
        marker = root / "executed.marker"
        payload = f"__import__('os').system('touch {marker}')"
        path = root / "harness/src/harness/__init__.py"
        path.write_text(f'__version__ = "{payload}"\n', encoding="utf-8")
        result = run_guard(root)
        self.assert_contract_failure(result, "harness/src/harness/__init__.py")
        self.assertFalse(marker.exists(), "guard evaluated a version literal")

    def assert_symlink_failure(self, result: subprocess.CompletedProcess[str], *needles: str) -> None:
        self.assertEqual(result.returncode, 1, result)
        self.assertNotIn("Traceback", combined(result))
        self.assertIn("FAIL:", result.stderr)
        text = combined(result).lower()
        self.assertIn("symlink", text)
        for needle in needles:
            self.assertIn(needle.lower(), text)

    def assert_oversize_failure(self, result: subprocess.CompletedProcess[str], *needles: str) -> None:
        self.assertEqual(result.returncode, 1, result)
        self.assertNotIn("Traceback", combined(result))
        self.assertIn("FAIL:", result.stderr)
        text = combined(result).lower()
        self.assertIn("limit", text)
        for needle in needles:
            self.assertIn(needle.lower(), text)

    def test_symlinked_required_release_doc_fails(self) -> None:
        for name in ("PLAN.md", "WORK.md", "ACCEPTANCE-EVIDENCE.md", "USER-GUIDE.md"):
            with self.subTest(doc=name):
                root = self.clone("symlink_doc_" + name.replace("-", "_").replace(".", "_"))
                doc = root / "docs" / "sqwidix-v0.1.5.2" / name
                outside = write_outside(
                    self._tmp_path() / ("outside_doc_" + name.replace("-", "_").replace(".", "_")),
                    doc.read_text(encoding="utf-8"),
                )
                doc.unlink()
                doc.symlink_to(outside)
                result = run_guard(root)
                self.assert_symlink_failure(result, f"docs/sqwidix-v0.1.5.2/{name}")

    def test_symlinked_release_docs_directory_fails(self) -> None:
        root = self.clone("symlink_docs_dir")
        release_dir = root / "docs" / "sqwidix-v0.1.5.2"
        outside = self._tmp_path() / "outside_release_docs_dir"
        shutil.move(str(release_dir), str(outside))
        release_dir.symlink_to(outside)
        result = run_guard(root)
        self.assert_symlink_failure(result, "docs/sqwidix-v0.1.5.2")

    def test_symlinked_intermediate_directory_component_fails(self) -> None:
        root = self.clone("symlink_intermediate_harness_pkg")
        package_dir = root / "harness" / "src" / "harness"
        outside = self._tmp_path() / "outside_harness_package"
        shutil.move(str(package_dir), str(outside))
        package_dir.symlink_to(outside)
        result = run_guard(root)
        self.assert_symlink_failure(result, "harness/src/harness/__init__.py")

        root = self.clone("symlink_intermediate_docs_dir")
        docs_dir = root / "docs"
        outside_docs = self._tmp_path() / "outside_docs_dir"
        shutil.move(str(docs_dir), str(outside_docs))
        docs_dir.symlink_to(outside_docs)
        result = run_guard(root)
        self.assert_symlink_failure(result, "docs")

    def test_symlinked_version_literal_files_fail(self) -> None:
        for relative in (
            "harness/pyproject.toml",
            "harness/src/harness/__init__.py",
            "harness-remote/pyproject.toml",
            "harness-remote/src/harness_remote/__init__.py",
            "harness-app/package.json",
        ):
            with self.subTest(relative=relative):
                root = self.clone("symlink_version_" + relative.replace("/", "_"))
                path = root / relative
                outside = self._tmp_path() / ("outside_version_" + relative.replace("/", "_"))
                symlink_replacing(path, outside)
                result = run_guard(root)
                self.assert_symlink_failure(result, relative)

    def test_symlinked_metadata_files_fail(self) -> None:
        for relative in ("CHANGELOG.md", "docs/PLAN-QUEUE.md", "docs/README.md"):
            with self.subTest(relative=relative):
                root = self.clone("symlink_meta_" + relative.replace("/", "_"))
                path = root / relative
                outside = self._tmp_path() / ("outside_meta_" + relative.replace("/", "_"))
                symlink_replacing(path, outside)
                result = run_guard(root)
                self.assert_symlink_failure(result, relative)

    def test_next_rejects_symlinked_metadata_and_next_docs_dir(self) -> None:
        for relative in ("CHANGELOG.md", "docs/PLAN-QUEUE.md", "docs/README.md"):
            with self.subTest(relative=relative):
                root = self.baseline_clone("next_symlink_" + relative.replace("/", "_"))
                path = root / relative
                outside = self._tmp_path() / ("outside_next_" + relative.replace("/", "_"))
                symlink_replacing(path, outside)
                result = run_guard(root, "--next")
                self.assert_symlink_failure(result, relative)
        with self.subTest(relative="docs/sqwidix-v0.1.5.2"):
            root = self.baseline_clone("next_symlink_docs_dir")
            outside = self._tmp_path() / "outside_next_release_dir"
            outside.mkdir()
            for name in ("PLAN.md", "WORK.md", "ACCEPTANCE-EVIDENCE.md", "USER-GUIDE.md"):
                (outside / name).write_text("# next doc\n", encoding="utf-8")
            (root / "docs" / "sqwidix-v0.1.5.2").symlink_to(outside)
            result = run_guard(root, "--next")
            self.assert_symlink_failure(result, "docs/sqwidix-v0.1.5.2")

    def test_oversized_version_files_fail_cleanly(self) -> None:
        padding = "x" * OVERSIZE_BYTES
        contents = {
            "harness/pyproject.toml": (
                '[project]\nname = "sqwidix"\nversion = "0.1.52"\n# ' + padding + "\n"
            ),
            "harness/src/harness/__init__.py": '__version__ = "0.1.52"\n# ' + padding + "\n",
            "harness-remote/pyproject.toml": (
                '[project]\nname = "sqwidix-remote"\nversion = "0.1.52"\n# ' + padding + "\n"
            ),
            "harness-remote/src/harness_remote/__init__.py": '# ' + padding + '\n__version__ = "0.1.52"\n',
            "harness-app/package.json": json.dumps(
                {"name": "sqwidix-desktop", "version": "0.1.52", "padding": padding}
            ) + "\n",
        }
        for relative, content in contents.items():
            with self.subTest(relative=relative):
                root = self.clone("oversize_version_" + relative.replace("/", "_"))
                (root / relative).write_text(content, encoding="utf-8")
                result = run_guard(root)
                self.assert_oversize_failure(result, relative)

    def test_eight_mib_oversized_version_files_fail_cleanly(self) -> None:
        padding = "x" * EIGHT_MIB_BYTES
        cases = {
            "harness/pyproject.toml": (
                '[project]\nname = "sqwidix"\nversion = "0.1.52"\n# ' + padding + "\n"
            ),
            "harness-app/package.json": json.dumps(
                {"name": "sqwidix-desktop", "version": "0.1.52", "padding": padding}
            ) + "\n",
        }
        for relative, content in cases.items():
            with self.subTest(relative=relative):
                root = self.clone("eight_mib_" + relative.replace("/", "_"))
                (root / relative).write_text(content, encoding="utf-8")
                result = run_guard(root)
                self.assert_oversize_failure(result, relative)

    def test_metadata_size_limit_boundary(self) -> None:
        prefix = '[project]\nname = "sqwidix"\nversion = "0.1.52"\n# '
        suffix = "\n"
        exact = prefix + "x" * (MAX_METADATA_BYTES - len(prefix) - len(suffix)) + suffix
        self.assertEqual(len(exact.encode("utf-8")), MAX_METADATA_BYTES)
        root = self.clone("exact_limit")
        (root / "harness" / "pyproject.toml").write_text(exact, encoding="utf-8")
        result = run_guard(root)
        self.assert_passed(result, "v0.1.5.2", "0.1.52")

        root = self.clone("over_limit_by_one")
        (root / "harness" / "pyproject.toml").write_text(exact + "x", encoding="utf-8")
        result = run_guard(root)
        self.assert_oversize_failure(result, "harness/pyproject.toml")

    def test_oversized_changelog_fails_cleanly(self) -> None:
        root = self.clone("oversize_changelog")
        lines = (root / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
        lines.append("- **W2 — padding:** " + "x" * OVERSIZE_BYTES)
        (root / "CHANGELOG.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = run_guard(root)
        self.assert_oversize_failure(result, "CHANGELOG.md")

    def test_oversized_other_metadata_files_fail_cleanly(self) -> None:
        padding = "x" * OVERSIZE_BYTES
        targets = {
            "docs/PLAN-QUEUE.md": lambda root: root / "docs" / "PLAN-QUEUE.md",
            "docs/README.md": lambda root: root / "docs" / "README.md",
            "docs/sqwidix-v0.1.5.2/PLAN.md": lambda root: root / "docs" / "sqwidix-v0.1.5.2" / "PLAN.md",
        }
        for relative, resolve in targets.items():
            with self.subTest(relative=relative):
                root = self.clone("oversize_meta_" + relative.replace("/", "_").replace(".", "_"))
                path = resolve(root)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(padding + "\n")
                result = run_guard(root)
                self.assert_oversize_failure(result, relative)

    def test_next_rejects_oversized_changelog_cleanly(self) -> None:
        root = self.baseline_clone("next_oversize_changelog")
        path = root / "CHANGELOG.md"
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n" + "x" * OVERSIZE_BYTES + "\n")
        result = run_guard(root, "--next")
        self.assert_oversize_failure(result, "CHANGELOG.md")

    def test_invalid_utf8_metadata_fails_cleanly(self) -> None:
        cases = (
            "harness/src/harness/__init__.py",
            "CHANGELOG.md",
            "docs/PLAN-QUEUE.md",
            "docs/README.md",
        )
        for relative in cases:
            with self.subTest(relative=relative):
                root = self.clone("bad_utf8_" + relative.replace("/", "_").replace(".", "_"))
                (root / relative).write_bytes(b"\xff\xfe\x00invalid-utf8\n")
                result = run_guard(root)
                self.assertEqual(result.returncode, 1, result)
                self.assertNotIn("Traceback", combined(result))
                self.assertIn("FAIL:", result.stderr)
                self.assertIn(relative, combined(result))

    def _tmp_path(self) -> Path:
        assert self._tmp is not None
        return Path(self._tmp.name)

    def test_symlinked_fixture_root_and_parent_are_allowed(self) -> None:
        root = self.clone("symlink_root_target")
        root_link = self._tmp_path() / "root_link"
        root_link.symlink_to(root, target_is_directory=True)
        result = run_guard_script(root_link / "scripts" / "check-release")
        self.assert_passed(result, "v0.1.5.2", "0.1.52")

        parent_link = self._tmp_path() / "parent_link"
        parent_link.symlink_to(self._tmp_path(), target_is_directory=True)
        result = run_guard_script(parent_link / root.name / "scripts" / "check-release")
        self.assert_passed(result, "v0.1.5.2", "0.1.52")

    def test_guard_does_not_modify_fixture_tree(self) -> None:
        before = {
            path.relative_to(self.base).as_posix(): path.read_bytes()
            for path in sorted(self.base.rglob("*"))
            if path.is_file()
        }
        run_guard(self.base)
        after = {
            path.relative_to(self.base).as_posix(): path.read_bytes()
            for path in sorted(self.base.rglob("*"))
            if path.is_file()
        }
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
