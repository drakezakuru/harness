"""CLI over a REAL TLS socket: the production owner client (urllib, cookie jar, CSRF, certificate verification) talks to a
threaded HTTPS server in this process that speaks the owner contract (`FakeOwnerServer` state machine).

Covers: the server REPL (input and events independent, steer/status/resume on Task UUIDs, EOF/Ctrl-C never cancel),
network loss (the watcher survives, input stays usable), 204 / non-JSON bodies, auth 401 and 403.
The real backend + PostgreSQL scenario is `backend/tests/integration/test_harness_cli_pg.py`.
"""

from __future__ import annotations

import io
import json
import queue
import shutil
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_cli_server_wiring import (
    CHILD1, CHILD2, CSRF, HOST_LINE, NODE, ROOT, FakeOwnerServer, Stdin, fake_upload, local_runner, ssh_args, write_cfg,
)

from sqwidix import cli
from sqwidix.client_session import EXIT_AUTH, EXIT_OK, EXIT_UNAVAILABLE
from sqwidix.tui import chat_repl

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl CLI is needed for the loopback TLS certificate")


def make_certificate(directory: Path) -> tuple[Path, Path]:
    cert, key, conf = directory / "cert.pem", directory / "key.pem", directory / "openssl.cnf"
    # An explicit config: the sandbox has no system openssl.cnf.
    conf.write_text("[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n[dn]\nCN=127.0.0.1\n"
                    "[v3]\nsubjectAltName=IP:127.0.0.1\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert),
                    "-days", "2", "-config", str(conf)], check=True, capture_output=True, timeout=120)
    return cert, key


class TlsOwnerServer:
    """Loopback HTTPS server; `drop` makes the next N requests die mid-air (network loss), `raw` overrides one reply."""

    def __init__(self, fake: FakeOwnerServer, directory: Path):
        self.fake, self.drop, self.raw = fake, 0, []
        self.drop_after_create = False
        cert, key = make_certificate(directory)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else None
                if outer.drop > 0:
                    outer.drop -= 1
                    self.connection.close()
                    return
                if outer.raw:
                    status, payload, headers = outer.raw.pop(0)
                else:
                    status, payload, headers = outer.fake.handle(
                        self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body)
                if outer.drop_after_create and self.command == "POST" and self.path == "/api/tasks":
                    outer.drop_after_create = False
                    self.close_connection = True
                    return
                raw = b"" if status == 204 else payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                for key_, value in headers:
                    self.send_header(key_, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _serve

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.cert = cert
        self.url = f"https://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def tls(tmp_path, monkeypatch):
    fake = FakeOwnerServer()
    server = TlsOwnerServer(fake, tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(server.cert))
    monkeypatch.setenv("SQWIDIX_OWNER_PASSWORD", "synthetic-owner-password")
    monkeypatch.setattr(chat_repl, "POLL_SECONDS", 0.05)
    yield server
    server.close()


def cfg_for(tmp_path, server):
    path, key, hosts = write_cfg(tmp_path)
    Path(path).write_text(Path(path).read_text().replace("https://owner.invalid", server.url))
    return path, key, hosts


def call(argv, **kw):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, stdout=out, stderr=err, stdin=kw.pop("stdin", Stdin("")), **kw)
    return code, out.getvalue(), err.getvalue()


def test_real_tls_run_json_through_the_default_owner_factory(tls, tmp_path, monkeypatch):
    cfg, key, hosts = cfg_for(tmp_path, tls)
    fake_upload(monkeypatch)
    code, out, err = call(["run", "--json", "--config", cfg, *ssh_args(key, hosts)], stdin=Stdin("настоящий TLS"),
                          runner=local_runner(tls.fake))
    assert code == EXIT_OK, err
    kinds = [json.loads(l)["type"] for l in out.splitlines()]
    assert kinds[0] == "thread.started" and kinds[-1] == "turn.completed"
    assert tls.fake.created and tls.fake.created[0]["payload"]["goal"].strip() == "настоящий TLS"


