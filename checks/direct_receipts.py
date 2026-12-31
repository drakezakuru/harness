"""P010: python3 -I -B checks/direct_receipts.py /absolute/core/bin/sqwidix."""
from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import threading

DIRECT = runpy.run_path(str(Path(__file__).with_name('direct_start.py')))
MOCK, S = DIRECT['MOCK'], DIRECT['S']


def check(cli: Path, root: Path, red: bool) -> dict:
    root.mkdir()
    home, work = root / 'home', root / 'work'
    home.mkdir()
    work.mkdir()
    env = dict(PATH=os.defpath, LANG='C.UTF-8', HOME=str(home), TMPDIR=str(root), PYTHONDONTWRITEBYTECODE='1')
    script = DIRECT['actions']()
    source = S['after'].replace('// 100', '// 101') if red else S['after']
    script[2]['params']['content'] = source
    (work / 'calc.py').write_text(S['before'])
    (work / 'test_calc.py').write_text(S['test'])
    expected = 1 if red else 0
    command = 'python3 -B -m unittest test_calc'
    receipt = f'{command}: exit {expected}' + (' (177 != 179)' if red else '')

    class CheckedModel(MOCK['MockState']):
        def next_entry(self, body):
            i, entry = super().next_entry(body)
            if i == 4:
                # Only execute the exact fixture in a fresh directory, not an arbitrary agent output.
                assert {p.name: p.read_text() for p in work.iterdir()} == {
                    'calc.py': source, 'test_calc.py': S['test'] + S['boundaries']}
                result = subprocess.run([cli.with_name('python'), '-B', '-m', 'unittest', 'test_calc'],
                                        cwd=work, env=env, capture_output=True, text=True, timeout=5)
                assert result.returncode == expected and 'Ran 4 tests' in result.stderr
                assert not red or '177 != 179' in result.stderr
                entry['params'].update(partial=red, limitations=receipt)
            return i, entry

    def invoke(*argv):
        return subprocess.run([cli, *argv], cwd=root, env=env, input='', text=True, capture_output=True, timeout=25)

    log = root / 'mock.jsonl'
    state = CheckedModel(script, log)
    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), MOCK['make_handler'](state)) as server:
        (root / 'harness.toml').write_text(
            f'[model]\nbase_url="http://127.0.0.1:{server.server_port}/v1"\nmodel="mock"\n'
            f'[workspace]\nroot={json.dumps(str(work))}\n[session]\ndir={json.dumps(str(root / "sessions"))}\n')
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            result = invoke('run', '--non-interactive', '--approval', 'ultra', S['goal'])
        finally:
            server.shutdown()
            worker.join(2)
    assert result.returncode == expected and state.index == 5, (result.returncode, state.index)
    assert all(not {'max_tokens', 'max_completion_tokens', 'max_output_tokens'}.intersection(json.loads(line)['keys'])
               for line in log.read_text().splitlines())
    path, = (root / 'sessions').glob('*/summary-card.json')
    sid = path.parent.name
    assert path.stat().st_mode & 0o777 == 0o600
    args = ('sessions', 'card', sid)
    plain, compact, html = (invoke(*args, *flags) for flags in [(), ('--json',), ('--html',)])
    assert plain.returncode == compact.returncode == html.returncode == 0
    card = json.loads(compact.stdout)
    assert json.loads(plain.stdout) == card and card['session'] == sid
    assert card['status'] == ('partial' if red else 'finish') and receipt in card['limitations']
    assert [a['action'] for a in card['actions']] == ['read', 'read', 'write', 'write']
    assert card['not_checked'] and {line.partition(':')[0] for line in card['diff']} == {'calc.py', 'test_calc.py'}
    assert '<summary>File changes</summary>' in html.stdout and receipt in html.stdout
    return dict(session=sid, status=card['status'], check_exit=expected, files=card['diff'], posts=state.index)


if __name__ == '__main__':
    if not __debug__ or len(sys.argv) != 2:
        raise SystemExit(__doc__)
    with tempfile.TemporaryDirectory() as tmp:
        cases = [check(Path(sys.argv[1]).absolute(), Path(tmp) / label, label == 'red')
                 for label in ('first', 'second', 'red')]
        assert len({case['session'] for case in cases}) == 3
        print(json.dumps(cases, ensure_ascii=False))
