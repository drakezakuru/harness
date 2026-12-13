# SPDX-License-Identifier: MIT
"""Only in-test, fictional book-catalog archives. Never import the wheel."""

import base64
import contextlib
import csv
import hashlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import warnings
import zipfile

import wheel_record as check


INFO = "book_catalog-1.dist-info/"
RECORD = INFO + "RECORD"
TITLE = 'book_catalog/Море, "том 1".txt'
BOOKS = {
    TITLE: "Глубина".encode(),
    "book_catalog/empty.txt": b"",
    INFO + "METADATA": b"Name: book-catalog\nVersion: 1\n",
    INFO + "WHEEL": b"Wheel-Version: 1.0\nTag: py3-none-any\n",
}


def rows(files=BOOKS):
    result = [[RECORD, "", ""]]
    for name, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode()[:-1]
        result.append([name, "sha256=" + digest, str(len(data))])
    return result


def manifest(entries):
    output = io.StringIO(newline="")
    csv.writer(output).writerows(entries)
    return output.getvalue().encode("utf-8")


class WheelRecordTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "book_catalog-1-py3-none-any.whl"

    def write(self, contents=None, *, files=BOOKS, extra=(), method=zipfile.ZIP_DEFLATED):
        members = list(files.items()) + list(extra)
        if contents is not None:
            members.append((RECORD, contents))
        with zipfile.ZipFile(self.path, "w", method) as archive:
            for name, data in members:
                archive.writestr(name, data)

    def result(self):
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            return check.main([self.path])

    def test_stored_and_deflated_csv_unicode_empty_file_and_directory(self):
        for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            self.write(manifest(rows()), extra=[("book_catalog/", b"")], method=method)
            self.assertEqual(check.verify(self.path), len(BOOKS))

    def test_cli_entrypoint(self):
        command = [sys.executable, "-I", "-B", "-S", check.__file__, str(self.path)]
        for contents, expected in ((manifest(rows()), 0), (b"", 1), (b"\xff", 2)):
            self.write(contents)
            proc = subprocess.run(command, capture_output=True, timeout=5)
            self.assertEqual(proc.returncode, expected, proc.stderr)
            self.assertNotIn(b"Traceback", proc.stderr)
            self.assertEqual(b"authenticity not checked" in proc.stdout, expected == 0)

    def test_duplicate_member(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            self.write(manifest(rows()), extra=[(TITLE, BOOKS[TITLE])])
        self.assertEqual(self.result(), 1)

    def test_missing_or_ambiguous_record(self):
        self.write()
        self.assertEqual(self.result(), 1)
        self.write(manifest(rows()), extra=[("second-1.dist-info/RECORD", b"")])
        self.assertEqual(self.result(), 1)
        self.write(manifest(rows({})), files={})
        self.assertEqual(self.result(), 1)

    def test_missing_duplicate_or_extra_row(self):
        data = rows()
        for entries in (data[:-1], data + data[1:2], data + data[:1], data[1:],
                        data + [["book_catalog/missing.txt", "", "0"]]):
            self.write(manifest(entries))
            self.assertEqual(self.result(), 1)

    def test_extra_zip_payload(self):
        self.write(manifest(rows()), extra=[("book_catalog/extra.txt", b"fiction")])
        self.assertEqual(self.result(), 1)

    def test_hash_is_over_payload_not_filename_or_size(self):
        self.write(manifest(rows()), files=BOOKS | {TITLE: b"x" * len(BOOKS[TITLE])})
        self.assertEqual(self.result(), 1)

    def test_digest_and_size_are_canonical(self):
        for column, value in ((1, ""), (1, rows()[1][1] + "="), (1, "sha1=x"),
                              (2, ""), (2, "0"), (2, "01"), (2, "9" * 5000)):
            entries = rows()
            entries[1][column] = value
            self.write(manifest(entries))
            self.assertEqual(self.result(), 1)

    def test_record_self_row(self):
        for index in (1, 2):
            entries = rows()
            entries[0][index] = entries[1][index]
            self.write(manifest(entries))
            self.assertEqual(self.result(), 1)

    def test_bad_csv_and_encoding(self):
        for suffix, expected in ((b"\n", 1), (b"x,y\n", 1), (b"x,y,z,w\n", 1),
                                 (b'"not closed', 2), (b"\xff", 2)):
            self.write(manifest(rows()) + suffix)
            self.assertEqual(self.result(), expected)

    def test_noncanonical_names_rejected_even_if_in_inventory(self):
        for name in ("./book", "book//index", "/book", "book\\index", "book\nname"):
            files = BOOKS | {name: b"story"}
            self.write(manifest(rows(files)), files=files)
            self.assertEqual(self.result(), 1)

    def test_limits_without_large_fixtures(self):
        self.write(manifest(rows()))
        for limit in ("MAX_ARCHIVE", "MAX_MEMBERS", "MAX_CONTENT", "MAX_RECORD"):
            with self.subTest(limit=limit), patch.object(check, limit, 1):
                self.assertEqual(self.result(), 2)

    def test_unreadable_or_unsupported_input_is_not_a_pass(self):
        self.assertEqual(self.result(), 2)
        self.path.write_bytes(b"not a zip")
        self.assertEqual(self.result(), 2)
        self.write(manifest(rows()), extra=[(RECORD + ".jws", b"legacy")])
        self.assertEqual(self.result(), 2)


if __name__ == "__main__":
    unittest.main()
