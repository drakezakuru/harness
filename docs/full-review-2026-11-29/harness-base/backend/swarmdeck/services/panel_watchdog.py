"""Run-private panel watchdog (stdlib only, no backend/database initialization).

``PanelWatchdog(root=DEFAULT_ROOT, driver=None, clock=time.time, notify=None,
control=None)`` exposes ``run_once()`` and read-only ``observe()``. ``control``
is an injectable trusted controller module with its pinned ``v`` supervisor;
``driver`` supplies service_state(unit), start_service(unit), show(active).
Only run_once loads trusted controller code/config. Observation never does.

Overseer row: name='panel-redesign'; state=ok|waiting|blocked|dead|stale|done|
unknown; note is bounded diagnostic context; alive means a controller or worker
is observed active (not a PID claim); log_age_s=-1 when unavailable;
changed_files counts saved candidate paths; done means main AND aux completed;
log_size is bytes (0 if absent); guard_age_s is seconds since the last persisted
watchdog tick (None before the first). ``aux`` adds compact lane health.

run_once/run_guarded return an action dictionary. notify(text) may return True
or None for delivery, False for failure, or raise. Failed/unavailable delivery
is returned as notification_error and is retried without a delivered cooldown.
Watchdog status/events live in root/watchdog; the independent lock is outside
control at root/watchdog.lock. Controller state recovery holds controller.lock.
Auxiliary state is observed only: its scheduler owns scheduler.lock for life.
The controller remains the only owner of final testing and acceptance.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

DEFAULT_ROOT = "/srv/work/panel-redesign-20261023-1630"
SERVICE = "panel-redesign-20261023-controller.service"
AUX_SERVICE = "panel-redesign-20261023-aux-scheduler.service"
GUARD_SILENT_AFTER = 20 * 60
STALE_LOG_AFTER = 90 * 60
REALERT_AFTER = 6 * 3600
MAX_SERVICE_RESTARTS_PER_HOUR = 3
MAX_RECOVERIES_2H = 4
MAX_RECOVERIES_TOTAL = 12
LIVE = frozenset(("active", "activating", "reloading", "deactivating"))
DEAD = frozenset(("inactive", "failed"))
LIFECYCLE_REASONS = frozenset((
    "MainPID disappeared",
    "MainPID repeatedly missing without terminal proof",
))


class EvidenceError(Exception):
    """An engineering recovery precondition was not established."""


def _encoded(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _read(path, limit=8 * 1024**2):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise EvidenceError("invalid regular evidence file")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise EvidenceError("evidence exceeds read bound")
        return data


def _json(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise EvidenceError("duplicate evidence key")
            result[key] = value
        return result
    result = json.loads(_read(path), object_pairs_hook=unique)
    if not isinstance(result, dict):
        raise EvidenceError("expected evidence object")
    return result


def _atomic(path, data):
    temp = path.with_name(path.name + f".tmp-{os.getpid()}-{time.monotonic_ns()}")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(_encoded(data) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temp.exists():
            temp.unlink()


def _open_lock(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    stream = os.fdopen(fd, "a")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise EvidenceError("invalid lock file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        stream.close()
        raise
    return stream


def load_controller(root):
    """Load only this run's root-owned code, without sys.path/bytecode writes."""
    folder = Path(root) / "control"
    for path in (Path(root), folder, folder / "verified_supervisor.py", folder / "controller.py"):
        for node in (path, *path.parents):
            info = node.lstat()
            if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise EvidenceError("untrusted controller source")
    suffix = _digest(str(root).encode())[:16]
    supervisor = ModuleType("_panel_watchdog_supervisor_" + suffix)
    module = ModuleType("_panel_watchdog_controller_" + suffix)
    supervisor.__file__ = str(folder / "verified_supervisor.py")
    module.__file__ = str(folder / "controller.py")
    bindings = {supervisor.__name__: supervisor, module.__name__: module,
                "verified_supervisor": supervisor}
    previous = {name: sys.modules.get(name) for name in bindings}
    sys.modules.update(bindings)  # dataclasses with postponed annotations inspect sys.modules
    try:
        exec(compile(_read(supervisor.__file__), supervisor.__file__, "exec"), supervisor.__dict__)
        exec(compile(_read(module.__file__), module.__file__, "exec"), module.__dict__)
        if module.ROOT != str(root):
            raise EvidenceError("controller root mismatch")
        return module
    finally:
        for name, value in previous.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


