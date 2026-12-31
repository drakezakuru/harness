"""P001: run with python3 -I checks/direct_start.py /absolute/venv/bin/sqwidix.

Only the synthetic provider and a test-only observer are outside the installed CLI.
The verifier, not a model shell action, runs the tests (as in checks/code_edit.py).
"""
from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import platform
import runpy
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
S = json.loads((ROOT / 'checks/fixtures/direct-s.json').read_text())
MOCK = runpy.run_path(str(ROOT / 'harness/tests/fixtures/mock_provider.py'))
# No arguments, prompts, provider bodies, paths or session ids in the trace.
OBSERVER = '''
import os, sys, threading, time
out = open(os.environ['TRACE_FILE'], 'a', buffering=1)
points = {
    'cli.py': {'main', '_read_prompt', '_cmd_run_impl', '_resolve_cli_config', '_run_server'},
    'cli_parser.py': {'_build_parser'}, 'argparse.py': {'ArgumentParser.parse_args'},
    'loop.py': {'run_task', 'AgentLoop.run', 'AgentLoop._spawn_action'},
    'model.py': {'HttpModel.wait_until_ready', 'HttpModel._complete'},
    'tools.py': {'LocalPort.read', 'LocalPort._write'},
}
def record(label):
    print(time.monotonic_ns(), label, file=out)
def audit(event, args):
    if event == 'socket.connect' and args[1] != ('127.0.0.1', int(os.environ['MOCK_PORT'])):
        record('unexpected_connection')
        raise RuntimeError('non-fixture connection')
def profile(frame, event, arg):
    if event not in ('call', 'return'):
        return
    code = frame.f_code
    if code.co_name == '<module>' and code.co_filename == sys.argv[0] and event == 'call':
        record('launcher')
    if code.co_qualname in points.get(code.co_filename.rsplit('/', 1)[-1], ()):
        record(code.co_qualname + ':' + event)
        if code.co_qualname == 'LocalPort.read' and event == 'call' and sys.platform == 'linux':
            with open('/proc/self/smaps_rollup') as memory:
                record('pss_kib:' + next(row.split()[1] for row in memory if row.startswith('Pss:')))
sys.addaudithook(audit)
threading.setprofile(profile)
sys.setprofile(profile)
record('observer_ready')
'''


def actions() -> list[dict]:
    return [
        {'action': 'read', 'params': {'path': 'calc.py'}},
        {'action': 'read', 'params': {'path': 'test_calc.py'}},
        {'action': 'write', 'params': {'path': 'calc.py', 'content': S['after']}},
        {'action': 'write', 'params': {'path': 'test_calc.py', 'content': S['test'] + S['boundaries']}},
        {'action': 'finish', 'params': {'summary': 'S: calc.py + test_calc.py'}},
    ]


