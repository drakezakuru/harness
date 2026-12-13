#!/usr/bin/env python3
"""Stage the Sqwidix wheel with a verified relocatable interpreter for Linux bundles."""

from __future__ import annotations

import argparse
import hashlib
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PIN = "3.14.10+20261201"
DIGESTS = {
    "aarch64": "f413a2ffa1d4eedac2e2a8bff20a9940fc1a7f8e7710a9519fee6268180de8ec",
    "x86_64": "aba74de36483922c75f15c424def465a0024885e5b01bf53cb56e465329af83c",
}
LAUNCHER = '''#!/bin/sh
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
exec "$root/python/bin/python3" -I -B -m sqwidix.cli "$@"
'''


def run(*args: str | Path, cwd: Path) -> None:
    subprocess.run(args, cwd=cwd, check=True)


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--output", type=Path, default=ROOT / "harness-app/dist/sqwidix-engine")
    cli.add_argument("--archive", type=Path, help="use an already downloaded archive; still verifies its hash")
    args = cli.parse_args()
    arch = platform.machine()
    if sys.platform != "linux" or arch not in DIGESTS:
        cli.error("stage natively on Linux x86_64 or aarch64")
    out = args.output.absolute()
    if out.exists() or out.is_symlink():
        cli.error("output already exists; use a clean staging path")
    out.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="sqwidix-engine-") as temporary:
        tmp = Path(temporary)
        downloads = tmp / "downloads"
        downloads.mkdir()
        unpacked = tmp / "unpacked"
        unpacked.mkdir()
        wheelhouse = tmp / "wheels"
        asset = f"cpython-{PIN.replace('+', '%2B')}-{arch}-unknown-linux-gnu-install_only.tar.gz"
        archive = args.archive.absolute() if args.archive else downloads / "python.tar.gz"
        if not args.archive:
            url = f"https://github.com/astral-sh/python-build-standalone/releases/download/20261201/{asset}"
            with urllib.request.urlopen(url, timeout=90) as response, archive.open("xb") as dest:
                shutil.copyfileobj(response, dest)
        with archive.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != DIGESTS[arch]:
                cli.error("bundled Python archive failed SHA-256 verification")
        with tarfile.open(archive, "r:gz") as tar:
            tar.extractall(unpacked, filter="data")
        staged = tmp / "engine"
        staged.mkdir()
        shutil.move(unpacked / "python", staged / "python")
        interpreter = staged / "python/bin/python3"
        run(sys.executable, "-I", "-m", "pip", "wheel", "--no-deps", "--wheel-dir", wheelhouse,
            ROOT / "harness", ROOT / "harness-remote", cwd=tmp)
        wheels = list(wheelhouse.glob("sqwidix-*.whl"))
        remote_wheels = list(wheelhouse.glob("sqwidix_remote-*.whl"))
        if len(wheels) != 1 or len(remote_wheels) != 1:
            cli.error("expected exactly one Sqwidix wheel and one Sqwidix-remote wheel")
        run(interpreter, "-I", "-m", "pip", "install", "--no-index", "--no-deps", wheels[0], remote_wheels[0], cwd=tmp)
        site = next((staged / "python/lib").glob("python3.*/site-packages"))
        shutil.copytree(ROOT / "roles/local", site / "harness/local_roles")
        for name in ("secret_paths.json", "redaction-rules.json"):
            if not (site / "harness" / name).is_file():
                cli.error(f"missing engine package resource: {name}")
        (staged / "sqwidix").write_text(LAUNCHER, encoding="utf-8")
        (staged / "sqwidix").chmod(0o755)
        (staged / "PYTHON-BUILD.txt").write_text(f"{PIN} {arch}\nsha256 {DIGESTS[arch]}\n", encoding="utf-8")
        # Check the launcher after moving the entire interpreter tree, not at its initial build path.
        relocated = tmp / "relocated"
        staged.rename(relocated)
        run(relocated / "sqwidix", "--help", cwd=tmp)
        run(relocated / "python/bin/python3", "-I", "-B", "-c",
            "import sqlite3, ssl, sqwidix.cli, harness.cli; assert sqwidix.cli is harness.cli", cwd=tmp)
        shutil.copytree(relocated, out, symlinks=True)
    print(f"Staged portable Sqwidix engine: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
