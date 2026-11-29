"""Standalone tests for the dev-swarm Jev consultation adapter; no backend imports or real services."""
import http.server
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

_DIR = Path(__file__).resolve().parents[3] / "deploy/dev-swarm"
sys.path.insert(0, str(_DIR))
import jev_consult as jc  # noqa: E402


def _journal(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_answered_journals_request_and_result(tmp_path):
    j = tmp_path / "jev.jsonl"
    r = jc.consult("Is it safe to proceed?", lane="panel", attempt="437", journal=j, post=lambda *a: 0.1)
    assert r["status"] == "answered" and r["advice"] == "likely-yes" and r["advisory"] is True
    req, res = _journal(j)
    assert req["event"] == "jev_request" and res["event"] == "jev_result" and req["cid"] == res["cid"] == r["cid"]
    assert oct(j.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("p,expected", [(0.9, "likely-no"), (0.5, "unclear"), (0.4, "unclear"), (0.39, "likely-yes")])
def test_advice_thresholds(p, expected):
    assert jc.advice(p) == expected


def test_unavailable_retries_bounded_with_backoff(tmp_path):
    j, sleeps, calls = tmp_path / "j", [], []
    r = jc.consult("q?", lane="harness", attempt="1", journal=j, retries=2, backoff=(0.5, 1.5),
                   sleep=sleeps.append, post=lambda *a: calls.append(1))
    assert r["status"] == "unavailable" and len(calls) == 3 and sleeps == [0.5, 1.5]
    assert _journal(j)[-1]["status"] == "unavailable" and _journal(j)[-1]["tries"] == 3


def test_recovers_on_retry(tmp_path):
    seq = iter([None, 0.7])
    r = jc.consult("q?", lane="p", attempt="1", journal=tmp_path / "j", sleep=lambda s: None,
                   post=lambda *a: next(seq))
    assert r["status"] == "answered" and r["advice"] == "likely-no"


def test_cap_survives_restart_and_is_per_attempt(tmp_path):
    j = tmp_path / "j"
    for _ in range(2):
        assert jc.consult("q?", lane="p", attempt="1", journal=j, cap=2, post=lambda *a: 0.1)["status"] == "answered"
    assert jc.consult("q?", lane="p", attempt="1", journal=j, cap=2, post=lambda *a: 0.1)["status"] == "capped"
    assert jc.consult("q?", lane="p", attempt="2", journal=j, cap=2, post=lambda *a: 0.1)["status"] == "answered"


def test_invalid_question_and_secret_redaction(tmp_path):
    j = tmp_path / "j"
    assert jc.consult("  ", lane="p", attempt="1", journal=j)["status"] == "invalid"
    sent = []
    jc.consult("use token=abc123secret and sk-ABCDEFGHIJKL ok?", lane="p", attempt="1", journal=j,
               post=lambda u, q, t: sent.append(q) or 0.2)
    assert "abc123secret" not in sent[0] and "sk-ABCDEFGHIJKL" not in sent[0]
    assert "abc123secret" not in j.read_text()


def test_decision_closes_chain(tmp_path):
    j = tmp_path / "j"
    jc.record_decision(j, "cid1", "continued: owner policy unchanged", "controller")
    assert _journal(j)[0] == {**_journal(j)[0], "event": "jev_decision", "cid": "cid1"}


class _Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path == "/v1/classify" and body["labels"] == ["да", "нет"]
        data = json.dumps({"results": [{"label": "нет", "confidence": 0.8}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_post_classify_against_http_server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert jc.post_classify(f"http://127.0.0.1:{srv.server_address[1]}", "q?", 3) == pytest.approx(0.8)
    finally:
        srv.shutdown()
    assert jc.post_classify("http://127.0.0.1:9", "q?", 1) is None


def test_end_to_end_helper_relay_classifier(tmp_path):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sock, journal, attempt = tmp_path / "s.sock", tmp_path / "jev.jsonl", tmp_path / "attempt"
    attempt.write_text("437\n")
    relay = subprocess.Popen([sys.executable, str(_DIR / "jev_relay.py"), "--socket", str(sock), "--lane", "panel",
                              "--journal", str(journal), "--attempt-file", str(attempt),
                              "--url", f"http://127.0.0.1:{srv.server_address[1]}"], stdout=subprocess.PIPE)
    try:
        relay.stdout.readline()
        env = {"JEV_SOCKET": str(sock), "PATH": "/usr/bin:/bin"}
        out = subprocess.run([sys.executable, str(_DIR / "jev_ask.py"), "Is X safe?"], env=env,
                             capture_output=True, text=True, timeout=30)
        got = json.loads(out.stdout)
        assert got["status"] == "answered" and got["advice"] == "likely-no"
        req, res = _journal(journal)
        assert req["lane"] == "panel" and req["attempt"] == "437" and res["cid"] == got["cid"]
        bad = subprocess.run([sys.executable, str(_DIR / "jev_ask.py"), "x"], env={"JEV_SOCKET": str(tmp_path / "none")},
                             capture_output=True, text=True, timeout=30)
        assert json.loads(bad.stdout)["status"] == "unavailable"
    finally:
        relay.terminate()
        srv.shutdown()
