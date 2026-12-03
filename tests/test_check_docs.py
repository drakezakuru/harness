"""Exercise the actual docs gate against disposable checkouts, not the live docs."""

from __future__ import annotations

import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

CHECKER = Path(__file__).resolve().parents[1] / "scripts" / "check-docs"
VERSIONS = ("sqwidix-v0.0.2", "sqwidix-v0.0.3", "sqwidix-v0.0.4", "sqwidix-v0.0.5")


def write_checkout(root: Path) -> None:
    (root / "scripts").mkdir(parents=True)
    shutil.copyfile(CHECKER, root / "scripts" / "check-docs")
    for version in VERSIONS:
        directory = root / "docs" / version
        (directory / "nested").mkdir(parents=True)
        (directory / "README.md").write_text("# Overview\n", encoding="utf-8")
        (directory / "nested" / "detail.md").write_text(
            "[Parent](../README.md#overview 'optional title')\n"
            "[Other version]: ../../sqwidix-v0.0.4/README.md\n"
            "[Other version]\n"
            "[Repo relative](/docs/sqwidix-v0.0.3/README.md)\n"
            "[Remote](https://example.invalid/unchecked)\n"
            "Inline example: `[example](not-a-file.md)`\n"
            "````markdown\n[example](not-a-file.md)\n```\n````\n"
            "  ~~~markdown\n[example](not-a-file.md)\n  ~~~~\n",
            encoding="utf-8",
        )
    original = root / "docs" / VERSIONS[0]
    (original / "SCOPE.md").write_text("## 1. Шкала фаз v0.0.2\n", encoding="utf-8")
    (original / "DECISIONS.md").write_text(
        "## 6. Решения `D1–D31`\n" + "\n".join(f"- D{i}" for i in range(1, 32)),
        encoding="utf-8",
    )


def run_gate(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(root / "scripts" / "check-docs")],
        cwd=root.parent,
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )


class CheckDocsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.checkout = Path(self.enterContext(TemporaryDirectory())) / "repo"
        write_checkout(self.checkout)

    def test_clean_checkout_checks_all_active_versions(self) -> None:
        result = run_gate(self.checkout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for version, count in zip(VERSIONS, (4, 2, 2, 2), strict=True):
            self.assertIn(
                f"checked {count} markdown files in {self.checkout / 'docs' / version}; 0 errors.",
                result.stdout,
            )

    def assert_rejected_in_each_version(self, markdown: str, diagnostic: str) -> None:
        for version in VERSIONS:
            with self.subTest(version=version), TemporaryDirectory() as temp:
                root = Path(temp) / "repo"
                shutil.copytree(self.checkout, root)
                path = root / "docs" / version / "nested" / "bad.md"
                path.write_text(markdown, encoding="utf-8")
                result = run_gate(root)
                self.assertEqual(result.returncode, 1, result)
                self.assertIn(f"docs/{version}/nested/bad.md:1: {diagnostic}", result.stderr)
                for other in VERSIONS:
                    if other != version:
                        self.assertIn(f"docs/{other}; 0 errors.", result.stdout)
                self.assertNotIn(f"docs/{version}; 0 errors.", result.stdout)

    def test_broken_relative_links(self) -> None:
        self.assert_rejected_in_each_version("[Missing file](missing.md)\n", "broken relative link -> missing.md")

    def test_missing_path_component_is_not_normalized_away(self) -> None:
        self.assert_rejected_in_each_version(
            "[Missing directory](absent/../../README.md)\n",
            "broken relative link -> absent/../../README.md",
        )

    def test_broken_images_with_empty_alt_text(self) -> None:
        self.assert_rejected_in_each_version("![](missing.png)\n", "broken relative link -> missing.png")

    def test_broken_markdown_anchors(self) -> None:
        self.assert_rejected_in_each_version(
            "[Missing anchor](../README.md#missing)\n", "broken Markdown anchor -> ../README.md#missing"
        )

    def test_broken_reference_definitions(self) -> None:
        self.assert_rejected_in_each_version(
            "[Missing reference]: <missing file.md>\n", "broken relative link -> <missing file.md>"
        )

    def test_unclosed_fences(self) -> None:
        self.assert_rejected_in_each_version("```python\nprint('unclosed')\n", "unbalanced code fence")

    def test_too_short_closing_fences(self) -> None:
        self.assert_rejected_in_each_version("````python\nprint('too short')\n```\n", "unbalanced code fence")

    def test_mismatched_fence_markers(self) -> None:
        self.assert_rejected_in_each_version("~~~python\nprint('different delimiter')\n```\n", "unbalanced code fence")

    def test_v002_still_requires_its_schema(self) -> None:
        for filename in ("SCOPE.md", "DECISIONS.md"):
            (self.checkout / "docs" / VERSIONS[0] / filename).unlink()
        result = run_gate(self.checkout)
        self.assertEqual(result.returncode, 1, result)
        for filename in ("SCOPE.md", "DECISIONS.md"):
            self.assertIn(f"docs/{VERSIONS[0]}/{filename}: required document missing", result.stderr)

    def test_missing_version_is_not_a_pass(self) -> None:
        name = VERSIONS[-1]
        (self.checkout / "docs" / name).rename(self.checkout / "docs" / "not-active")
        result = run_gate(self.checkout)
        self.assertEqual(result.returncode, 1, result)
        self.assertIn(f"docs/{name}: documentation directory missing", result.stderr)


if __name__ == "__main__":
    unittest.main()
