#!/usr/bin/env python3
"""Обновление манифеста аттестации после осознанной правки отсканированного файла.

Манифест `tests/fixtures/repository-secret-fixtures.json` привязан к точным байтам:
`test_repository_files_contain_no_secrets` падает с «fixture whole-file hash mismatch»
на любой правке файла, который сканер считает содержащим похожее на секрет.

Скрипт пересчитывает хеши и заново снимает находки **только для файлов, уже внесённых
в манифест**. Новые находки он не аттестует: файл, которого в манифесте нет, требует
отдельного решения — посмотреть строку глазами и вписать причину вручную.

Запуск (из корня репозитория):
    backend/.venv/bin/python dontdo/tests/refresh_fixture_manifest.py           # показать
    backend/.venv/bin/python dontdo/tests/refresh_fixture_manifest.py --write   # записать
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "dontdo"))

from dontdo.guards.secrets import scan_lines

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "dontdo" / "tests" / "fixtures" / "repository-secret-fixtures.json"


def _finding(line: int, kind: str, text: str) -> dict[str, object]:
    return {"line": line, "kind": kind, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--write", action="store_true", help="записать обновлённый манифест")
    args = parser.parse_args()

    document = json.loads(MANIFEST.read_text(encoding="utf-8"))
    changed: list[str] = []
    findings_changed: list[str] = []
    missing: list[str] = []

    for relative, record in sorted(document["files"].items()):
        path = ROOT / relative
        if not path.is_file():
            missing.append(relative)
            continue
        content = path.read_bytes()
        try:
            lines = content.decode("utf-8").splitlines()
        except UnicodeDecodeError:
            missing.append(relative)
            continue
        digest = hashlib.sha256(content).hexdigest()
        observed = sorted(scan_lines(lines))
        known = sorted((finding["line"], finding["kind"]) for finding in record["findings"])
        if digest != record["sha256"]:
            changed.append(relative)
            record["sha256"] = digest
        if observed != known:
            findings_changed.append(relative)
            record["findings"] = [_finding(line, kind, lines[line - 1]) for line, kind in observed]
        else:
            for finding in record["findings"]:
                finding["sha256"] = hashlib.sha256(lines[finding["line"] - 1].encode("utf-8")).hexdigest()

    for label, items in (("хеш файла изменился", changed), ("набор находок изменился", findings_changed),
                         ("файла нет", missing)):
        if items:
            print(f"{label}: {len(items)}")
            for item in items:
                print(f"  {item}")

    if not changed and not findings_changed and not missing:
        print("манифест актуален")
        return 0

    if findings_changed:
        print("\nВНИМАНИЕ: набор находок изменился — проверьте строки глазами,"
              " причина в манифесте должна остаться правдивой.")

    if args.write:
        MANIFEST.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\nзаписано: {MANIFEST.relative_to(ROOT)}")
    else:
        print("\nпрогон без записи; повторите с --write")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())