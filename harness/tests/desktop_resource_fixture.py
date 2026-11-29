"""Private authenticated TLS owner API fixture, shared by CLI and packaged tests."""
from __future__ import annotations

import copy
import io
import json
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from harness import cli
from harness.desktop_resources import profile, update
from harness.execution_policy import policy, update as policy_update
COOKIE, CSRF, PASSWORD = "synthetic-cookie", "synthetic-csrf", "synthetic-owner-password"


def wire_error(code):
    return {"schema_version": "0.2", "error": {"code": code, "retryable": False, "correlation_id": "fixture"}}


def make_certificate(directory):
    cert, key, conf = directory / "cert.pem", directory / "key.pem", directory / "openssl.cnf"
    conf.write_text("[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n[dn]\nCN=127.0.0.1\n[v3]\nsubjectAltName=IP:127.0.0.1\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert),
                    "-days", "2", "-config", str(conf)], check=True, capture_output=True, timeout=30)
    return cert, key

LIMITS = {"tasks_max": 256, "memory_max_mib": 3200, "cpu_quota_percent": 150}
SETTINGS = {"context_tokens": 650000, "auto_compact": True, "primary_attempts": 5, "fallback_attempts": 2,
            "autopilots": {name: {"primary_model": "zb/gpt-6.1-sol", "fallback_models": ["zb/gpt-6-astra"]}
                           for name in ("panel", "harness")}}
MODELS = [{"ref": ref, "registered": i == 0, "declared": i != 0, "selectable": i < 3, "available": None,
           "context_tokens": 128000 if i == 0 else None, "output_tokens": None}
          for i, ref in enumerate(("zb/gpt-6.1-sol", "zb/gpt-6-astra", "zb/us.anthropic.claude-opus-4-6-v1", "own/unselectable"))]
RESOURCE = "/api/harness/desktop-resource-profile"
POLICY = "/api/autopilot/execution-policy"
CATALOG = "/api/autopilot/execution-models"


