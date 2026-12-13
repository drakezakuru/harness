#!/usr/bin/env bash
# Build the checked-out distributions and test ordinary wheel installations.
set -euo pipefail

repo=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
python=${PYTHON:-python3}
work=$(mktemp -d "${TMPDIR:-/tmp}/sqwidix-wheel.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
unset PYTHONHOME PYTHONPATH

"$python" -m venv "$work/build"
"$work/build/bin/python" -m pip install 'build==1.4.0' 'setuptools>=69' wheel
for project in harness harness-remote dontdo backend; do
  "$work/build/bin/python" -m build --wheel --no-isolation --outdir "$work/wheels" "$repo/$project"
done

wheel=("$work/wheels"/sqwidix-*-py3-none-any.whl)
remote=("$work/wheels"/sqwidix_remote-*-py3-none-any.whl)
backend=("$work/wheels"/swarmdeck-*-py3-none-any.whl)
dontdo=("$work/wheels"/swarmdeck_dontdo-*-py3-none-any.whl)
for item in "${wheel[@]}" "${remote[@]}" "${backend[@]}" "${dontdo[@]}"; do
  test -f "$item"
done
test "${#wheel[@]}:${#remote[@]}:${#backend[@]}:${#dontdo[@]}" = '1:1:1:1'

"$python" -I -B -S "$repo/harness/packaging_checks/minimal_cli_wheel.py" "${wheel[0]}"

"$python" -m venv "$work/core"
"$work/core/bin/python" -m pip install --no-index "${wheel[0]}"
"$python" -m venv "$work/full"
"$work/full/bin/python" -m pip install --find-links "$work/wheels" "${wheel[0]}[dev,backend-test,remote]" "${remote[0]}" "${backend[0]}[dev]" "${dontdo[0]}"

export SQWIDIX_INSTALLED_PYTHON="$work/core/bin/python"
export SQWIDIX_BACKEND_INSTALLED_PYTHON="$work/full/bin/python"
cd "$repo/harness"
"$work/full/bin/python" -m pytest -q --junitxml="$work/install.xml" \
  tests/test_installed_package.py tests/test_installed_server_cli.py
"$python" -I - "$work/install.xml" <<'PY'
from pathlib import Path
import sys
from xml.etree import ElementTree

report = ElementTree.fromstring(Path(sys.argv[1]).read_bytes())
cases = report.findall('.//testcase')
assert cases and not report.findall('.//skipped'), 'Wheel acceptance must execute all tests'
print(f'Wheel acceptance: {len(cases)} tests executed, no skips')
PY