def run(cli: Path, root: Path, *, trace: bool = True) -> dict:
    home, work = root / 'home', root / 'work'
    home.mkdir()
    work.mkdir()
    env = dict(HOME=str(home), PATH=os.defpath, LANG='C.UTF-8', TMPDIR=str(root),
               PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1')
    python = cli.with_name('python')

    def invoke(*args, stdin='', cwd=root, extra=None):
        return subprocess.run(args, input=stdin, text=True, capture_output=True, cwd=cwd,
                              env={**env, **(extra or {})}, timeout=30)

    probe = invoke(python, '-I', '-c', 'from importlib.metadata import distributions; '
                   'import sys, sqwidix; print(sys.version.split()[0]); '
                   'print([d.name for d in distributions()]); '
                   'assert sqwidix.__file__.startswith(sys.prefix + "/")')
    assert probe.returncode == 0 and probe.stdout.splitlines()[1] == "['sqwidix']", 'use a minimal venv without pip'
    (work / 'calc.py').write_text(S['before'])
    (work / 'test_calc.py').write_text(S['test'])
    test = (python, '-B', '-m', 'unittest', 'test_calc')
    red = invoke(*test, cwd=work)
    assert red.returncode == 1 and '90 != 179' in red.stderr, 'expected the rounding defect'
    script = actions()
    log = root / 'mock.jsonl'
    state = MOCK['MockState'](script, log)
    events = root / 'trace'
    extra = {}
    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), MOCK['make_handler'](state)) as server:
        port = server.server_port
        (root / 'harness.toml').write_text(
            f'[model]\nbase_url = "http://127.0.0.1:{port}/v1"\nmodel = "mock"\ntimeout = 5\n'
            f'[workspace]\nroot = {json.dumps(str(work))}\n[session]\ndir = {json.dumps(str(root / "sessions"))}\n')
        if trace:
            observer = root / 'observer'
            observer.mkdir()
            (observer / 'sitecustomize.py').write_text(OBSERVER)
            extra = dict(PYTHONPATH=str(observer), TRACE_FILE=str(events), MOCK_PORT=str(port))
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            cmd = (cli, 'run', '--non-interactive', '--approval', 'ultra', '-')
            empty = invoke(*cmd, stdin='  \n')
            assert empty.returncode == 2 and 'пустая задача' in empty.stderr and state.index == 0
            assert (work / 'calc.py').read_text() == S['before'] and (work / 'test_calc.py').read_text() == S['test']
            start = time.monotonic_ns()
            result = invoke(*cmd, stdin=S['goal'], extra=extra)
            end = time.monotonic_ns()
        finally:
            server.shutdown()
            thread.join(2)
    assert result.returncode == 0 and 'S: calc.py + test_calc.py' in result.stdout, (result.returncode, state.index)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(calls) == len(script) and 'amount // 100' in calls[1]['last'] and 'test_discount' in calls[2]['last']
    assert all(not {'max_tokens', 'max_output_tokens', 'max_completion_tokens'}.intersection(c['keys']) for c in calls)
    assert {p.name: p.read_text() for p in work.iterdir()} == {
        'calc.py': S['after'], 'test_calc.py': S['test'] + S['boundaries']}
    verify = time.monotonic_ns()
    green = invoke(*test, cwd=work)
    assert green.returncode == 0 and 'Ran 4 tests' in green.stderr
    hidden = invoke(python, '-B', '-c', 'from calc import price\nassert price(251, 17) == 208 and price(1, 1) == 0\n'
                    'try: price(10, -1)\nexcept ValueError: pass\nelse: raise AssertionError', cwd=work)
    assert hidden.returncode == 0
    stamps = [('spawn', start)]
    if trace:
        for line in events.read_text().splitlines():
            ts, event = line.split()
            stamps.append((event, int(ts)))
        names = [name for name, _ in stamps]
        assert not {'unexpected_connection', '_run_server:call', 'AgentLoop._spawn_action:call'}.intersection(names)
        required = ['observer_ready', 'launcher', 'main:call', 'ArgumentParser.parse_args:call', '_read_prompt:call',
                    '_read_prompt:return', 'run_task:call', 'AgentLoop.run:call', 'HttpModel._complete:call',
                    'LocalPort.read:call', 'LocalPort._write:call', 'AgentLoop.run:return']
        assert [names.index(n) for n in required] == sorted(names.index(n) for n in required)
        assert names.count('LocalPort.read:call') == 2 and names.count('LocalPort._write:call') == 2
    stamps.extend([('cli_exit', end), ('external_unittest', verify), ('verified', time.monotonic_ns())])
    return {'python': probe.stdout.splitlines()[0], 'empty_exit': empty.returncode, 'mock_posts': len(calls),
            'red': '90 != 179', 'green': '4 unittest + 3 hidden',
            'timeline_ms': [[name, round((ts - start) / 1e6, 3)] for name, ts in stamps]}


if __name__ == '__main__':
    if not __debug__ or len(sys.argv) != 2:
        raise SystemExit(__doc__)
    cli = Path(sys.argv[1]).absolute()
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as control:
        print(json.dumps({'os': platform.system(), 'arch': platform.machine(), 'load': os.getloadavg(),
                          'traced': run(cli, Path(tmp)), 'without_observer': run(cli, Path(control), trace=False)}, indent=2))