class SettingsOwner:
    def __init__(self):
        self.calls = []
        self.values = {RESOURCE: {"schema_version": "0.2", "revision": "1", "limits": dict(LIMITS), "updated_at": None},
                       POLICY: {"schema_version": "0.2", "revision": "1", "settings": copy.deepcopy(SETTINGS), "updated_at": None}}
        self.replays = {}
        self.mode = None
        self.ambiguous_code = None
        self.effects = 0

    def handle(self, method, path, headers, body):
        if path not in (RESOURCE, POLICY, CATALOG):
            if path == "/api/auth/login" and method == "POST":
                if json.loads(body or b"{}").get("password") != PASSWORD:
                    return 401, wire_error("unauthenticated"), []
                return 200, {"schema_version": "0.2", "owner_id": "00000000-0000-0000-0000-000000000047", "expires_at": "2099-01-01T00:00:00Z", "csrf_token": CSRF}, [("Set-Cookie", f"swarm_session={COOKIE}; Path=/; Secure; HttpOnly")]
            if path == "/api/auth/session":
                return 200, {"schema_version": "0.2", "owner_id": "00000000-0000-0000-0000-000000000047", "expires_at": "2099-01-01T00:00:00Z", "csrf_token": CSRF}, []
            if path == "/api/tasks":
                return 200, {"schema_version": "0.2", "items": [], "next_cursor": None}, []
            return 404, wire_error("not_found"), []
        data = json.loads(body) if body else None
        self.calls.append((method, path, data))
        if self.mode == "401" or headers.get("cookie") != f"swarm_session={COOKIE}":
            return 401, wire_error("unauthenticated"), []
        if method != "GET" and (self.mode == "403" or headers.get("x-csrf-token") != CSRF):
            return 403, wire_error("forbidden"), []
        if self.mode == "hostile_metadata":
            return 409, {"schema_version": "0.2", "error": {"code": PASSWORD,
                         "correlation_id": PASSWORD, "retryable": False}}, []
        if method == "GET":
            return 200, (copy.deepcopy(self.values[path]) if path != CATALOG else
                         {"schema_version": "0.2", "models": copy.deepcopy(MODELS), "updated_at": "2026-10-26T00:00:00Z"}), []
        try:
            validator = update if path == RESOURCE else policy_update
            field = "limits" if path == RESOURCE else "settings"
            assert set(data) == {"expected_revision", "command_id", field}
            validator(data["expected_revision"], data["command_id"], data[field])
        except (ValueError, KeyError, AssertionError, TypeError):
            return 422, wire_error("validation_error"), []
        key = (path, data["command_id"])
        if key in self.replays:
            old_body, response = self.replays[key]
            return (200, copy.deepcopy(response), []) if old_body == data else (409, wire_error("idempotency_conflict"), [])
        if data["expected_revision"] != self.values[path]["revision"]:
            return 409, wire_error("stale_revision"), []
        if path == POLICY:
            selectable = {m["ref"] for m in MODELS if m["selectable"]}
            for lane in data[field]["autopilots"].values():
                if any(ref not in selectable for ref in [lane["primary_model"], *lane["fallback_models"]]):
                    return 422, wire_error("validation_error"), []
        response = {"schema_version": "0.2", "revision": str(int(self.values[path]["revision"]) + 1),
                    field: copy.deepcopy(data[field]), "updated_at": "2026-10-26T00:00:00Z"}
        (profile if path == RESOURCE else policy)(response)
        self.values[path] = response
        self.replays[key] = (copy.deepcopy(data), copy.deepcopy(response))
        self.effects += 1
        if self.ambiguous_code:
            return 503, wire_error(self.ambiguous_code), []
        if self.mode in ("same_revision", "wrong_revision", "changed_value"):
            mode, self.mode = self.mode, None
            malformed = copy.deepcopy(response)
            if mode == "same_revision":
                malformed["revision"] = data["expected_revision"]
            elif mode == "wrong_revision":
                malformed["revision"] = str(int(response["revision"]) + 1)
            elif path == RESOURCE:
                malformed[field]["tasks_max"] = 32 if data[field]["tasks_max"] != 32 else 33
            else:
                malformed[field]["primary_attempts"] = 1 if data[field]["primary_attempts"] != 1 else 2
            return 200, malformed, []
        if self.mode in ("unknown", "503", "503_stale_revision", "503_idempotency_conflict", "503_forbidden"):
            mode, self.mode = self.mode, None
            code = mode.removeprefix("503_") if mode.startswith("503_") else "operation_unknown" if mode == "unknown" else "dependency_unavailable"
            return (409 if mode == "unknown" else 503), wire_error(code), []
        return 200, copy.deepcopy(response), []


class SettingsTLS:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.fake = SettingsOwner()
        self.cert, key = make_certificate(directory)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def serve(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))) or None
                status, payload, headers = outer.fake.handle(self.command, self.path,
                    {k.lower(): v for k, v in self.headers.items()}, body)
                raw = json.dumps(payload).encode()
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = serve

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, key)
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def config(self, directory):
        from test_cli_server_wiring import write_cfg
        cfg, _, _ = write_cfg(directory)
        path = Path(cfg)
        path.write_text(path.read_text().replace("https://owner.invalid", self.url))
        return cfg


def run(cfg, args):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main([*args, "--config", str(cfg), "--json"], stdout=out, stderr=err)
    text = out.getvalue() + err.getvalue()
    assert all(secret not in text for secret in (PASSWORD, COOKIE, CSRF))
    return code, json.loads(out.getvalue()), err.getvalue()


def serve(directory, ambiguous_code=None):
    server = SettingsTLS(Path(directory))
    server.fake.ambiguous_code = ambiguous_code
    print(json.dumps({"api": server.url, "cert": str(server.cert), "password": PASSWORD}), flush=True)
    threading.Event().wait()
