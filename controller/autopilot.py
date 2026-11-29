#!/usr/bin/env python3
"""HARNESS single-slot controller: durable attempts, pytest gates, bounded rate waits.
Existing package attempts/reports are immutable evidence, not permission to replay unknowns.
"""
from __future__ import annotations
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

BASE = pathlib.Path('/srv/harness-autopilot')
LIVE = pathlib.Path('/srv/harness-work/harness-base')
AGENT_HOME = BASE / 'home'
LOGS = BASE / 'logs'
BACKLOG = BASE / 'backlog.json'
STATE = BASE / 'state.json'
PREAMBLE = BASE / 'preamble.txt'
LAWS = BASE / 'LAWS.md'
VENV_PY = str(LIVE / '.venv/bin/python')
OPENCODE = '/usr/local/bin/opencode'
MODEL = os.environ.get('HARNESS_MODEL', 'own/hy4-flash')
WORKTIMEOUT = int(os.environ.get('HARNESS_WORKTIMEOUT', '7200'))
MAX_ATTEMPTS = 2
MAX_RATE_REJECTS = 4
RATE_WINDOW = 6 * 3600
GIT_ENV = {'GIT_AUTHOR_NAME': 'harness-autopilot', 'GIT_AUTHOR_EMAIL': 'autopilot@swarmdeck.local',
           'GIT_COMMITTER_NAME': 'harness-autopilot', 'GIT_COMMITTER_EMAIL': 'autopilot@swarmdeck.local'}
SUITES = {}


def now():
 return datetime.now(timezone.utc).isoformat(timespec='seconds')


def read_json(path, default=None):
 try:
  return json.loads(path.read_text(encoding='utf-8'))
 except FileNotFoundError:
  return default
 # Corrupt existing state is never silently replaced by a new state.


def write_json(path, value):
 path.parent.mkdir(parents=True, exist_ok=True)
 tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
 with tmp.open('x', encoding='utf-8') as stream:
  json.dump(value, stream, ensure_ascii=False, indent=1)
  stream.flush()
  os.fsync(stream.fileno())
 tmp.replace(path)
 fd = os.open(path.parent, os.O_DIRECTORY)
 try:
  os.fsync(fd)
 finally:
  os.close(fd)


def log(line):
 LOGS.mkdir(parents=True, exist_ok=True)
 with (LOGS / 'autopilot.log').open('a', encoding='utf-8') as stream:
  stream.write(f'{now()} {line}\n')


def run(argv, *, cwd=None, timeout=300, env=None):
 full_env = os.environ.copy()
 full_env.update(GIT_ENV)
 if env:
  full_env.update(env)
 return subprocess.run(argv, cwd=cwd, timeout=timeout, capture_output=True, text=True, env=full_env)


def git(*args, cwd=LIVE, timeout=300):
 return run(['git', '-c', 'safe.directory=*', *args], cwd=cwd, timeout=timeout)


def checked_git(*args, cwd=LIVE):
 result = git(*args, cwd=cwd)
 if result.returncode:
  raise RuntimeError('git ' + args[0] + ': ' + result.stderr[-1500:])
 return result.stdout.rstrip('\n')


def sha(path):
 return hashlib.sha256(path.read_bytes()).hexdigest()


def pid_alive(pid):
 try:
  os.kill(pid, 0)
  return True
 except OSError:
  return False


def node_busy():
 """Считаем только СВОИ opencode (cwd внутри /srv/work/harness-*).

 На хосте живут несколько лент: main-рой (каталоги /srv/work-roy), игра и harness.
 Общий счётчик по /proc заставлял ленты блокировать друг друга. Порог тоже
 вычисляется сам: четыре процесса на агента (opencode + дети), но не меньше 4.
 HARNESS_MAX_OPENCODE — аварийный ручной потолок.
 """
 n = 0
 for d in pathlib.Path('/proc').glob('[0-9]*'):
  try:
   if 'opencode' not in (d / 'comm').read_text().lower():
    continue
   cwd = os.readlink(d / 'cwd')
  except OSError:
   continue
  if cwd.startswith('/srv/work/harness-'):
   n += 1
 cap = os.environ.get('HARNESS_MAX_OPENCODE')
 limit = int(cap) if cap else max(4, max_slots() * 4)
 return n >= limit

def runtime_env(worktree):
 root = BASE / 'runtime' / hashlib.sha256(str(worktree).encode()).hexdigest()[:16]
 env = {'HOME': str(AGENT_HOME), 'XDG_CONFIG_HOME': str(AGENT_HOME / '.config'),
        'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8',
        'XDG_CACHE_HOME': str(root / 'cache'), 'XDG_DATA_HOME': str(root / 'data'),
        'HARNESS_RUN': '1'}
 for name in ('XDG_CACHE_HOME', 'XDG_DATA_HOME'):
  pathlib.Path(env[name]).mkdir(parents=True, exist_ok=True)
 return env


def limited(argv, *, cwd, timeout):
 unit = 'game-check-' + uuid.uuid4().hex[:12]
 return run(['systemd-run', '--scope', '--quiet', '--unit', unit,
             '--property=CPUQuota=150%', '--property=MemoryMax=2G', '--property=TasksMax=128',
             'timeout', str(timeout), *argv], cwd=cwd, timeout=timeout + 15, env=runtime_env(cwd))


ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')