def test_untrusted_certificate_is_a_network_failure_not_a_silent_downgrade(tls, tmp_path, monkeypatch):
    cfg, key, hosts = cfg_for(tmp_path, tls)
    monkeypatch.delenv("SSL_CERT_FILE")
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    code, out, err = call(["sessions", "list", "--config", cfg])
    assert code == EXIT_UNAVAILABLE and "network_error" in err and not tls.fake.calls


def test_wrong_password_is_auth_exit_and_does_not_print_it(tls, tmp_path, monkeypatch):
    cfg, key, hosts = cfg_for(tmp_path, tls)
    monkeypatch.setenv("SQWIDIX_OWNER_PASSWORD", "wrong-password-value")
    code, out, err = call(["doctor", "--json", "--config", cfg])
    assert code == EXIT_AUTH and "wrong-password-value" not in out + err
    assert json.loads(out)["checks"]["server.auth"]["status"] == "fail"


def test_forbidden_csrf_is_auth_and_does_not_replay_the_post(tls, tmp_path):
    cfg, key, hosts = cfg_for(tmp_path, tls)
    tls.fake.fail_next.append(("/cancel", 403, {"schema_version": "0.2", "error": {"code": "forbidden", "retryable": False}}))
    code, out, err = call(["sessions", "cancel", ROOT, "--config", cfg])
    assert code == EXIT_AUTH and "forbidden" in err
    assert len([c for c in tls.fake.calls if c[1].endswith("/cancel")]) == 1  # the refused POST was sent once, never replayed
    assert tls.fake.state != "cancelled"
    assert [c for c in tls.fake.calls if c[1] == "/api/auth/session"]  # CSRF was refreshed for the NEXT explicit action


def test_204_and_non_json_bodies_do_not_crash_the_cli(tls, tmp_path):
    cfg, key, hosts = cfg_for(tmp_path, tls)
    tls.raw.extend([(200, tls.fake._session(), [("Set-Cookie", "swarm_session=synthetic-cookie; Secure; Path=/")]),
                    (204, b"", []), ])
    code, out, err = call(["sessions", "list", "--config", cfg])
    assert code != EXIT_OK and "invalid" in err  # 204 for a JSON-only route is a protocol error, mapped, no traceback
    tls.raw.extend([(200, tls.fake._session(), [("Set-Cookie", "swarm_session=synthetic-cookie; Secure; Path=/")]),
                    (200, b"<html>not json</html>", [])])
    code, out, err = call(["sessions", "list", "--config", cfg])
    assert code != EXIT_OK and "Traceback" not in err and "not json" not in err


# ---- the interactive server chat ---------------------------------------------------------------------------------------

class Script:
    """input_fn that blocks until the test releases the next line; records when events appeared meanwhile."""

    def __init__(self):
        self.lines: queue.Queue = queue.Queue()
        self.prompts = 0

    def __call__(self, prompt):
        self.prompts += 1
        item = self.lines.get(timeout=30)
        if isinstance(item, BaseException):
            raise item
        return item


def run_chat(cfg, key, hosts, script, tls, runner, extra=()):
    out, err = io.StringIO(), io.StringIO()
    lock = threading.Lock()
    lines: list[str] = []
    box: dict = {}

    class Out(io.StringIO):
        pass

    def say(text):
        with lock:
            lines.append(text)

    def target():
        box["code"] = cli.main(["chat", "--config", cfg, *ssh_args(key, hosts), *extra], input_fn=script, stdout=out,
                               stderr=err, stdin=Stdin(""), runner=runner)

    def snapshot():
        return out.getvalue()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, box, snapshot, err


