"""A02: python3 -I -B checks/direct_parity.py /absolute/core/bin/sqwidix (local fixtures only)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def compare(cli: Path, root: Path) -> None:
    sys.path[:0] = [str(ROOT / 'harness/src'), str(ROOT / 'harness-remote/src'), str(ROOT)]
    from sqwidix.loop import AgentLoop, run_task
    from sqwidix.mission_contract import FailingTestFirstContract
    from sqwidix.server_model import ServerChatReply
    from sqwidix.server_runtime import copy_tree, run_server_task, tree_manifest

    direct = runpy.run_path(str(ROOT / 'checks/direct_start.py'))
    fixture = direct['S']
    local, source, work = root / 'cli', root / 'input', root / 'server'
    local.mkdir()
    source.mkdir()
    (source / 'calc.py').write_text(fixture['before'])
    (source / 'test_calc.py').write_text(fixture['test'])
    initial = tree_manifest(source)
    copy_tree(source, work)
    trace = direct['run'](cli, local)
    names = [key for key, _ in trace['timeline_ms']]
    assert names.count('run_task:call') == names.count('AgentLoop.run:call') == 1
    assert 'swarmdeck' not in sys.modules
    test = [cli.with_name('python'), '-B', '-m', 'unittest', 'test_calc']
    contract = FailingTestFirstContract('S', 'python -B -m unittest test_calc')
    red = subprocess.run(test, cwd=work, capture_output=True, text=True, timeout=10)
    assert red.returncode == 1 and '90 != 179' in red.stderr
    contract.record_repro(red.returncode)
    replies = iter(direct['actions']())
    entries = []

    def observe(frame, event, _arg):
        if event == 'call' and frame.f_code in (run_task.__code__, AgentLoop.run.__code__):
            entries.append(frame.f_code.co_name)

    previous = sys.getprofile()
    sys.setprofile(observe)
    try:
        report = run_server_task(goal=fixture['goal'], role='coder', workdir=work, session_dir=root / 'sessions',
                                 session_id='parity', max_steps=10, max_seconds=30, allow_write=True,
                                 confirm=lambda label, _: label in ('write "calc.py"', 'write "test_calc.py"'),
                                 chat=lambda _: ServerChatReply(json.dumps(next(replies)), None, None))
    finally:
        sys.setprofile(previous)
    assert entries == ['run_task', 'run'] and 'swarmdeck' not in sys.modules, entries
    assert report.stop_reason == 'finish' and not report.partial and report.model_calls == trace['mock_posts'], report.stop_reason
    assert tree_manifest(source) == initial
    assert {p.name: p.read_bytes() for p in work.iterdir()} == {p.name: p.read_bytes() for p in (local / 'work').iterdir()}
    contract.mark_fix_applied()
    green = subprocess.run(test, cwd=work, capture_output=True, text=True, timeout=10)
    assert 'Ran 4 tests' in green.stderr
    hidden = subprocess.run([test[0], '-B', '-c', 'from calc import price; assert price(251, 17) == 208 and price(1, 1) == 0'],
                            cwd=work, capture_output=True, timeout=10)
    assert contract.record_verify(green.returncode or hidden.returncode)
    print(json.dumps({'cli': trace, 'server_entries': entries, 'server_calls': report.model_calls,
                      'files': sorted(p.name for p in work.iterdir()), 'server_history': contract.history,
                      'server_hidden_exit': hidden.returncode, 'input_unchanged': True}))


if __name__ == '__main__':
    if not __debug__ or len(sys.argv) != 2:
        raise SystemExit(__doc__)
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.clear()
        os.environ.update(HOME=tmp, TMPDIR=tmp, PATH=os.defpath, LANG='C.UTF-8', PYTHONDONTWRITEBYTECODE='1')
        compare(Path(sys.argv[1]).absolute(), Path(tmp))
