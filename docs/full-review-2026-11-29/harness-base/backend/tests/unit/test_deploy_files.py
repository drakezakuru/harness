"""Файлы развёртывания и документация не расходятся с кодом (без сервера): переменные окружения, служба systemd, прокси."""

import configparser
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from swarmdeck.config import load_settings

ROOT = Path(__file__).resolve().parents[3]
BACKEND = ROOT / "backend"


def test_every_environment_variable_the_code_reads_is_documented():
    used = {name for path in (BACKEND / "swarmdeck").rglob("*.py") for name in re.findall(r"SWARMDECK_[A-Z_]+", path.read_text())}
    readme = (BACKEND / "README.md").read_text()
    # Переменные harness-runtime описаны в контракте серверной интеграции (README этим этапом не меняется).
    contract = (ROOT / "harness" / "docs" / "КОНТРАКТ-СЕРВЕРНОЙ-ИНТЕГРАЦИИ-v1.md").read_text()
    assert sorted(name for name in used if name not in readme and not (name.startswith("SWARMDECK_HARNESS_") and name in contract)) == []


def unit() -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str  # регистр ключей systemd значим
    parser.read(ROOT / "deploy" / "swarmdeck.service", encoding="utf-8")
    return parser


def test_the_service_unit_runs_the_real_entry_point_with_the_bootstrap_environment_file_and_hardening():
    service = unit()["Service"]
    assert "-m swarmdeck.serve" in service["ExecStart"] and service["EnvironmentFile"].endswith("/swarmdeck.env")
    assert service["User"] != "root" and service["NoNewPrivileges"] == "yes" and service["ProtectSystem"] == "strict"
    assert {"/srv/swarmdeck/data", "/srv/swarmdeck/backups"} <= set(service["ReadWritePaths"].split())
    from swarmdeck.db import bootstrap

    assert any(login.file == "swarmdeck.env" for login in bootstrap.LOGINS)  # файл, который пишет bootstrap


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="systemd-analyze не установлен")
def test_systemd_accepts_the_unit_syntax(tmp_path):
    text = (ROOT / "deploy" / "swarmdeck.service").read_text()
    # Executable availability belongs to deployment acceptance, not syntax.
    text = re.sub(r"^(ExecStart(?:Pre|Post)?|ExecStop(?:Post)?|ExecReload)=.*$", r"\1=/bin/true", text, flags=re.M)
    text = re.sub(r"^(EnvironmentFile|WorkingDirectory|ReadWritePaths)=.*$", "", text, flags=re.M)
    path = tmp_path / "swarmdeck.service"
    path.write_text(text)
    result = subprocess.run(["systemd-analyze", "verify", "--man=no", str(path)], capture_output=True, text=True)
    problems = [line for line in (result.stdout + result.stderr).splitlines() if line.strip() and "swarmdeck.service" in line]
    assert problems == [], problems


def test_the_proxy_points_at_the_default_port_of_the_process(tmp_path):
    caddy = (ROOT / "deploy" / "Caddyfile").read_text()
    port = load_settings(minimal_env(tmp_path)).port
    assert f"127.0.0.1:{port}" in caddy and "flush_interval -1" in caddy and "/api/*" in caddy and "/sse/*" in caddy
    assert "Content-Security-Policy" in caddy and "frame-ancestors 'none'" in caddy and "script-src 'self'" in caddy and "unsafe-eval" not in caddy


def minimal_env(tmp_path):
    def secret(name, value):
        path = tmp_path / name
        path.write_bytes(value)
        path.chmod(0o600)
        return str(path)

    return {
        "SWARMDECK_DATABASE_URL": "postgresql+asyncpg://u:p@h/db", "SWARMDECK_OWNER_ID": "00000000-0000-0000-0000-000000000007",
        "SWARMDECK_CSRF_KEY_FILE": secret("c", b"c" * 40), "SWARMDECK_FEED_KEY_FILE": secret("f", b"f" * 40),
    }


def test_the_proxy_caps_request_bodies_before_they_reach_the_application():
    caddy = (ROOT / "deploy" / "Caddyfile").read_text()
    assert re.search(r"request_body\s*\{\s*max_size\s+\d+MB", caddy)


def test_the_relay_site_matches_the_host_policy_and_exposes_only_the_agent_paths():
    from swarmdeck.hostctl import policy

    assert policy.GATEWAY not in (ROOT / "deploy" / "Caddyfile").read_text()  # relay — отдельный экземпляр: отказ Docker не гасит панель
    relay = (ROOT / "deploy" / "Caddyfile.relay").read_text()
    assert f"http://{policy.GATEWAY}:{policy.RELAY_PORT}" in relay and "admin off" in relay
    assert f"bind {policy.GATEWAY}" in relay
    assert "@agent path /v1/* /agent/* /tools/*" in relay and "respond \"not found\" 404" in relay
    code = "\n".join(line for line in relay.splitlines() if not line.lstrip().startswith("#"))
    assert "/api" not in code and "/internal" not in code and "/sse" not in code
    assert f"{policy.GATEWAY}:{policy.RELAY_PORT}" in (BACKEND / "README.md").read_text()


def test_the_hostctl_unit_env_and_sandbox_image_point_at_real_code():
    for name in ("swarmdeck-hostctl.service", "swarmdeck-relay.service"):
        assert "Requires=docker" not in (ROOT / "deploy" / name).read_text(), name  # остановка Docker не должна гасить другие службы
    unit_text = (ROOT / "deploy" / "swarmdeck-hostctl.service").read_text()
    assert "-m swarmdeck.hostctl run" in unit_text and "ReadWritePaths=/run/swarmdeck" in unit_text and "User=" not in unit_text  # root: docker и iptables
    env = dict(line.split("=", 1) for line in (ROOT / "deploy" / "hostctl.env").read_text().splitlines() if line and not line.startswith("#"))
    code = " ".join(path.read_text() for path in (BACKEND / "swarmdeck" / "hostctl").glob("*.py"))
    assert all(name in code for name in env), [name for name in env if name not in code]
    assert env["SWARMDECK_HOSTCTL_PROBE_IMAGE"].count("@sha256:") == 1 and len(env["SWARMDECK_HOSTCTL_PROBE_IMAGE"].split("sha256:")[1]) == 64
    dockerfile = (ROOT / "deploy" / "sandbox" / "Dockerfile").read_text()
    assert "swarmdeck.sandbox.entry" in dockerfile and "USER 65534" in dockerfile and (BACKEND / "swarmdeck" / "sandbox" / "entry.py").is_file()
    service = unit()["Service"]
    assert service["Environment"] == "SWARMDECK_SERVICE_SOCKET_DIR=/run/swarmdeck" and service["RuntimeDirectory"] == "swarmdeck"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash не установлен")
def test_deploy_scripts_are_valid_bash():
    for script in sorted((ROOT / "deploy").glob("*.sh")) + [
        ROOT / "deploy" / "swarmdeck-ops", ROOT / "deploy" / "roy", ROOT / "deploy" / "roy-watch",
    ]:
        result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert result.returncode == 0, f"{script.name}: {result.stderr}"