def wait_for(predicate, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_chat_events_arrive_while_input_is_blocked_then_steer_status_resume_target_real_task_uuids(tls, tmp_path, monkeypatch):
    cfg, key, hosts = cfg_for(tmp_path, tls)
    fake_upload(monkeypatch)
    tls.fake.step = 1
    script = Script()
    thread, box, snapshot, err = run_chat(cfg, key, hosts, script, tls, local_runner(tls.fake), ("--mode", "ultra"))
    script.lines.put("сделай задачу")
    # the input loop is parked in input_fn (prompt #2 not yet answered) while the watcher keeps printing events
    assert wait_for(lambda: "root.1 шаг" in snapshot() or "read" in snapshot())
    assert script.prompts >= 2 and thread.is_alive()
    script.lines.put("/agents")
    assert wait_for(lambda: f"root.1 -> {CHILD1}" in snapshot() and f"root.2 -> {CHILD2}" in snapshot())
    script.lines.put("/steer root.2 не трогай README")
    assert wait_for(lambda: "указание принято сервером" in snapshot())
    assert tls.fake.steers[-1]["task"] == CHILD2 and tls.fake.steers[-1]["text"] == "не трогай README"
    assert wait_for(lambda: "задача завершена" in snapshot())
    script.lines.put("/status")
    assert wait_for(lambda: "логически=done" in snapshot())
    script.lines.put(f"/resume {ROOT}")
    assert wait_for(lambda: "присоединён к задаче" in snapshot())
    script.lines.put("/model")
    script.lines.put("/compact")
    script.lines.put("/diff")
    script.lines.put("/quit")
    thread.join(20)
    assert box["code"] == 0
    text = snapshot()
    assert "выбор из клиента недоступен" in text and "compact недоступен" in text and "конфликты" in text
    assert not [c for c in tls.fake.calls if c[1].endswith("/cancel")]


def test_eof_and_double_ctrl_c_never_cancel_the_server_run(tls, tmp_path, monkeypatch):
    cfg, key, hosts = cfg_for(tmp_path, tls)
    fake_upload(monkeypatch)
    tls.fake.step = 0  # the run stays "running": nothing completes by itself
    for ending in ([EOFError()], [KeyboardInterrupt(), KeyboardInterrupt()]):
        script = Script()
        thread, box, snapshot, err = run_chat(cfg, key, hosts, script, tls, local_runner(tls.fake), ("--mode", "ultra"))
        script.lines.put("долгая задача")
        assert wait_for(lambda: "запущена на сервере" in snapshot())
        for item in ending:
            script.lines.put(item)
        thread.join(20)
        assert box["code"] == 0 and "продолжается" in snapshot()
    assert tls.fake.state == "running" and not [c for c in tls.fake.calls if c[1].endswith("/cancel")]
    assert len([c for c in tls.fake.calls if c[0] == "POST" and c[1] == "/api/tasks"]) == 2


def test_detach_tolerates_a_watcher_assigned_before_it_was_started(tmp_path):
    from sqwidix.config import load

    cfg_path, _, _ = write_cfg(tmp_path)
    chat = chat_repl.ServerChat(load(cfg_path), object(), lambda text: None, key_resolver=None,
                                known_hosts_lines=None, runner=None)
    unstarted = threading.Thread(target=lambda: None, name="harness-events-unstarted")
    chat._thread = unstarted
    chat.detach()
    assert chat._thread is None and chat._stop.is_set() and unstarted.ident is None


def test_explicit_cancel_is_a_separate_action(tls, tmp_path, monkeypatch):
    cfg, key, hosts = cfg_for(tmp_path, tls)
    fake_upload(monkeypatch)
    tls.fake.step = 0
    script = Script()
    thread, box, snapshot, err = run_chat(cfg, key, hosts, script, tls, local_runner(tls.fake), ("--mode", "ultra"))
    script.lines.put("задача")
    assert wait_for(lambda: "запущена на сервере" in snapshot())
    script.lines.put("/cancel")
    assert wait_for(lambda: "отмена запрошена" in snapshot())
    script.lines.put("/quit")
    thread.join(20)
    assert [c for c in tls.fake.calls if c[1].endswith("/cancel")] and tls.fake.state == "cancelled"


def test_network_loss_keeps_the_chat_alive_and_events_resume_from_the_cursor_without_duplicates(tls, tmp_path, monkeypatch):
    cfg, key, hosts = cfg_for(tmp_path, tls)
    fake_upload(monkeypatch)
    tls.fake.step = 1
    script = Script()
    thread, box, snapshot, err = run_chat(cfg, key, hosts, script, tls, local_runner(tls.fake), ("--mode", "ultra"))
    script.lines.put("задача")
    assert wait_for(lambda: "запущена на сервере" in snapshot())
    tls.drop = 6  # the connection dies for a while
    script.lines.put("/help")  # input still works during the outage
    assert wait_for(lambda: "Серверный чат" in snapshot())
    assert wait_for(lambda: "задача завершена" in snapshot(), 30)
    script.lines.put("/quit")
    thread.join(20)
    text = snapshot()
    assert text.count("применено указаний владельца") == 1  # replay after the outage did not duplicate events
    assert box["code"] == 0


def test_text_while_a_run_is_active_is_a_steer_to_the_root_task(tls, tmp_path, monkeypatch):
    cfg, key, hosts = cfg_for(tmp_path, tls)
    fake_upload(monkeypatch)
    tls.fake.step = 0
    script = Script()
    thread, box, snapshot, err = run_chat(cfg, key, hosts, script, tls, local_runner(tls.fake), ("--mode", "ultra"))
    script.lines.put("задача")
    assert wait_for(lambda: "запущена на сервере" in snapshot())
    script.lines.put("поменяй приоритет")
    assert wait_for(lambda: bool(tls.fake.steers))
    assert tls.fake.steers[0]["task"] == ROOT and tls.fake.steers[0]["text"] == "поменяй приоритет"
    script.lines.put("/quit")
    thread.join(20)
    assert len([c for c in tls.fake.calls if c[0] == "POST" and c[1] == "/api/tasks"]) == 1


def test_intake_waits_for_answers_and_approval_then_replays_the_exact_request(tls, tmp_path, monkeypatch):
    cfg, key, hosts = cfg_for(tmp_path, tls)
    uploads = []
    fake_upload(monkeypatch, calls=uploads)
    script = Script()
    thread, box, snapshot, err = run_chat(cfg, key, hosts, script, tls, local_runner(tls.fake), ("--mode", "careful"))
    try:
        script.lines.put("Сравни публичные спецификации CSV. Источники не указаны; бюджет: ?")
        assert wait_for(lambda: "2) Каков предел" in snapshot())
        script.lines.put("/answer 1) Выбери публичные источники сам")
        assert wait_for(lambda: "ответьте по всем пунктам" in snapshot())
        assert not uploads and not tls.fake.created
        script.lines.put("/answer 1) Выбери публичные источники сам; 2) Без расходов, готово при наличии таблицы со ссылками")
        assert wait_for(lambda: "Подтвердите загрузку" in snapshot())
        assert not uploads and not tls.fake.created
        script.lines.put("/mode ultra")
        assert wait_for(lambda: "режим подготовленного запуска не меняется" in snapshot())
        tls.drop_after_create = True
        script.lines.put("/approve")
        assert wait_for(lambda: "сохранён тот же запуск: /retry" in snapshot())
        (first,) = tls.fake.created
        (tmp_path / "work" / "hello.py").write_text("changed after the first POST")
        script.lines.put("/retry")
        assert wait_for(lambda: "повтор: та же задача" in snapshot())
        assert tls.fake.created == [first, first] and len(uploads) == 1
        assert len([c for c in tls.fake.calls if c[1] == "/api/v1/royal/sessions"]) == 1
        goal = first["payload"]["goal"]
        assert "Навык: autonomous-project" in goal and "Выбери публичные источники сам" in goal
        assert "Без расходов, готово при наличии таблицы со ссылками" in goal
    finally:
        script.lines.put("/quit")
        thread.join(20)
    assert box["code"] == EXIT_OK, err.getvalue()
