#!/usr/bin/env python3
"""A25: three local VerificationRunner commands, owned process trees and resource observations."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from sqwidix.stop import CancelToken
from sqwidix.verification import VerificationPolicy, VerificationRunner, compute_allowlist_sha256


FIXTURE = """
import json, os, subprocess, sys, time
from pathlib import Path
mode = sys.argv[1]
child = subprocess.Popen([sys.executable, '-I', '-B', '-c',
                          'pass' if mode == 'success' else 'import time; time.sleep(30)'])
Path('processes.json').write_text(json.dumps({'leader': os.getpid(), 'child': child.pid}))
print('fixture ready', flush=True)
child.wait(timeout=30)
print('fixture complete', flush=True)
"""


def _resources() -> dict[str, int]:
    values = {"fds": len(list(Path('/proc/self/fd').iterdir())),
              "threads": len(list(Path('/proc/self/task').iterdir()))}
    for line in Path('/proc/self/smaps_rollup').read_text().splitlines():
        key, _, value = line.partition(':')
        if key in ('Pss', 'Rss'):
            values[key.lower() + '_kib'] = int(value.split()[0])
    return values


def _state(pid: int) -> dict[str, Any]:
    try:
        stat = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    except FileNotFoundError:
        return {"pid": pid, "state": "absent", "running": False}
    return {"pid": pid, "state": stat[0], "start_ticks": stat[19], "running": stat[0] not in ('Z', 'X')}


def _reap_owned(pid: int) -> None:
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            result, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return
        if result == pid:
            return
        time.sleep(0.01)
    raise AssertionError(f'owned descendant {pid} was not reaped')


class _CancelWhenReady(CancelToken):
    def __init__(self, marker: Path) -> None:
        super().__init__()
        self.marker = marker
        self.requested_at: float | None = None

    @property
    def is_set(self) -> bool:
        if self.requested_at is None and self.marker.is_file():
            self.requested_at = time.monotonic()
            self.request('graceful', reason='a25_fixture')
        return super().is_set


class _MeasuredRunner(VerificationRunner):
    termination_started_at: float | None = None

    def _kill_process_group(self, proc):
        self.termination_started_at = time.monotonic()
        super()._kill_process_group(proc)


def measure(root: Path) -> dict[str, Any]:
    if sys.platform != 'linux':
        raise RuntimeError('this process profile requires Linux /proc')
    # Only this disposable profiling process adopts and reaps its own fixture grandchildren.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER, process-local
        raise OSError(ctypes.get_errno(), 'cannot enable fixture descendant reaping')
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    before = _resources()
    observations = []
    for mode in ('success', 'cancel', 'timeout'):
        work = root / mode
        work.mkdir(mode=0o700)
        cancel = _CancelWhenReady(work / 'processes.json') if mode == 'cancel' else None
        checks = {mode: (sys.executable, '-I', '-B', '-c', FIXTURE, mode)}
        digest = compute_allowlist_sha256(checks)
        runner = _MeasuredRunner(work, VerificationPolicy(checks, digest), artifacts_dir=work / 'artifacts',
                                 trusted_sha256=digest, cancel=cancel,
                                 timeout_s=2.0 if mode == 'success' else 0.4, rerun_flaky=False)
        at_start = _resources()
        started = time.monotonic()
        outcome = runner.run(mode)
        returned = time.monotonic()
        identities = json.loads((work / 'processes.json').read_text())
        at_return = [_state(pid) for pid in identities.values()]
        _reap_owned(identities['child'])
        after_reap = _resources()
        time.sleep(0.2)  # observation interval, not a performance target or an assertion of cooling
        cooled = [_state(pid) for pid in identities.values()]
        resources_cooled = _resources()
        assert not any(item['running'] for item in at_return), (mode, at_return)
        assert all(item['state'] == 'absent' for item in cooled), (mode, cooled)
        assert outcome.status == {'success': 'pass', 'cancel': 'real_fail', 'timeout': 'timeout'}[mode]
        trigger = cancel.requested_at if cancel is not None else runner.termination_started_at
        artifacts = list((work / 'artifacts').glob('*'))
        observations.append({
            'case': mode, 'status': outcome.status, 'exit_code': outcome.exit_code,
            'elapsed_ms': round((returned - started) * 1000, 3),
            'cancel_requested_to_return_ms': (round((returned - cancel.requested_at) * 1000, 3)
                                               if cancel is not None and cancel.requested_at is not None else None),
            'termination_started_to_return_ms': (round((returned - runner.termination_started_at) * 1000, 3)
                                                 if runner.termination_started_at is not None else None),
            'trigger_observed': trigger is not None,
            'process_states_at_return': at_return, 'process_states_after_200ms': cooled,
            'resources_before': at_start, 'resources_after_reap': after_reap,
            'resources_after_200ms': resources_cooled,
            'output_bytes': outcome.output_bytes,
            'artifact_bytes': sum(path.stat().st_size for path in artifacts),
            'artifact_count': len(artifacts),
        })
    result = {
        'schema': 'sqwidix.a25.local-process-profile.v1', 'cases': observations,
        'resources_before_series': before, 'resources_after_series': _resources(),
        'scope': 'three synthetic VerificationRunner commands; Linux process-local subreaper; no network or model',
        'limits': '200ms is an observation interval; PSS/RSS are for this profiling process, not Desktop or peak tree memory',
        'journal_bytes': sum(path.stat().st_size for path in root.rglob('*.jsonl')),
        'artifact_bytes': sum(row['artifact_bytes'] for row in observations),
    }
    output = root / 'profile.json'
    with output.open('x', encoding='utf-8') as file:
        os.chmod(output, 0o600)
        json.dump(result, file, ensure_ascii=False, indent=2)
        file.write('\n')
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output_dir', type=Path, help='new private directory for the fixture evidence')
    args = parser.parse_args()
    result = measure(args.output_dir.resolve())
    print(json.dumps({'profile': str(args.output_dir / 'profile.json'),
                      'cases': [{'case': row['case'], 'status': row['status'], 'elapsed_ms': row['elapsed_ms'],
                                 'cancel_requested_to_return_ms': row['cancel_requested_to_return_ms'],
                                 'remaining': [p for p in row['process_states_after_200ms'] if p['state'] != 'absent']}
                                for row in result['cases']]}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
