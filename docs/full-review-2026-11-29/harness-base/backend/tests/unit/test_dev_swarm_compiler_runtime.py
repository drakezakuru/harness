"""Pinned compiler command contract, independent of backend/database services."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('compiler_runtime', ROOT / 'deploy/dev-swarm/compiler_runtime.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def test_exact_script_preserves_noemit_and_build():
    commands = m.panel_commands(dict(m.SCRIPTS))
    assert commands['typecheck'] == [[m.NODE, str(m.RUNTIME / 'package/bin/tsc'), '--noEmit']]
    assert commands['build'][0] == commands['typecheck'][0]
    assert commands['build'][1] == ['pnpm', 'exec', 'vite', 'build']
    assert all('node_modules' not in arg for command in commands.values() for argv in command for arg in argv)


@pytest.mark.parametrize('script', ['tsc --noEmit --skipLibCheck', 'true', 'tsc', 'tsc --noEmit && true', None])
def test_unknown_typecheck_never_silently_replaced(script):
    with pytest.raises(ValueError, match='trusted profile'):
        m.panel_commands(dict(m.SCRIPTS, typecheck=script))


def test_build_not_silently_weakened():
    with pytest.raises(ValueError):
        m.panel_commands(dict(m.SCRIPTS, build='vite build'))


def test_compiler_exact_version_integrity_and_no_pending_pin():
    assert m.VERSION == '6.0.3'
    assert m.INTEGRITY.startswith('sha512-')
    assert len(m.MANIFEST_SHA256) == 64


def test_untrusted_runtime_rejected(tmp_path):
    with pytest.raises(ValueError):
        m.verify(tmp_path)
