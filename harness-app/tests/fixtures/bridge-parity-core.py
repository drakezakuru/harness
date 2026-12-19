#!/usr/bin/env -S python3 -I
"""Offline subprocess stand-in; hosts never get expected argv/stdin from this process."""

import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
ARGV = sys.argv[1:]


def record(name, row):
    with (ROOT / name).open("a", encoding="utf-8") as log:
        log.write(json.dumps(row, ensure_ascii=False) + "\n")


def send(row):
    print(json.dumps(row, ensure_ascii=False), flush=True)


def sidecar():
    record("sidecar.jsonl", {"argv": ARGV, "cwd": os.getcwd()})
    ts = "2026-12-01T12:00:00.000Z"
    session = "s-parity"
    cycle = None
    send({"v": 1, "event": "ready", "event_id": "00000000-0000-4000-8000-000000000001",
          "ts": ts, "sidecar_version": "0.0.4", "capabilities": []})
    print("parity core ready", file=sys.stderr, flush=True)
    for line in sys.stdin.buffer:
        cmd = json.loads(line)
        record("sidecar.jsonl", cmd)
        name = cmd["cmd"]
        result = {}
        if name == "start":
            cycle = cmd["cycle"]
            result = {"cycle": cycle, "session": session}
        if name not in {"start", "stop", "shutdown"}:
            return 2
        send({"v": 1, "id": cmd["id"], "ok": True, "cmd": name, "result": result})
        if name == "stop":
            send({"v": 1, "event": "stopped", "event_id": "ev-parity-stop", "seq": 1,
                  "cycle": cycle, "session": session, "ts": ts, "agent": "root",
                  "partial": True, "aborted": False, "effect": "none", "reason": "user",
                  "last_checkpoint": None})
        if name == "shutdown":
            break
    return 0


def one_shot():
    stdin = sys.stdin.buffer.read().decode("utf-8")
    if ARGV[:2] == ["trust", "allow"]:
        send({"allowed": True})
        return 0
    record("cli.jsonl", {"argv": ARGV, "stdin": stdin, "cwd": os.getcwd()})
    response = json.loads((ROOT / "response.json").read_text(encoding="utf-8"))
    if "exportBytes" in response and ARGV[:2] == ["cycle", "export"]:
        dest = Path(ARGV[ARGV.index("--output") + 1])
        if dest.parent != ROOT / "sessions" / "exports":
            return 2
        with os.fdopen(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as out:
            out.write(response["exportBytes"].encode("utf-8"))
    for frame in response["frames"]:
        send(frame)
    return response["exit"]


if __name__ == "__main__":
    sys.exit(sidecar() if ARGV[:1] == ["sidecar"] else one_shot())