def fatal_lines(output, suite=''):
 lines = ANSI.sub('', output).splitlines()
 fatal = []
 allowed = set()
 if suite == 'run.gd':
  for i, line in enumerate(lines):
   if re.fullmatch(r'ERROR: InputMap already has action "(?:move_left|move_right|move_up|move_down|run|jump)"\.', line.strip()):
    if i + 1 < len(lines) and lines[i + 1].strip() == 'at: add_action (core/input/input_map.cpp:119)':
     allowed.add(i)
 for i, line in enumerate(lines):
  if re.search(r'(?:\bERROR:|SCRIPT ERROR:|Parse Error:|Compile Error:|^FAIL:|Failed loading|Could not resolve)', line) and i not in allowed:
   fatal.append(line)
 return fatal


def suite_result(output, rc, suite):
 if rc != 0:
  return False, f'{suite}: rc={rc}\n' + output[-3500:]
 errors = fatal_lines(output, suite)
 if errors:
  return False, f'{suite}: runtime/import/compiler error\n' + '\n'.join(errors)[-3500:]
 matches = re.findall(r'(\d+)\s+checks,\s*(\d+)\s+failures', output)
 matches += re.findall(r'проверок\s+(\d+),\s*провалено\s+(\d+)', output)
 if len(matches) != 1:
  return False, f'{suite}: expected exactly one completed summary, got {len(matches)}'
 checks, failures = map(int, matches[0])
 if checks < (34 if suite == 'run.gd' else 1) or failures:
  return False, f'{suite}: {checks} checks, {failures} failures'
 return True, f'{suite}: {checks} checks, 0 failures'


def prepare(worktree, evidence):
 evidence.mkdir(parents=True, exist_ok=True)
 if not pathlib.Path(VENV_PY).is_file():
  return False, 'harness venv missing: ' + VENV_PY
 if not (worktree / 'harness' / 'src').is_dir():
  return False, 'worktree has no harness/src/'
 return True, 'harness pytest env OK'


def required_suites(pkg, worktree):
 return list(pkg.get('tests', ['tests/']))


def gate(worktree, pkg=None, evidence=None):
 pkg = pkg or {'id': 'H01'}
 evidence = evidence or BASE / 'verification' / ('gate-' + uuid.uuid4().hex)
 ok, note = prepare(worktree, evidence)
 notes = [note]
 results = []
 if ok:
  test_paths = required_suites(pkg, worktree)
  cmd = ['env', 'PYTHONPATH=' + str(worktree / 'harness' / 'src'), VENV_PY, '-m', 'pytest', '-q',
         '--timeout=120', *test_paths,
         '--ignore=harness/tests/test_offline_worker.py', '--ignore=harness/tests/test_persistent_worker.py',
         '--ignore-glob=*test_desktop_bridge_protocol.py',
         '-k', 'not cancel_does_not_sync_publish and not cancel_during_heartbeat_finalizer']
  try:
   r = limited(cmd, cwd=worktree, timeout=400)
   output = (r.stdout or '') + (r.stderr or '')
   (evidence / 'pytest.log').write_text(output, encoding='utf-8')
   passed = r.returncode == 0
   m = re.search(r'(\d+ passed[^\n]*)', output)
   summary = 'pytest: rc=%s, %s' % (r.returncode, m.group(1) if m else output[-200:].replace('\n', ' '))
   results.append({'suite': 'pytest', 'rc': r.returncode, 'passed': passed, 'summary': summary,
                   'log_sha256': sha(evidence / 'pytest.log')})
   notes.append(summary)
   ok = passed
  except subprocess.TimeoutExpired:
   ok = False
   notes.append('pytest: timeout')
 write_json(evidence / 'gate.json', {'time': now(), 'worktree': str(worktree), 'package': pkg['id'],
                                    'ok': ok, 'results': results, 'notes': notes})
 return ok, '\n'.join(notes)


def changed_files(worktree, base_commit=None):
 names = set()
 if base_commit:
  names.update(checked_git('diff', '--name-only', base_commit, cwd=worktree).splitlines())
 status = checked_git('status', '--porcelain', cwd=worktree)
 names.update(line[3:].strip().strip('"') for line in status.splitlines() if line)
 return {f for f in names if f not in ('REPORT.md', 'REJECT.md') and not f.startswith('.godot/')
         and not f.endswith(('.import', '.uid'))}


def pkg_report(worktree, pkg_id='', requires_diff=True, base_commit=None):
 p = worktree / 'REPORT.md'
 if not p.is_file():
  return False, False, ''
 text = p.read_text(encoding='utf-8', errors='replace')
 markers = re.findall(r'^AUTOPILOT_PACKAGE:\s*(\S+)\s*$', text, re.M)
 verdicts = re.findall(r'^AUTOPILOT_VERDICT:\s*(\S+)\s*$', text, re.M)
 marker = markers == [pkg_id] if pkg_id else len(markers) == 1
 headers = ('Что сделано (по пунктам задания)', 'Полный список созданных и изменённых файлов',
            'Команды проверки и их итог', 'Что не вышло и почему')
 bodies = {}
 for match in re.finditer(r'^## ([^\n]+)\n(.*?)(?=^## |\Z)', text, re.M | re.S):
  bodies[match[1]] = match[2].strip()
 filled = all(any(h.startswith(prefix) and len(body) >= 12 and 'в процессе' not in body.lower()
                  for h, body in bodies.items()) for prefix in headers)
 numbers = bool(re.search(r'\d+\s*(?:checks|проверок|passed|failed|падений)', text, re.I))
 verdict = marker and verdicts == ['PASS'] and len(text) >= 1200 and filled and numbers
 if requires_diff and not changed_files(worktree, base_commit):
  verdict = False
 return marker, bool(verdict), text


def preserve(worktree, dest):
 dest.mkdir(parents=True, exist_ok=True)
 for name in ('REPORT.md', 'REJECT.md'):
  src = worktree / name
  if src.is_file():
   target = dest / name
   if target.exists():
    if target.read_bytes() != src.read_bytes():
     raise RuntimeError('refusing to replace archived ' + name)
   else:
    shutil.copy2(src, target)


