#!/usr/bin/env python3
"""Поднимает резервный exact-мост малого loop на 127.0.0.1:12082 (gpt-6.1-sol).

Тот же транспорт, что у основного моста владельца (deploy/reserve_bridge.py — копия exact_bridge
с параметризованными ROOT/PORT): без алиасов и fallback, ledger отдельно, ключ провайдера — файл 600.
Установка идемпотентна: существующие clients.json/route.json/ledger не перезаписываются.

Запуск (root, тестовый VPS):
    python3 deploy/reserve_bridge_setup.py [--upstream-model mango12/gpt-6.1-sol]

Откат:
    systemctl disable --now small-model-reserve-12082.service
    rm /etc/systemd/system/small-model-reserve-12082.service && systemctl daemon-reload
    rm -rf /opt/small-model-reserve-12082

Секреты не печатаются: в выводе только пути, статусы и идентификаторы.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import ssl
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PRIMARY_ROOT = Path("/opt/own-opus-exact-20261116")
TARGET_ROOT = Path("/opt/small-model-reserve-12082")
UNIT_NAME = "small-model-reserve-12082.service"
UNIT_PATH = Path("/etc/systemd/system") / UNIT_NAME
HOST = "api.drakezakuru.com"
IN_MODEL = "gpt-6.1-sol"
# Кандидаты exact-upstream резерва: мёртвые mango11/9aws не рассматриваются вовсе.
UPSTREAM_CANDIDATES = ("mango12/gpt-6.1-sol", "lime23/openai/gpt-6.1-sol")

UNIT_TEXT = f"""[Unit]
Description=Small-model reserve exact bridge (12082, gpt-6.1-sol, no fallback)
After=network-online.target
[Service]
Type=exec
Environment=RESERVE_BRIDGE_ROOT={TARGET_ROOT}
Environment=RESERVE_BRIDGE_PORT=12082
ExecStart=/usr/bin/python3 -I -B {TARGET_ROOT}/exact_bridge.py
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=yes
MemoryMax=192M
TasksMax=8
LimitCORE=0
[Install]
WantedBy=multi-user.target
"""


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, 0o600)


def _probe_upstream(provider_key: str, model: str) -> dict:
    """Один синтетический вызов генерации к own-сайту владельца: код ответа и время."""
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "Синтетическая проба маршрута. Ответь одним словом: работает."}],
        "max_tokens": 8, "stream": False,
    }).encode()
    request = urllib.request.Request(
        f"https://{HOST}/v1/chat/completions", data=body,
        headers={"Authorization": f"Bearer {provider_key}", "Content-Type": "application/json"},
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=90, context=ssl.create_default_context()) as response:
            data = json.load(response)
            elapsed = int((time.monotonic() - started) * 1000)
            content = (data.get("choices") or [{}])[0].get("message", {}).get("content")
            return {"model": model, "http_status": response.status, "elapsed_ms": elapsed,
                    "ok": bool(isinstance(content, str) and content.strip()),
                    "reported_model": data.get("model")}
    except urllib.error.HTTPError as exc:
        return {"model": model, "http_status": exc.code, "elapsed_ms": int((time.monotonic() - started) * 1000), "ok": False}
    except Exception as exc:  # noqa: BLE001 — итог пробы фиксируем как есть, без значений секретов
        return {"model": model, "http_status": None, "elapsed_ms": int((time.monotonic() - started) * 1000),
                "ok": False, "error": type(exc).__name__}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream-model", default=None, help="точный upstream резерва (по умолчанию — первый живой кандидат)")
    parser.add_argument("--primary-root", type=Path, default=PRIMARY_ROOT)
    parser.add_argument("--skip-upstream-probe", action="store_true", help="не пробовать upstream (route.json должен существовать)")
    args = parser.parse_args()
    if os.geteuid() != 0:
        print("reserve_bridge_setup: нужен root", file=sys.stderr)
        return 2
    provider_key_src = args.primary_root / "provider.key"
    if not provider_key_src.is_file():
        print(f"reserve_bridge_setup: нет ключа провайдера {provider_key_src}", file=sys.stderr)
        return 2
    TARGET_ROOT.mkdir(mode=0o700, exist_ok=True)
    os.chmod(TARGET_ROOT, 0o700)
    provider_key_dst = TARGET_ROOT / "provider.key"
    if not provider_key_dst.exists():
        shutil.copyfile(provider_key_src, provider_key_dst)
    os.chmod(provider_key_dst, 0o600)
    provider_key = provider_key_dst.read_text().strip()

    route_file = TARGET_ROOT / "route.json"
    probes: list[dict] = []
    if args.upstream_model is not None:
        chosen = args.upstream_model
        if not args.skip_upstream_probe:
            probes.append(_probe_upstream(provider_key, chosen))
    elif route_file.is_file():
        chosen = json.loads(route_file.read_text()).get("out_model") or UPSTREAM_CANDIDATES[0]
    else:
        chosen = None
        for candidate in UPSTREAM_CANDIDATES:
            result = _probe_upstream(provider_key, candidate)
            probes.append(result)
            if result["ok"]:
                chosen = candidate
                break
        if chosen is None:
            print("reserve_bridge_setup: ни один кандидат upstream не ответил генерацией; маршрут не выбран", file=sys.stderr)
            print(json.dumps({"probes": probes}, ensure_ascii=False))
            return 1
    if chosen.startswith(("mango11/", "9aws/")):
        print("reserve_bridge_setup: мёртвый провайдер запрещён", file=sys.stderr)
        return 2
    if not route_file.exists() or args.upstream_model is not None:
        _write_private(route_file, json.dumps({
            "out_model": chosen, "in_model": IN_MODEL,
            "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "note": "L10-SMALL-MODEL reserve route; exact, no fallback",
        }, ensure_ascii=False))

    clients_file = TARGET_ROOT / "clients.json"
    if not clients_file.exists():
        _write_private(clients_file, json.dumps({"swarmdeck": secrets.token_urlsafe(32)}))
    bridge_dst = TARGET_ROOT / "exact_bridge.py"
    shutil.copyfile(HERE / "reserve_bridge.py", bridge_dst)
    os.chmod(bridge_dst, 0o600)

    UNIT_PATH.write_text(UNIT_TEXT, encoding="utf-8")
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", UNIT_NAME], check=True)

    client_key = json.loads(clients_file.read_text())["swarmdeck"]
    health = None
    for _ in range(20):
        try:
            request = urllib.request.Request(
                "http://127.0.0.1:12082/healthz", headers={"Authorization": f"Bearer {client_key}"}
            )
            with urllib.request.urlopen(request, timeout=3) as response:
                health = json.load(response)
            break
        except Exception:  # noqa: BLE001 — ждём подъёма службы
            time.sleep(0.5)
    print(json.dumps({
        "unit": UNIT_NAME, "root": str(TARGET_ROOT), "port": 12082,
        "in_model": IN_MODEL, "out_model": chosen, "upstream_probes": probes,
        "healthz": health, "ok": health is not None,
    }, ensure_ascii=False))
    return 0 if health is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