class RealDriver:
    """Bounded, exact systemd observations; no worker launch/stop interface."""

    def service_state(self, unit):
        view = self.show({"unit": unit})
        return view.get("ActiveState", "unknown")

    def show(self, active):
        fields = ("Id,Description,LoadState,ActiveState,SubState,Result,ExecMainCode,"
                  "ExecMainStatus,ExecMainExitTimestampMonotonic,InvocationID,TasksCurrent,"
                  "MainPID,ControlPID,ControlGroup,User")
        result = subprocess.run(["systemctl", "show", active["unit"], "--property=" + fields],
                                capture_output=True, text=True, timeout=15, check=True)
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)

    def start_service(self, unit):
        subprocess.run(["systemctl", "start", unit], capture_output=True, check=True, timeout=45)


class PanelWatchdog:
    def __init__(self, root=DEFAULT_ROOT, driver=None, clock=time.time, notify=None, control=None):
        self.root = Path(root)
        self.driver = driver if driver is not None else RealDriver()
        self.clock = clock
        self.notify = notify
        self.control = control
        self.path = self.root / "watchdog/status.json"

    def _controller(self):
        if self.control is None:
            self.control = load_controller(self.root)
        return self.control

    def _load(self):
        if not self.path.exists():
            return {"recoveries": [], "alerts": {}}
        data = _json(self.path)
        if not isinstance(data.get("recoveries"), list) or not isinstance(data.get("alerts"), dict):
            raise EvidenceError("invalid watchdog ledger")
        return data

    def _alert(self, data, key, text, now):
        delivered = data["alerts"].get(key)
        if delivered is not None and 0 <= now - delivered < REALERT_AFTER:
            return {}
        if self.notify is None:
            return {"notification_error": "notify unavailable"}
        try:
            if self.notify(text) is False:
                return {"notification_error": "callback returned false"}
        except Exception as exc:
            return {"notification_error": type(exc).__name__}
        data["alerts"][key] = now
        return {}

    def _human(self, data, why, now, lane="main"):
        # Codes rather than controller exception text keep diagnostics bounded.
        key = _digest(_encoded([lane, why]))[:20]
        return {"action": "human", "why": why, "lane": lane,
                **self._alert(data, key, f"Panel redesign {lane}: needs human reconciliation ({why}).", now)}

    def _save(self, data, result, now):
        folder = self.root / "watchdog"
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink():
            raise EvidenceError("invalid watchdog directory")
        data.update(last_run=now, result=result)
        # One O_APPEND write under watchdog.lock, followed by fsync; own journal only.
        fd = os.open(folder / "events.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "ab", buffering=0) as stream:
            line = _encoded({"time": now, "event": "watchdog_tick", **result}) + b"\n"
            if stream.write(line) != len(line):
                raise OSError("short watchdog event write")
            os.fsync(stream.fileno())
        _atomic(self.path, data)

    def _lane(self, state, service, now):
        active = state.get("active") or {}
        log_age, size = -1, 0
        if active.get("log"):
            path = Path(active["log"])
            if path.is_relative_to(self.root) and not path.is_symlink():
                try:
                    info = path.stat()
                    if stat.S_ISREG(info.st_mode):
                        log_age, size = max(0, int(now - info.st_mtime)), info.st_size
                except OSError:
                    pass
        status = state.get("status", "unknown")
        worker_live = False
        worker_terminal = False
        if active.get("unit"):
            view = self.driver.show(active)
            identity = (view.get("Id") == active.get("unit") and
                        view.get("Description") == active.get("token") and
                        view.get("User") == "nobody" and view.get("LoadState") == "loaded" and
                        bool(view.get("InvocationID")) and
                        (not active.get("invocation") or view.get("InvocationID") == active["invocation"]))
            worker_live = (identity and view.get("ActiveState") in LIVE and
                           view.get("SubState") not in ("exited", "dead", "failed"))
            worker_terminal = (identity and view.get("SubState") in ("exited", "dead", "failed") and
                               view.get("MainPID", "0") == "0" and
                               view.get("TasksCurrent") in ("0", "[not set]"))
        alive = service in LIVE or worker_live
        if status == "completed":
            health = "done"
        elif status == "blocked":
            health = "waiting" if str(state.get("reason", "")).startswith("resource gate:") and not active else "blocked"
        elif status in ("waiting-for-accepted-shell", "running-leaves") and not active:
            health = "waiting" if service in LIVE else "dead"
        elif status == "running":
            health = "dead" if service not in LIVE else "waiting" if (not active and
                (state.get("resource_wait") or state.get("waiting_for_harness"))) else "ok"
            if worker_live and log_age > STALE_LOG_AFTER and health == "ok":
                health = "stale"
        else:
            health = "unknown"
        if active and not worker_live and health == "ok":
            health = "waiting" if worker_terminal else "unknown"
        return {"state": health, "alive": alive, "worker_alive": worker_live,
                "controller_alive": service in LIVE, "log_age_s": log_age, "log_size": size,
                "phase": state.get("phase"), "stage": state.get("stage"),
                "status": status, "changed_files": len(state.get("changed") or [])}

    def _aux(self, now):
        side = self.root / "control/sidecars"
        if not (side / "schedule.json").exists():
            return {"state": "unknown", "status": "missing", "alive": False}
        schedule = _json(side / "schedule.json")
        path = side / "leaf-run/state.json"
        saved = _json(path) if path.exists() else schedule
        row = self._lane(saved, self.driver.service_state(AUX_SERVICE), now)
        row["schedule_status"] = schedule.get("status", "unknown")
        if schedule.get("status") == "blocked":
            row["state"] = "blocked"
        return row

    def observe(self):
        """Return a compact overseer row; no locks, writes, callbacks or config load."""
        now = self.clock()
        row = dict(name="panel-redesign", state="unknown", note="", alive=False,
                   log_age_s=-1, changed_files=0, done=False, log_size=0, guard_age_s=None)
        try:
            data = self._load()
            if "last_run" in data:
                row["guard_age_s"] = max(0, int(now - data["last_run"]))
            state = _json(self.root / "state.json")
            main = self._lane(state, self.driver.service_state(SERVICE), now)
            aux = self._aux(now)
            row.update({k: main[k] for k in ("state", "alive", "worker_alive", "controller_alive", "log_age_s", "log_size", "changed_files")})
            row["aux"] = aux
            row["done"] = main["state"] == "done" and aux["state"] == "done"
            if aux["state"] in ("blocked", "dead", "unknown") and main["state"] not in ("blocked", "dead"):
                row["state"] = "blocked" if aux["state"] == "blocked" else aux["state"]
            elif main["state"] == "done" and not row["done"]:
                row["state"] = "waiting"
            row["note"] = (f"main {main['state']}: stage {state.get('stage')} phase {state.get('phase')} "
                           f"attempt {state.get('attempt')}; aux {aux['state']} ({aux['status']})")[:400]
        except Exception as exc:
            row.update(state="unknown", note=f"observation unavailable ({type(exc).__name__})")
        return row

    def _inside(self, path, parent, trusted=True):
        path = Path(path)
        if not path.is_absolute() or not path.is_relative_to(parent) or ".." in path.parts:
            raise EvidenceError("evidence path mismatch")
        return self._controller().v.safe_abs(path, trusted=trusted)

    def _verify(self, state):
        c = self._controller()
        v = c.v
        config = c.trusted_config(self.root / "config.json")
        if v.digest(v.encoded(config)) != state.get("config_sha256"):
            raise EvidenceError("config fingerprint mismatch")
        index = state["stage"]
        if type(index) is not int or not 0 <= index < len(config["stages"]):
            raise EvidenceError("saved stage mismatch")
        stage = config["stages"][index]
        receipts = state["receipts"]
        if len(receipts) != index or state.get("accepted_gates") != [f"G{i}" for i in range(index + 1)]:
            raise EvidenceError("receipt chain incomplete")
        previous = None
        last_accepted = None
        for pos, ref in enumerate(receipts):
            expected = config["stages"][pos]
            path = self._inside(ref["path"], self.root / "receipts")
            if path.name != expected["id"] + ".json":
                raise EvidenceError("receipt identity mismatch")
            receipt = v.load_json(path)
            if v.digest(v.encoded(receipt)) != ref["sha256"]:
                raise EvidenceError("receipt hash mismatch")
            if receipt.get("stage") != expected["id"] or receipt.get("gate") != expected["gate"]:
                raise EvidenceError("receipt identity mismatch")
            snapshot = self._inside(receipt["accepted"], self.root / "snapshots")
            snapshot_hash = v.digest(v.encoded(v.inventory(snapshot)))
            if snapshot_hash != receipt["after_sha256"] or (previous and receipt["before_sha256"] != previous):
                raise EvidenceError("receipt snapshot mismatch")
            previous, last_accepted = snapshot_hash, snapshot
        accepted = self._inside(state["accepted"], self.root / "snapshots")
        if v.inventory(accepted) != state["manifest"]:
            raise EvidenceError("accepted snapshot mismatch")
        if receipts and (accepted != last_accepted or v.digest(v.encoded(state["manifest"])) != previous):
            raise EvidenceError("accepted receipt mismatch")
        if not receipts and (accepted != self.root / "snapshots/initial" or
                             state["manifest"] != c.manifest(config["manifest"])):
            raise EvidenceError("initial snapshot mismatch")
        phase = state["phase"]
        if phase not in ("prepare", "builder", "reviewer", "accept") and not re.fullmatch(r"(?:pretest|test):[0-9]+", phase):
            raise EvidenceError("saved phase mismatch")
        if phase != "prepare":
            attempt = self._inside(state["attempt_dir"], self.root / "attempts")
            if phase != "builder" and v.inventory(attempt / "candidate") != state["after"]:
                raise EvidenceError("candidate inventory mismatch")
        active = state.get("active")
        if active:
            if active.get("kind") != phase or not re.fullmatch(r"panel-rd-[0-9a-f]{32}\.service", active.get("unit", "")):
                raise EvidenceError("saved operation mismatch")
            if active.get("token") != active["unit"][:-8] or active.get("launcher_exit") != 0:
                raise EvidenceError("active launch identity mismatch")
            for name in ("log", "source", "output", "inputs", "home"):
                self._inside(active[name], attempt, trusted=False)
            view = v.Systemd().show(active) if type(self.driver) is RealDriver else self.driver.show(active)
            code = v.terminal(copy.deepcopy(active), view)
            if "exit_code" in active and active["exit_code"] != code:
                raise EvidenceError("saved terminal outcome mismatch")
            if active.get("systemd", {}).get("InvocationID", view.get("InvocationID")) != view.get("InvocationID"):
                raise EvidenceError("saved invocation mismatch")
        else:
            code = None
        return config, stage, code

    def _gate_result(self, state, stage, code):
        v = self._controller().v
        active = state.get("active") or {}
        phase = state["phase"]
        if code != 0 or not re.fullmatch(r"(?:pretest|test):[0-9]+", phase):
            raise EvidenceError("lifecycle outcome not a successful gate")
        spec = stage["tests"][int(phase.split(":")[1])]
        path = Path(active["output"]) / "result.json"
        evidence = v.load_json(path)
        if (evidence.get("success") is not True or type(evidence.get("returncode")) is not int or
                evidence["returncode"] != 0 or evidence.get("mode") != spec["mode"]):
            raise EvidenceError("gate result failed")
        if active.get("helper_result_sha256") and active["helper_result_sha256"] != v.digest(v.read_regular(path)):
            raise EvidenceError("gate result hash mismatch")
        junit = Path(active["output"]) / "junit.xml"
        if spec["mode"] != "panel":
            reported = evidence.get("junit_path", "")
            if not reported.startswith("/output/") or evidence.get("source_immutable") is not True:
                raise EvidenceError("gate source evidence missing")
            junit = Path(active["output"]) / v.relpath(reported[len("/output/"):])
            if spec["mode"] == "pg" and (evidence.get("pg", {}).get("verified") is not True or
                                         evidence.get("pg", {}).get("stopped") is not True):
                raise EvidenceError("PG evidence missing")
        summary = v.junit_check(junit, True)
        if summary["cases"] < spec.get("junit_cases_min", 1):
            raise EvidenceError("gate has too few cases")
        for key, meta in state["after"].items():
            path = v.safe_abs(Path(active["source"]) / v.relpath(key))
            if (v.digest(v.read_regular(path, 32 * 1024**2)) != meta["sha256"] or
                    bool(path.stat().st_mode & 0o111) != meta["executable"]):
                raise EvidenceError("gate source changed")

    def _limited(self, data, now, action):
        entries = data["recoveries"]
        return (len(entries) >= MAX_RECOVERIES_TOTAL or
                sum(0 <= now - item["t"] < 7200 for item in entries) >= MAX_RECOVERIES_2H or
                (action == "restart_service" and
                 sum(item["action"] == action and 0 <= now - item["t"] < 3600 for item in entries)
                 >= MAX_SERVICE_RESTARTS_PER_HOUR))

    def _tick(self, data, now):
        state = _json(self.root / "state.json")
        status = state.get("status")
        service = self.driver.service_state(SERVICE)
        if state.get("deadline") is not None and state["deadline"] <= now:
            return self._human(data, "deadline exhausted", now)
        action = None
        if status == "running" and service in LIVE:
            row = self._lane(state, service, now)
            if row["state"] == "stale":
                return self._human(data, "worker log stale; observation only", now)
            if row["state"] == "unknown":
                return self._human(data, "worker identity/outcome unknown", now)
            return {"action": "wait" if row["state"] == "waiting" else "none"}
        if status == "running" and service in DEAD:
            action = "restart_service"
        elif status == "blocked" and service in LIVE:
            return {"action": "wait", "why": "controller still active"}
        elif status == "blocked":
            reason = state.get("reason", "")
            if reason.startswith("resource gate:") and not state.get("active"):
                action = "resume_resources"
            elif reason in LIFECYCLE_REASONS or re.fullmatch(r"\[Errno 2\] No such file or directory: '/proc/[0-9]+/(?:status|cgroup)'", reason):
                action = "resume_terminal_gate"
            else:
                return self._human(data, "unclassified blocked reason", now)
        elif status == "completed":
            return {"action": "completed"}
        else:
            return self._human(data, "unknown saved/controller status", now)
        try:
            lock = _open_lock(self.root / "controller.lock")
        except BlockingIOError:
            return {"action": "wait", "why": "controller lock held"}
        with lock:
            if _json(self.root / "state.json") != state or self.driver.service_state(SERVICE) not in DEAD:
                return {"action": "wait", "why": "controller/state changed"}
            config, stage, code = self._verify(state)
            v = self._controller().v
            # Reuse the deployed operational minima, including disk bytes/inodes.
            try:
                minimum = 0 if action == "restart_service" and state.get("active") else 2560 * 1024**2
                v.resource_gate(self.root, {**config.get("resources", {}),
                                          "min_mem_available_bytes": minimum})
            except v.Blocked:
                return {"action": "wait", "why": "resources still low"}
            if action == "resume_terminal_gate":
                self._gate_result(state, stage, code)
            if self._limited(data, now, action):
                return self._human(data, "recovery limit", now)
            # Reserve before effects so crashes cannot turn repeated failure into unbounded starts.
            data["recoveries"].append({"t": now, "action": action})
            self._save(data, {"action": "recovery_intent", "kind": action}, now)
            if action != "restart_service":
                resumed = copy.deepcopy(state)
                resumed.update(status="running", reason="")
                _atomic(self.root / "state.json", resumed)
        # Starting while holding controller.lock would race its nonblocking acquisition.
        self.driver.start_service(SERVICE)
        return {"action": action}

    def run_once(self):
        """One serialized tick; missing roots are skipped without creating directories."""
        if not self.root.is_dir():
            return {"action": "skip", "why": "root unavailable"}
        try:
            lock = _open_lock(self.root / "watchdog.lock")
        except BlockingIOError:
            return {"action": "skip", "why": "another watchdog run is active"}
        with lock:
            now = self.clock()
            try:
                data = self._load()
            except Exception as exc:
                # A broken intervention ledger cannot safely be replaced with empty counters.
                return {**self._human({"alerts": {}}, "watchdog ledger unreadable", now),
                        "error": type(exc).__name__}
            try:
                result = self._tick(data, now)
                aux = self._aux(now)
                if aux["state"] in ("blocked", "dead", "unknown"):
                    result["aux"] = self._human(data, "aux " + aux["state"], now, lane="aux")
                    if "notification_error" in result["aux"]:
                        result["notification_error"] = result["aux"]["notification_error"]
            except Exception as exc:
                why = str(exc) if isinstance(exc, EvidenceError) else "recovery evidence unavailable"
                result = {**self._human(data, why, now), "error": type(exc).__name__}
            try:
                self._save(data, result, now)
            except Exception as exc:
                result["persistence_error"] = type(exc).__name__
            return result


def run_guarded(root=DEFAULT_ROOT, notify=None, **kwargs):
    """Fixer/timer entry point; run_once itself owns the independent lock."""
    return PanelWatchdog(root=root, notify=notify, **kwargs).run_once()