ROLE_MAP = {'coder': 'development/backend-engineer', 'backend': 'development/backend-engineer',
            'frontend': 'development/frontend-engineer', 'fixer': 'development/fixer',
            'integrator': 'development/integrator', 'reviewer': 'verification/reviewer',
            'qa': 'verification/qa-engineer', 'qa-runner': 'verification/qa-engineer',
            'security': 'verification/security-auditor', 'researcher': 'research/researcher',
            'implementer': 'research/implementer', 'librarian': 'memory/librarian'}


def role_prompt(role):
 """Промпт роли из папки roles/ (секция ## Промпт). Не «ты крутой программист», а инструменты/практики."""
 rel = ROLE_MAP.get(str(role or 'coder'), 'development/backend-engineer')
 f = BASE / 'roles' / (rel + '.md')
 if not f.exists():
  return ''
 txt = f.read_text()
 if '## Промпт' in txt:
  seg = txt.split('## Промпт', 1)[1]
  seg = seg.split('\n## ', 1)[0].strip()
  return '\n# РОЛЬ (' + rel.split('/')[-1] + ')\n' + seg
 return ''


def build_prompt(pkg):
 parts = [PREAMBLE.read_text(), LAWS.read_text(), role_prompt(pkg.get('role')), '\n\n# ЗАДАЧА ' + pkg['id'] + ': ' + pkg['title'], pkg['prompt']]
 parts.append('\nУсловия приёмки:\n' + '\n'.join('- ' + a for a in pkg['acceptance']))
 if pkg.get('repair_context'):
  parts.append('\n# Адресный новый ремонт, НЕ replay прежнего вызова\n' + pkg['repair_context'])
 parts.append('\nОкружение harness подготовлено (venv + pytest). Не копируй PASS из старого отчёта. '
              'Исходные FAIL/отчёты сохранены; текущий REPORT.md обновляй только собственными фактическими проверками. '
              'Не используй --continue, не запускай другие агенты.\nПроверки: pytest (PYTHONPATH=src), тесты в tests/. ')
 parts.append('\nREPORT.md: разделы ## Что сделано (по пунктам задания), ## Полный список созданных и изменённых файлов, '
              '## Точки подключения (файл, функция), ## Команды проверки и их итог (дословно, с числами), '
              '## Что не вышло и почему. Строки AUTOPILOT_PACKAGE: ' + pkg['id'] + ' и AUTOPILOT_VERDICT: PASS или FAIL. '
              'Тесты не ослаблять; при неуспехе укажи FAIL. Не коммить и не сливать в LIVE/main, не откатывай сохранённую работу; коммит в СВОЮ ветку autopilot/<ID> разрешён и при разрешении конфликта обязателен.')
 return '\n'.join(parts)


def ensure_worktree(pkg):
 branch = 'autopilot/' + pkg['id']
 w = pathlib.Path('/srv/work/harness-' + pkg['id'].lower())
 if w.is_dir() and (w / '.git').exists():
  actual = checked_git('symbolic-ref', '--short', 'HEAD', cwd=w)
  if actual != branch:
   raise RuntimeError('worktree branch mismatch')
  return w, branch
 if git('rev-parse', '--verify', '--quiet', branch).returncode == 0:
  checked_git('worktree', 'add', str(w), branch)
 else:
  checked_git('worktree', 'add', '-b', branch, str(w))
 preserve(w, BASE / 'inherited-reports' / (pkg['id'] + '-' + uuid.uuid4().hex))
 # No inherited report is deleted; exact package marker gates prevent stale acceptance.
 return w, branch


