#!/usr/bin/env python3
"""Stage the Sqwidix wheel with a verified relocatable interpreter for Linux bundles."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import shutil
import stat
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
ALIASES = ("sqwidix", "harness")
# A POSIX sh / Python polyglot header replaces only the generated pip shebang.
# The original Python body below it still runs and sees the invoked "$0" and "$@".
ALIAS_HEADER = """#!/bin/sh
''':'
set -eu
root=${0%/*}
case "$0" in
*/*) ;;
*) root=. ;;
esac
[ -n "$root" ] || root=/
root=$(CDPATH='' cd -- "$root" && pwd -P)
exec "$root/python3" -I -B "$0" "$@"
'''
"""


def _require_real_directory(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except OSError as exc:
        raise ValueError(f"missing engine directory {path}: {exc}") from None
    if not stat.S_ISDIR(mode):
        raise ValueError(f"unsafe engine directory (expected a real directory): {path}")


def _read_regular_nofollow(path: Path) -> tuple[bytes, os.stat_result]:
    try:
        before = path.lstat()
    except OSError as exc:
        raise ValueError(f"missing console script alias {path}: {exc}") from None
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"unsafe console script alias (expected regular file, not symlink): {path}")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ValueError(f"cannot safely open console script alias {path}: {exc}") from None
    try:
        current = os.fstat(fd)
        if (not stat.S_ISREG(current.st_mode)
                or current.st_nlink != 1
                or (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino)):
            raise ValueError(f"console script alias changed, is linked, or is unsafe: {path}")
        chunks = []
        while chunk := os.read(fd, 64 * 1024):
            chunks.append(chunk)
        return b"".join(chunks), current
    finally:
        os.close(fd)


def _write_regular_nofollow(path: Path, expected: os.stat_result, data: bytes) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ValueError(f"cannot safely rewrite console script alias {path}: {exc}") from None
    try:
        current = os.fstat(fd)
        if (not stat.S_ISREG(current.st_mode)
                or current.st_nlink != 1
                or (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino)):
            raise ValueError(f"console script alias changed, is linked, or is unsafe: {path}")
        os.ftruncate(fd, 0)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(f"short write to {path}")
            view = view[written:]
        os.fchmod(fd, stat.S_IMODE(expected.st_mode))
        os.fsync(fd)
    finally:
        os.close(fd)


def _generated_headers(interpreter: Path) -> tuple[str, ...]:
    """Return pip/distlib shebang headers for this exact bundled interpreter."""
    target = str(interpreter)
    # distlib enquote_executable double-quotes paths containing spaces; paths
    # without spaces (including long ones) are written raw in a shell/Python
    # polyglot header instead of a simple shebang.
    executable = f'"{target}"' if ' ' in target else target
    return (
        f"#!{target}\n",
        "#!/bin/sh\n"
        f"'''exec' {executable} \"$0\" \"$@\"\n"
        "' '''\n",
    )


def _build_time_path_tokens(engine: Path, interpreter: Path) -> tuple[str, ...]:
    paths = []
    for path in (engine, engine.resolve(), interpreter, interpreter.resolve()):
        paths.extend((str(path), path.as_posix()))
    return tuple(dict.fromkeys(paths))


def _validate_generated_alias_body(body: str, engine: Path, interpreter: Path, alias: Path) -> None:
    stripped = [line.strip() for line in body.splitlines()]
    if ("from sqwidix.cli import main" not in stripped
            or "sys.exit(main())" not in stripped
            or not any(line in ("if __name__ == '__main__':", 'if __name__ == "__main__":')
                       for line in stripped)
            or "\x00" in body):
        raise ValueError(f"console script alias has unexpected contents: {alias}")
    if any(token and token in body for token in _build_time_path_tokens(engine, interpreter)):
        raise ValueError(f"console script alias contains a build-time path: {alias}")
    # Reject absolute path tokens (for example a leftover /tmp build path in a
    # comment) while accepting the ordinary pip boilerplate, which has no
    # leading-slash path tokens.
    if re.search(r"(?:^|[\s'\"=(:,;#])/[^\s'\");,]+", body, re.MULTILINE):
        raise ValueError(f"console script alias contains an absolute path: {alias}")


def normalize_console_scripts(engine: Path) -> None:
    """Replace the build-time shebang of the two generated pip aliases.

    The generated ``python/bin/sqwidix`` and ``python/bin/harness`` scripts are
    relocated with the engine, so their interpreter path cannot be absolute.
    Each alias becomes a portable sh/Python polyglot retaining the original pip
    Python body and mode.  Any missing, linked, foreign, or unexpected alias
    fails closed before any file is modified.
    """
    engine = Path(engine)
    if not engine.is_absolute():
        raise ValueError(f"engine path must be absolute: {engine}")
    _require_real_directory(engine)
    python_dir = engine / "python"
    _require_real_directory(python_dir)
    bin_dir = python_dir / "bin"
    _require_real_directory(bin_dir)
    interpreter = bin_dir / "python3"
    if not interpreter.is_file() or not os.access(interpreter, os.X_OK):
        raise ValueError(f"bundled interpreter is missing or not executable: {interpreter}")

    try:
        unexpected = sorted(
            entry.name for entry in bin_dir.iterdir()
            if entry.name not in ALIASES and entry.name.startswith(ALIASES)
        )
    except OSError as exc:
        raise ValueError(f"cannot inspect engine bin directory {bin_dir}: {exc}") from None
    if unexpected:
        raise ValueError(f"unexpected console script aliases in {bin_dir}: {', '.join(unexpected)}")

    headers = _generated_headers(interpreter)
    planned: list[tuple[Path, os.stat_result, bytes]] = []
    for name in ALIASES:
        alias = bin_dir / name
        raw, alias_stat = _read_regular_nofollow(alias)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"console script alias is not UTF-8: {alias}") from None
        body = next((text[len(header):] for header in headers if text.startswith(header)), None)
        if body is None:
            raise ValueError(f"console script alias has an unexpected shebang: {alias}")
        _validate_generated_alias_body(body, engine, interpreter, alias)
        planned.append((alias, alias_stat, (ALIAS_HEADER + body).encode("utf-8")))

    for alias, alias_stat, data in planned:
        try:
            _write_regular_nofollow(alias, alias_stat, data)
        except OSError as exc:
            raise ValueError(f"cannot rewrite console script alias {alias}: {exc}") from None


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
        try:
            normalize_console_scripts(staged)
        except ValueError as exc:
            cli.error(str(exc))
        (staged / "PYTHON-BUILD.txt").write_text(f"{PIN} {arch}\nsha256 {DIGESTS[arch]}\n", encoding="utf-8")
        # Check the launcher and generated aliases after moving the entire interpreter tree,
        # not at their initial build path.
        relocated = tmp / "relocated"
        staged.rename(relocated)
        run(relocated / "sqwidix", "--help", cwd=tmp)
        for name in ALIASES:
            run(relocated / "python/bin" / name, "--help", cwd=tmp)
        run(relocated / "python/bin/python3", "-I", "-B", "-c",
            "import sqlite3, ssl, sqwidix.cli, harness.cli; assert sqwidix.cli is harness.cli", cwd=tmp)
        shutil.copytree(relocated, out, symlinks=True)
    print(f"Staged portable Sqwidix engine: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
