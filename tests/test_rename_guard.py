"""Prove that new legacy identifiers do not pass the release guard."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GUARD = Path(__file__).resolve().parents[1] / "scripts/rename_guard.py"
LEGACY_BRAND = "Harness" + " Desktop"


class RenameGuardTest(unittest.TestCase):
    def setUp(self):
        checkout = tempfile.TemporaryDirectory(prefix="sqwidix-rename-")
        self.addCleanup(checkout.cleanup)
        self.root = Path(checkout.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "baseline.json").write_text(json.dumps({"version": 1, "files": {
            "legacy.py": {"env:HARNESS_OLD": 1},
        }}), encoding="utf-8")
        (self.root / "legacy.py").write_text('name = "HARNESS_' + 'OLD"\n')

    def guard(self):
        return subprocess.run(
            [sys.executable, "-I", str(GUARD), "--root", str(self.root), "--baseline", "baseline.json"],
            check=False, capture_output=True, text=True,
        )

    def test_existing_alias_is_allowed(self):
        result = self.guard()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_new_file_with_legacy_product_name_is_rejected(self):
        (self.root / "new.md").write_text(LEGACY_BRAND + "\n")
        result = self.guard()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("new.md:1", result.stderr)

    def test_additional_legacy_occurrence_in_allowed_file_is_rejected(self):
        with (self.root / "legacy.py").open("a") as target:
            target.write('other = "HARNESS_' + 'OLD"\n')
        result = self.guard()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("legacy.py:2", result.stderr)

    def test_contract_alias_is_not_globally_exempt(self):
        (self.root / "new.ts").write_text('const channel = "harness' + ':rpc";\n')
        result = self.guard()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("new.ts:1", result.stderr)


if __name__ == "__main__":
    unittest.main()
