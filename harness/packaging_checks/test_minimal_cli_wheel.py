# SPDX-License-Identifier: MIT
"""Synthetic fixtures only. No package imports, builds, installs or network."""

import io
import unittest
import zipfile

from minimal_cli_wheel import inspect_wheel


INFO = "sqwidix-0.0.0.dist-info/"
META = INFO + "METADATA"
SCRIPTS = INFO + "entry_points.txt"
PARSER = "harness/cli_parser.py"
CLI = "harness/cli.py"
BASE = {
    META: "Metadata-Version: 2.3\nName: sqwidix\nVersion: 0.0.0\n",
    SCRIPTS: "[console_scripts]\nsqwidix = sqwidix.cli:main\nharness = sqwidix.cli:main\n",
    "harness/__init__.py": "",
    "sqwidix/__init__.py": "",
    CLI: "raise AssertionError('wheel code must never execute')\n",
    PARSER: "".join("sub.add_parser(%r)\n" % word for word in
                    "run chat sessions surfaces doctor init status cancel plan".split()),
}


def audit(changes=None):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        for path, content in (BASE | (changes or {})).items():
            if content is not None:
                z.writestr(path, content)
    return inspect_wheel(data)


class MinimalWheelTest(unittest.TestCase):
    def test_minimal_profile_reads_data_only(self):
        self.assertEqual(audit(), [])
        self.assertEqual(audit({PARSER: BASE[PARSER] + "nested.add_parser('show')\n"}), [])

    def test_declared_optional_dependency(self):
        extra = 'Provides-Extra: desktop\nRequires-Dist: sample; extra == "desktop"\n'
        self.assertEqual(audit({META: BASE[META] + extra}), [])

    def test_rejects_unconditional_or_ambiguous_dependency(self):
        for dep in ("sample", 'sample; extra == "unknown"',
                    'sample; extra == "dev" or python_version > "3"'):
            with self.subTest(dep=dep):
                metadata = BASE[META] + "Provides-Extra: dev\nRequires-Dist: " + dep + "\n"
                self.assertEqual(audit({META: metadata}), ["base or unresolved dependency"])

    def test_alias_entry_point_required(self):
        self.assertEqual(audit({SCRIPTS: BASE[SCRIPTS].replace("harness =", "other =")}),
                         ["unexpected entry points"])

    def test_missing_and_unexpected_command(self):
        self.assertEqual(audit({PARSER: BASE[PARSER].replace("'chat'", "'sync'")}),
                         ["missing core command", "non-core command"])

    def test_dynamic_aliased_and_duplicate_commands(self):
        for line in ("sub.add_parser(variable)", "sub.add_parser('run', aliases=['other'])",
                     "sub.add_parser('run')"):
            with self.subTest(line=line):
                self.assertTrue(audit({PARSER: BASE[PARSER] + line}))

    def test_import_forms_and_delayed_import(self):
        for statement in ("from . import desktop_contract", "from .sync_transport import A",
                          "from harness import sidecar", "from sqwidix import handoff",
                          "import sqwidix.remote_mode as example", "import asyncssh"):
            with self.subTest(statement=statement):
                self.assertEqual(audit({CLI: statement}), ["extra-only direct import"])
        self.assertEqual(audit({CLI: "def optional():\n    import example.remote"}), [])

    def test_extra_payload_even_if_not_imported(self):
        for path in ("harness/sidecar.py", "sqwidix/desktop/__init__.py",
                     "sqwidix-0.0.0.data/purelib/harness/server_tools.py"):
            with self.subTest(path=path):
                self.assertEqual(audit({path: ""}), ["extra-only module in wheel"])

    def test_incomplete_or_wrong_distribution(self):
        self.assertEqual(audit({CLI: None}), ["incomplete wheel"])
        self.assertEqual(audit({META: "Name: sample\n"}), ["invalid project metadata"])
        self.assertEqual(audit({META: None}), ["missing or ambiguous distribution metadata"])

    def test_parse_errors_are_not_passes(self):
        with self.assertRaises(SyntaxError):
            audit({PARSER: "def ("})
        with self.assertRaises(zipfile.BadZipFile):
            inspect_wheel(io.BytesIO(b"not a wheel"))