def launch(pkg, state):
 if node_busy():
  raise RuntimeError('resource admission: another OpenCode task on this node')
 if os.getloadavg()[0] > (os.cpu_count() or 4) * 1.5:
  raise RuntimeError('resource admission: host load exceeds four cores')
 available = int(next(line.split()[1] for line in pathlib.Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:')))
 if available < 2_000_000:
  raise RuntimeError('resource admission: less than 2GB available')
 w, branch = ensure_worktree(pkg)
 current = state['packages'].setdefault(pkg['id'], {})
 attempt_id = pkg['id'].lower() + '-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
 folder = BASE / 'attempts' / attempt_id
 preserve(w, folder / 'before')
 ok, prep_note = prepare(w, folder / 'prep')
 if not ok:
  raise RuntimeError(prep_note)
 prompt = build_prompt(pkg)
 (folder / 'prompt.txt').write_text(prompt, encoding='utf-8')
 outcome, logfile = folder / 'outcome.json', folder / 'opencode.jsonl'
 entry = {'id': pkg['id'], 'attempt_id': attempt_id, 'worktree': str(w), 'branch': branch,
          'log': str(logfile), 'outcome': str(outcome), 'started_at': now(),
          'attempts': int(current.get('attempts', 0)),
          'dispatch': int(current.get('dispatches', 0)) + 1,
          'base_commit': checked_git('rev-parse', 'HEAD', cwd=w)}
 # Durable reservation before launching. A crash in this gap is HOLD, never automatic replay.
 state['running'] = entry
 current.update(status='starting', dispatches=entry['dispatch'], resume=False)
 current.setdefault('history', []).append(dict(entry, event='reserved'))
 write_json(STATE, state)
 env = os.environ.copy()
 env.update(runtime_env(w))
 scope = 'harness-agent-' + attempt_id
 with logfile.open('x', encoding='utf-8') as stream:
  p = subprocess.Popen(['systemd-run', '--scope', '--quiet', '--unit', scope,
      '--property=CPUQuota=' + os.environ.get('HARNESS_CPU_QUOTA', '100%'),
      '--property=MemoryMax=' + os.environ.get('HARNESS_MEM_MAX', '3G'),
      '--property=TasksMax=128',
      '/usr/bin/python3', '-I', '-B', '/opt/harness-autopilot/harness_runner.py', str(outcome),
      str(folder / 'retry.json'), str(WORKTIMEOUT), OPENCODE, 'run', '--format', 'json',
      '--auto', '--agent', 'build', '--model', MODEL, prompt], cwd=w, env=env,
      stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
 entry.update(pid=p.pid, scope=scope)
 current.update(status='running', last_error=None)
 write_json(STATE, state)
 log('launch ' + attempt_id + ' pid=' + str(p.pid))
 return entry


def terminal_evidence(path):
 """Only an error-only JSON run can authorize another 429 request. Unknown is HOLD."""
 events, errors, bad = [], [], False
 try:
  lines = path.read_text(encoding='utf-8').splitlines()
 except OSError:
  return {'kind': 'unknown'}
 for line in lines:
  if not line.strip():
   continue
  try:
   o = json.loads(line)
  except ValueError:
   bad = True
   continue
  if not isinstance(o, dict):
   bad = True
   continue
  if 'type' not in o:
   # The installed common wrapper emits its one-line completion receipt to stderr.
   if not (set(o) <= {'reason', 'attempt_count'} and isinstance(o.get('reason'), str)):
    bad = True
   continue
  events.append(o)
  if o.get('type') == 'error':
   errors.append(o)
 if not bad and len(events) == 1 and len(errors) == 1:
  data = errors[0].get('error', {}).get('data', {})
  if data.get('statusCode') == 429:
   delay = str(data.get('responseHeaders', {}).get('retry-after', '300'))
   return {'kind': 'rate_reject', 'retry_after': int(delay) if delay.isdecimal() else 300}
 stopped = any(o.get('type') == 'step_finish' and o.get('part', {}).get('reason') == 'stop' for o in events)
 receipt_ok = False
 for line in lines:
  if line.strip().startswith('{'):
   try:
    r = json.loads(line)
   except ValueError:
    continue
   if isinstance(r, dict) and 'type' not in r and r.get('reason') == 'success':
    receipt_ok = True
 transient = any(
  str(err.get('error', {}).get('data', {}).get('statusCode')) in _TRANSIENT
  or any(t in str(err.get('error', {}).get('data', {}).get('message', '')).lower() for t in _TRANSIENT)
  for err in errors)
 if stopped and receipt_ok and not bad and transient:
  return {'kind': 'completed', 'transient_error_ignored': True}
 if bad or errors:
  return {'kind': 'unknown'}
 if stopped:
  return {'kind': 'completed'}
 return {'kind': 'unknown'}


# Retry только 5xx/сеть/таймауты. 402/404/quota — не transient (падают сразу с реальной причиной).
_TRANSIENT = ("502", "503", "504", "socket", "connection", "timed out", "timeout",
              "econnreset", "fetch failed", "overloaded", "disconnect", "stream error",
              "non-complete model outcome", "missing durable terminal outcome")
_NON_TRANSIENT = ("402", "404", "unknown model", "quota", "insufficient", "payment",
                  "invalid_api_key", "accessdenied", "belongs to provider")


def _is_transient(text):
 low = str(text or "").lower()
 if any(m in low for m in _NON_TRANSIENT):
  return False
 return any(m in low for m in _TRANSIENT)


def ensure_schema(packages):
 """Авто-починка схемы пакета: заполняем недостающие поля, чтобы не падать в environment_hold."""
 for pkg in packages:
  if not pkg.get('prompt'):
   pkg['prompt'] = (pkg.get('goal', '') + '\n\n' + pkg.get('spec', '')).strip() or pkg.get('title', '')
  if not pkg.get('acceptance'):
   pkg['acceptance'] = [pkg.get('goal') or pkg.get('title', ''), 'Тесты зелёные; отчёт REPORT.md с маркером и вердиктом']
  if not pkg.get('tests'):
   pkg['tests'] = ['harness/tests/']
  if not pkg.get('zone'):
   pkg['zone'] = 'harness'
  if not pkg.get('role'):
   pkg['role'] = 'coder'


def rate_wait(current, evidence, clock=None):
 clock = time.time() if clock is None else clock
 if _is_transient(evidence):
  current.update(status='cooldown', next_attempt_at=clock + 60, rate_rejects=0, rate_first_at=clock,
                 last_error='5xx/stream drop; auto-retry in 60s')
  return
 count = int(current.get('rate_rejects', 0)) + 1
 first = float(current.get('rate_first_at', clock))
 current.update(rate_rejects=count, rate_first_at=first)
 if count >= MAX_RATE_REJECTS or clock - first >= RATE_WINDOW:
  current.update(status='rate_hold', last_error='finite 429 budget exhausted; requires fresh operator review')
 else:
  delay = max(min(int(evidence.get('retry_after', 300)), 3600), min(300 * 2 ** (count - 1), 3600))
  current.update(status='cooldown', next_attempt_at=clock + delay,
                 last_error='proven terminal HTTP429/no partial; bounded cooldown ' + str(delay) + 's')


def test_integrity(worktree, base):
 diff = checked_git('diff', '--no-ext-diff', '--unified=0', base, '--', 'tests', cwd=worktree)
 if any(line.startswith('-') and not line.startswith('---') for line in diff.splitlines()):
  raise RuntimeError('existing test lines removed/changed; manual review required')


JOURNAL_PATHS = ("dontdo/imdontdothis.md", "dontdo/ЗАПРЕТЫ.md", "docs/")


def auto_resolve_journals(integration):
    """Append-only журналы конфликтуют при EVERY merging agent.
    Обе стороны —records, обе верны: берём обе и помечаем resolved.
    Код-конфликты НЕ трогаем — они остаются на человека.
    """
    import re
    out = checked_git("diff", "--name-only", "--diff-filter=U", cwd=integration).splitlines()
    journals = [f for f in out if any(f.startswith(j) for j in JOURNAL_PATHS)]
    other = [f for f in out if f not in journals]
    if not journals or other:
        return False
    marker = re.compile(r"^<<<<<<< HEAD\n(.*?)^=======\n(.*?)^>>>>>>> [^\n]*\n", re.M | re.S)
    def both(m):
        return m.group(1).rstrip("\n") + "\n" + m.group(2).rstrip("\n") + "\n"
    for rel in journals:
        fp = integration / rel
        if not fp.is_file():
            continue
        text = fp.read_text(encoding="utf-8", errors="replace")
        if "<<<<<<<" not in text:
            continue
        new, n = marker.subn(both, text)
        if "<<<<<<<" in new:
            continue
        fp.write_text(new, encoding="utf-8")
        git("add", "--", rel, cwd=integration)
    return True


def commit_and_merge(entry, pkg=None):
 pkg = pkg or {'id': entry['id']}
 w = pathlib.Path(entry['worktree'])
 folder = BASE / 'attempts' / entry['attempt_id']
 preserve(w, folder / 'final')
 test_integrity(w, entry['base_commit'])
 # Зависший merge в LIVE (чаще всего — конфликт append-only dontdo-журнала)
 # блокировал ВСЕ последующие пакеты: "live has external changes" → hold.
 # Если грязен только журнал, до merges его надо завершить, а не hold'ить.
 if (LIVE / '.git/MERGE_HEAD').exists():
  unmerged = checked_git('diff', '--name-only', '--diff-filter=U', cwd=LIVE).splitlines()
  journals = [f for f in unmerged if any(f.startswith(j) for j in JOURNAL_PATHS)]
  if unmerged and len(journals) == len(unmerged):
   import re as _re
   marker = _re.compile(r"^<<<<<<< HEAD\n(.*?)^=======\n(.*?)^>>>>>>> [^\n]*\n", _re.M | _re.S)
   both = lambda m: m.group(1).rstrip("\n") + "\n" + m.group(2).rstrip("\n") + "\n"
   for rel in journals:
    fp = LIVE / rel
    if not fp.is_file(): continue
    text = fp.read_text(encoding='utf-8', errors='replace')
    new, n = marker.subn(both, text)
    if n and "<<<<<<<" not in new:
     fp.write_text(new, encoding='utf-8')
     git('add', '--', rel, cwd=LIVE)
   if not checked_git('diff', '--name-only', '--diff-filter=U', cwd=LIVE).strip():
    git('-c', 'user.name=harness-autopilot', '-c', 'user.email=autopilot@swarmdeck.local',
        'commit', '--no-edit', cwd=LIVE)
 porcelain = checked_git('status', '--porcelain', cwd=LIVE)
 real = [ln for ln in porcelain.splitlines() if not any(a in ln for a in ('__pycache__', '.egg-info', '.pyc'))]
 if real:
  raise RuntimeError('live has external changes: preserve and HOLD, never snapshot others')
 live_head = checked_git('rev-parse', 'HEAD', cwd=LIVE)
 checked_git('add', '-A', cwd=w)
 # Reports are copied to append-only attempt evidence, not product commits.
 checked_git('reset', '--', 'REPORT.md', 'REJECT.md', cwd=w)
 # Гейт-артефакты pytest (.distgate-*) — выходы прогонов, не продукт. В LIVE они уже
 # закоммичены старыми пакетами (2843 файла) и дают бинарные конфликты при merge.
 checked_git('reset', '-q', '--', ':(glob).distgate-artifacts/**',
             ':(glob).distgate-verify/**', cwd=w)
 git('reset', '-q', '--', ':(glob)**/__pycache__/**', ':(glob)**/*.pyc', ':(glob)**/*.egg-info/**', cwd=w)
 if checked_git('diff', '--cached', '--name-only', cwd=w):
  checked_git('commit', '-m', 'harness-autopilot: ' + entry['id'], cwd=w)
 candidate = checked_git('rev-parse', 'HEAD', cwd=w)
 git('rm', '-r', '--cached', '--quiet', '--ignore-unmatch', ':(glob)**/__pycache__/**', ':(glob)**/*.pyc', ':(glob)**/*.egg-info/**', cwd=w)
 if checked_git('diff', '--cached', '--name-only', cwd=w):
  checked_git('commit', '--amend', '--no-edit', cwd=w)
  candidate = checked_git('rev-parse', 'HEAD', cwd=w)
 integration = BASE / 'integration' / entry['attempt_id']
 integration.parent.mkdir(exist_ok=True)
 checked_git('worktree', 'add', '--detach', str(integration), live_head)
 merge = git('merge', '--no-ff', '--no-commit', candidate, cwd=integration)
 if merge.returncode and auto_resolve_journals(integration):
  merge = git("commit", "--no-edit", cwd=integration)
  if merge.returncode:
   raise RuntimeError("journal auto-resolve commit failed: " + merge.stderr[-800:])
 elif merge.returncode:
  raise RuntimeError('integration conflict preserved at ' + str(integration) + ': ' + merge.stderr[-1500:])
 ok, note = gate(integration, pkg, folder / 'integrated-gate')
 if not ok:
  raise RuntimeError('integrated candidate failed: ' + note)
 porcelain2 = checked_git('status', '--porcelain', cwd=LIVE)
 real2 = [ln for ln in porcelain2.splitlines() if not any(a in ln for a in ('__pycache__', '.egg-info', '.pyc'))]
 if checked_git('rev-parse', 'HEAD', cwd=LIVE) != live_head or real2:
  raise RuntimeError('live changed during verification; HOLD')
 for _d in list(LIVE.rglob('__pycache__')) + list(LIVE.rglob('*.egg-info')):
  shutil.rmtree(_d, ignore_errors=True)
 checked_git('merge', '--no-ff', candidate, '-m', 'harness-autopilot: ' + entry['id'], cwd=LIVE)
 head = checked_git('rev-parse', 'HEAD', cwd=LIVE)
 receipt = {'package': entry['id'], 'attempt_id': entry['attempt_id'], 'time': now(),
            'candidate': candidate, 'integrated_parent': live_head, 'merged_commit': head,
            'gate': str(folder / 'integrated-gate/gate.json'), 'report_sha256': sha(folder / 'final/REPORT.md')}
 write_json(folder / 'accepted.json', receipt)
 reports = BASE / 'reports'
 reports.mkdir(exist_ok=True)
 target = reports / (entry['id'] + '.md')
 if not target.exists():
  shutil.copy2(folder / 'final/REPORT.md', target)
 return 'verified GAME merge ' + head + '; immutable receipt ' + str(folder / 'accepted.json')


def reconcile(state, packages):
 entry = state.get('running')
 if not entry:
  return None
 pid = int(entry.get('pid', 0))
 if pid and pid_alive(pid):
  return entry['id'] + ': running pid=' + str(pid)
 current = state['packages'].setdefault(entry['id'], {})
 pkg = next((p for p in packages if p['id'] == entry['id']), None)
 outcome = read_json(pathlib.Path(entry.get('outcome', '/nonexistent')), None)
 if not pkg or not outcome or type(outcome.get('exit_code')) is not int:
  current.update(status='hold_unknown', last_error='missing durable terminal outcome; no replay')
  state['running'] = None
  return entry['id'] + ': unknown HOLD'
 evidence = terminal_evidence(pathlib.Path(entry['log']))
 current.setdefault('history', []).append(dict(entry, event='terminal', exit_code=outcome['exit_code'], evidence=evidence, ended_at=now()))
 w = pathlib.Path(entry['worktree'])
 folder = BASE / 'attempts' / entry['attempt_id']
 preserve(w, folder / 'terminal')
 if outcome['exit_code'] != 0 or evidence['kind'] != 'completed':
  # Salvage: готовый REPORT.md с PASS спасаем даже при non-zero exit (агент умер на trailing ECONNRESET/502).
  _m, _v, _ = pkg_report(w, pkg['id'], pkg.get('requires_diff', True), entry['base_commit'])
  if not (_m and _v):
   if evidence['kind'] == 'rate_reject' and outcome['exit_code'] != 0:
    rate_wait(current, evidence)
   else:
    current.update(status='hold_unknown', last_error='non-complete model outcome; no automatic replay')
   state['running'] = None
   return entry['id'] + ': ' + current['status']
 current['attempts'] = int(current.get('attempts', 0)) + 1
 marker, verdict, _ = pkg_report(w, pkg['id'], pkg.get('requires_diff', True), entry['base_commit'])
 ok, note = gate(w, pkg, folder / 'gate') if marker and verdict else (False, 'report missing, FAIL, unfilled, wrong package, or no package diff')
 if ok:
  try:
   merged = commit_and_merge(entry, pkg)
   current.update(status='done', finished_at=now(), last_error=None, notes=note + '\n' + merged,
                  accepted_receipt=str(folder / 'accepted.json'))
  except Exception as exc:
   current.update(status='integration_hold', last_error=str(exc)[-4000:])
 else:
  # A failed implementation is a new repair task, not an implicit replay of tools.
  current.update(status='repair_required', last_error=note[-4000:])
 state['running'] = None
 log('terminal ' + entry['id'] + ' ' + current['status'])
 return entry['id'] + ': ' + current['status']


def host_resources():
 """Фактические ресурсы хоста: ядра, доступная RAM (GiB), текущая загрузка."""
 cores = os.cpu_count() or 2
 info = {}
 for line in pathlib.Path('/proc/meminfo').read_text().splitlines():
  key, _, rest = line.partition(':')
  fields = rest.split()
  if fields:
   try:
    info[key] = int(fields[0])
   except ValueError:
    pass
 total_gb = info.get('MemTotal', 0) / 1_048_576
 avail_gb = info.get('MemAvailable', info.get('MemFree', 0)) / 1_048_576
 try:
  load1 = os.getloadavg()[0]
 except OSError:
  load1 = 0.0
 return cores, total_gb, avail_gb, load1


def max_slots():
 """Авто-лимит параллельных агентов по фактическим ресурсам машины.

 Ручных чисел нет: считаем ядра, реально доступную RAM и уже набранную загрузку.
 Агенты почти всё время ждут ответ модели (сеть), поэтому по CPU допускается
 двухкратная переподписка; ограничителями остаются RAM и текущий load.
 Резерв (2 GiB или 15% RAM) держим для ОС и соседних роёв: на хосте живут
 несколько лент, и они не должны вытеснять друг друга.
 HARNESS_AGENT_GB меняет оценку памяти на агента, HARNESS_MAX_SLOTS — аварийный
 ручной потолок (по умолчанию выключен).
 """
 cores, total_gb, avail_gb, load1 = host_resources()
 per_agent_gb = max(0.25, float(os.environ.get('HARNESS_AGENT_GB', '0.75')))
 reserve_gb = max(2.0, total_gb * 0.15)
 usable_gb = max(0.0, avail_gb - reserve_gb)
 by_ram = int(usable_gb / per_agent_gb)
 by_cpu = max(1, int(cores * 2))
 headroom = cores * 1.5 - load1
 by_load = max(1, int(headroom / 0.5))
 slots = max(1, min(by_ram, by_cpu, by_load))
 override = os.environ.get('HARNESS_MAX_SLOTS')
 if override:
  slots = min(slots, max(1, int(override)))
 return slots

def reconcile_multi(state, packages):
 """Обрабатывает несколько running-записей, переиспользуя одиночный reconcile."""
 running = state.get('running')
 if isinstance(running, dict) and 'id' in running:
  rmap = {running['id']: running}
 elif isinstance(running, dict):
  rmap = dict(running)
 else:
  rmap = {}
 notes = []
 for pid, entry in list(rmap.items()):
  state['running'] = entry
  note = reconcile(state, packages)
  if note:
   notes.append(note)
  if state.get('running') is None:
   rmap.pop(pid, None)
 state['running'] = rmap if rmap else None
 return '; '.join(notes) or None


def recover_states(state, packages):
 """Самолечение харнесса: LLM-агент сам чинит конфликт/ремонт/неопределённость.

 Капов по числу попыток нет — останавливаем только по отсутствию прогресса
 (решение принимает ревьюер/сборка). Контекст ошибки передаётся агенту адресно.
 """
 changed=False
 for pkg in packages:
  c=state["packages"].get(pkg["id"],{})
  st=c.get("status")
  # Ambiguous completion is held until durable evidence resolves it.
  if st not in ("repair_required","environment_hold","integration_hold"):
   continue
  err=str(c.get("last_error") or "")
  if st == "integration_hold":
   if int(c.get("integration_retries", 0)) >= 3:
    c.update(status="hold_unknown",
             last_error="integration_hold после 3 адресных ремонтов; нужен человек: " + str(c.get("last_error") or "")[:1500])
    changed=True
    continue
   c["integration_retries"] = int(c.get("integration_retries", 0)) + 1
   import re as _re
   files=[]
   _m=_re.search(r"/srv/harness-autopilot/integration/([^:\s\"]+)", err)
   if _m:
    try:
     _st=checked_git("status","--porcelain",cwd=BASE / "integration" / _m.group(1))
     files=[ln[3:] for ln in _st.splitlines() if ln[:2] in ("UU","AA","DU","UD","AU","UA")]
    except Exception:
     files=[]
   ctx=("# Адресное решение конфликта слияния — решаешь САМ, не владелец.\n"
        "# ВАЖНО: тебе РАЗРЕШЕНО и ОБЯЗАТЕЛЬНО закоммитить слияние LIVE в СВОЮ ветку.\n"
        "# Запрет LAWS «не коммить/не сливать» относится к LIVE и main — их не трогай. Своя ветка autopilot/<ID> — твоя зона.\n"
        "Сохранённый конфликт: "+err[:600]+"\n"
        + ("Конфликтные файлы: "+", ".join(files)+"\n" if files else "")
        + "Порядок: 1) если в worktree есть незакоммиченные правки — сначала закоммить их.\n"
        "2) Выполни `git merge master` в своём worktree (вливание LIVE в ТВОЮ ветку, не в main).\n"
        "3) Разреши маркеры, сохранив смысл ОБЕИХ сторон; не выбирай сторону слепо.\n"
        "4) `git add -A` и `git commit` в своей ветке. 5) Прогони pytest по tests/.\n"
        "6) В REPORT.md перечисли файлы и объясни решение по каждому.\n"
        "Если конфликт нельзя разрешить без потери смысла — опиши точное препятствие, не коммить.")
  else:
   ctx=("# Адресный ремонт — делаешь САМ.\n"
        "Причина прошлой попытки: "+err[:600]+"\n"
        "Исправь именно её, проверь командой и запиши фактический итог в REPORT.")
  current=str(pkg.get("repair_context") or "")
  if ctx not in current:
   pkg["repair_context"]=(current+"\n"+ctx)[-6000:]
   changed=True
  c.update(status="pending", last_error=None, updated_at=now())
  changed=True
 if changed:
  bl=read_json(BACKLOG)
  bl["packages"]=packages
  write_json(BACKLOG, bl)


def pick(state, packages, clock=None):
 clock = time.time() if clock is None else clock
 done = {k for k, v in state['packages'].items() if v.get('status') == 'done'}
 # Эксклюзивная зона: одновременно не более одного агента на подмодуль —
 # иначе одинаковые файлы конфликтуют при merge (главная причина hold'ов).
 busy_zones = set()
 running = state.get('running') or {}
 running_ids = list(running.keys()) if isinstance(running, dict) else [r.get('id') for r in (running or []) if isinstance(r, dict)]
 by_id = {x['id']: x for x in packages}
 for rid in running_ids:
  rp = by_id.get(rid, {})
  if rp.get('zone'): busy_zones.add(rp['zone'])
 for pkg in packages:
  if pkg.get('zone') and pkg['zone'] in busy_zones:
   continue
  c = state['packages'].get(pkg['id'], {})
  if c.get('status') in ('cooldown', 'rate_hold'):
   if _is_transient(c.get('last_error', '')) or c.get('status') == 'rate_hold':
    if c.get('status') == 'rate_hold' and not _is_transient(c.get('last_error', '')):
     continue
    c.update(status='pending', last_error=None, rate_rejects=0, rate_first_at=None)
   elif clock - float(c.get('rate_first_at', clock)) >= RATE_WINDOW:
    c.update(status='rate_hold', last_error='429 recovery window expired; no automatic replay')
    continue
   elif float(c.get('next_attempt_at', clock + 1)) > clock:
    continue
  elif c.get('status') not in (None, 'pending'):
   continue
  if all(dep in done for dep in pkg.get('depends_on', [])):
   return pkg
 return None


def disk_admission_slots(requested):
 reserve_bytes = 12 * 1024 ** 3
 bytes_per_slot = 1024 ** 3
 reserve_inodes = 100000
 inodes_per_slot = 10000
 roots = (BASE, LIVE, pathlib.Path('/srv/work'),
          pathlib.Path(os.environ.get('TMPDIR') or '/tmp'))
 mounts = {}
 available = max(0, requested)
 try:
  for root in roots:
   device = root.stat().st_dev
   if device in mounts:
    continue
   fs = os.statvfs(root)
   free_bytes = fs.f_bavail * fs.f_frsize
   free_inodes = fs.f_favail
   mount_slots = min(max(0, (free_bytes - reserve_bytes) // bytes_per_slot),
                     max(0, (free_inodes - reserve_inodes) // inodes_per_slot))
   available = min(available, mount_slots)
   mounts[device] = f'{root} free_gib={free_bytes / 1024 ** 3:.2f} free_inodes={free_inodes}'
 except OSError as exc:
  return 0, f'disk probe failed: {exc}'
 reason = 'disk slots=' + str(available) + ' ' + ' '.join(mounts.values())
 if (LIVE / '.git' / 'MERGE_HEAD').exists():
  return 0, reason + ' admission paused: incomplete LIVE merge'
 return available, reason


def emit_swarm_overview(base_dir, state, packages):
 """Пишет атомарный view.json через SwarmNarrator и проверяет зависших воркеров через SwarmMonitor."""
 from pathlib import Path
 try:
  from harness.swarm_monitor import MemberState, SwarmMonitor, SwarmNarrator
 except ImportError:
  return
 rmap = state.get('running') or {}
 if isinstance(rmap, dict) and 'id' in rmap:
  rmap = {rmap['id']: rmap}
 member_list = []
 now_ts = time.time()
 for pid_key, entry in (rmap.items() if isinstance(rmap, dict) else []):
  if not isinstance(entry, dict):
   continue
  log_path = Path(entry.get('log', ''))
  last_ts = log_path.stat().st_mtime if log_path.exists() else now_ts
  member_list.append(MemberState(
      name=pid_key,
      role='worker',
      state='working',
      last_activity_ts=last_ts,
  ))
 if member_list:
  monitor = SwarmMonitor(stuck_threshold_s=600.0)
  alert = monitor.evaluate(member_list, [], now_ts=now_ts)
  if alert is not None:
   log(f'swarm_monitor alert: {alert.target} ({alert.kind}) — {alert.reason}')
 counts = {}
 for v in (state.get('packages') or {}).values():
  s = v.get('status', 'pending')
  counts[s] = counts.get(s, 0) + 1
 view = SwarmNarrator.build_view(
     headline=f'autopilot ({len(packages)} packages)',
     members=member_list,
     posts=[],
     goal_title=f'autopilot: {", ".join(f"{k}={v}" for k, v in sorted(counts.items()))}',
     now_ts=now_ts,
 )
 SwarmNarrator.write_view_atomic(base_dir / 'view.json', view)


def main():
 BASE.mkdir(parents=True, exist_ok=True)
 LOGS.mkdir(exist_ok=True)
 with (BASE / '.lock').open('a') as lock:
  try:
   fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
  except BlockingIOError:
   print(json.dumps({'ok': False, 'reason': 'already running'}))
   return 0
  packages = read_json(BACKLOG)['packages']
  ensure_schema(packages)
  state = read_json(STATE)
  recover_states(state, packages)
  if not isinstance(state, dict) or not isinstance(state.get('packages'), dict):
   raise RuntimeError('missing/invalid state: refusing to create or replay')
  note = reconcile_multi(state, packages)
  # Авто-масштабирование: запускаем до max_slots() параллельных агентов по CPU/RAM.
  running = state.get('running')
  rmap = ({running['id']: running} if isinstance(running, dict) and 'id' in running else dict(running or {}))
  slots, disk_note = disk_admission_slots(max_slots())
  log('slots ' + str(slots) + ' cores=' + str(os.cpu_count()) +
      ' avail=' + str(round(host_resources()[2], 1)) + 'GB' +
      ' load=' + str(round(host_resources()[3], 2)) + ' ' + disk_note)
  while len(rmap) < slots:
   pkg = pick(state, packages)
   if not pkg or pkg['id'] in rmap:
    break
   try:
    entry = launch(pkg, state)
    rmap[pkg['id']] = entry
    state['packages'].setdefault(pkg['id'], {})['status'] = 'running'
    note = (note or '') + '; launched ' + pkg['id']
   except Exception as exc:
    c = state['packages'].setdefault(pkg['id'], {})
    if str(exc).startswith('resource admission:'):
     c.update(status='cooldown', next_attempt_at=time.time() + 180, last_error=str(exc))
    else:
     c.update(status='environment_hold', last_error=str(exc)[-4000:])
    note = (note or '') + '; ' + str(exc)
    break
  state['running'] = rmap if rmap else None
  state['updated_at'] = now()
  write_json(STATE, state)
  emit_swarm_overview(BASE, state, packages)
  counts = {}
  for v in state['packages'].values():
   s = v.get('status', 'pending')
   counts[s] = counts.get(s, 0) + 1
  print(json.dumps({'ok': True, 'note': note or 'no action', 'running': state.get('running'), 'counts': counts}, ensure_ascii=False))
 return 0


if __name__ == '__main__':
 raise SystemExit(main())
