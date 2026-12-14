"""Remote, server, desktop, sidecar, parity, and handoff CLI plugins for Sqwidix."""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from sqwidix._env import getenv
from sqwidix.check_catalog import CHECK_PRESETS
from sqwidix.cli_plugins import CliContext, CliPlugin
from sqwidix.config import CYCLE_PROFILES, ConfigError
from sqwidix.exit_codes import (
    EXIT_CONFLICT,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_UNAVAILABLE,
    EXIT_UNKNOWN,
    EXIT_USAGE,
)
from sqwidix.local_mode import MODE_SELF_INSTALL
from sqwidix.profile import ProfileError
from sqwidix.session import SESSION_ID
from sqwidix.tui import LocalOfflineSwarmdeckClient
from sqwidix.upload_client import UploadError, run_upload

from . import desktop_resources, execution_policy, parity_client as pc, sync_transport as _sync_transport
from .handoff import HandoffBusy, HandoffError, load_handoff
from .owner_client import OwnerClientError, UnsupportedOwnerOperation
from .self_install import InstallTarget, SelfInstaller, SelfInstallError, default_manifest
from .sync_preview import PreviewError, offline_upload_preview
from .web_auth import WebAuthConfigError, validate_web_bind_host
from .web_gateway import WEB_CAPABILITIES, build_web_gateway
from .sync_transport import (
    TransportError,
    apply_local_diff,
    compute_local_diff,
    download_run_result,
    download_staging,
    dry_run_preview,
    rollback_local_diff,
    upload_staging,
)


def _add_ssh(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--key-file")
    sp.add_argument("--known-hosts")


def _add_cycle_profile_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cycle-profile", choices=sorted(CYCLE_PROFILES), default=None,
        help="профиль цикла на этот запуск: simple (снапшот на шаг, /undo,/redo) "
             "или advanced (реестр циклов, ledger, rollback/rewind/export)",
    )


# ---- sync -------------------------------------------------------------------

def _register_sync(sub) -> None:
    sync_p = sub.add_parser("sync", help="Синхронизация рабочей папки (preview, upload, download, diff, apply, rollback)")
    sync_sub = sync_p.add_subparsers(dest="sync_cmd", required=True)
    for name in ("preview", "upload", "download", "diff", "apply", "rollback"):
        sp = sync_sub.add_parser(name)
        sp.add_argument("--config")
        sp.add_argument("--staging-id", default="staging-1")
        sp.add_argument("--owner-id")
        sp.add_argument("--json", action="store_true", help="один JSON-объект в stdout")
        sp.add_argument("--offline", action="store_true")
        if name in ("preview", "upload", "download"):
            _add_ssh(sp)
        if name == "download":
            sp.add_argument("--run", metavar="RUN_ID", help="скачать результат серверного прогона (run UUID) в новый staging")
        if name == "preview":
            sp.add_argument("--live", action="store_true", help="Выполнить живой rsync --dry-run по SSH")
        if name in ("diff", "apply"):
            sp.add_argument("--fail-on-conflict", action="store_true", help="код выхода 3, если есть конфликты")
        if name == "apply":
            sp.add_argument("--files", nargs="*", help="Список конкретных файлов для применения")
        if name == "rollback":
            sp.add_argument("--rollback-id", required=True)


def _apply_exit(applied, env: Any, ctx: CliContext, json_mode: bool, fail_on_conflict: bool) -> int:
    if json_mode:
        ctx.emit(
            {
                "type": "sync.apply", "staging_id": applied.staging_id, "status": applied.status,
                "applied": list(applied.applied), "conflict_copies": list(applied.conflict_copies),
                "skipped": list(applied.skipped), "conflicts": list(applied.conflicts),
                "rollback_id": applied.rollback_id, "errors": list(applied.errors),
            },
            env.stdout,
        )
    else:
        env.out(
            f"apply ({applied.staging_id}): применено={len(applied.applied)}, "
            f"сохранено конфликтных копий={len(applied.conflict_copies)}, "
            f"пропущено={len(applied.skipped)}"
        )
        for c in applied.conflict_copies:
            env.out(f"  конфликт сохранён рядом: {c}")
    if applied.status != "complete" or applied.errors:
        env.err(f"apply status={applied.status}; rollback_id={applied.rollback_id}")
        for error in applied.errors:
            env.err(error)
        return EXIT_PARTIAL
    if fail_on_conflict and (applied.conflicts or applied.conflict_copies):
        return EXIT_CONFLICT
    return EXIT_OK


def _handle_sync(args: argparse.Namespace, ctx: CliContext) -> int:
    env = ctx.make_env(ctx.cfg)
    cfg = env.cfg
    if cfg.server is None:
        env.err("ошибка синхронизации: в конфигурации отсутствует раздел [server]")
        return EXIT_USAGE
    owner_id = args.owner_id or cfg.server.owner_id
    staging_id = args.staging_id
    json_mode = getattr(args, "json", False)
    try:
        if args.sync_cmd == "preview":
            if args.live:
                kr, kh = env.require_ssh()
                res = dry_run_preview(cfg, owner_id=owner_id, staging_id=staging_id, key_resolver=kr,
                                      known_hosts_lines=kh, runner=env.runner)
                env.out(
                    f"live preview ({staging_id}): кандидатов={len(res.preview.files)}, "
                    f"добавлено={len(res.added)}, обновлено={len(res.updated)}, "
                    f"исключено={res.preview.excluded_count}\nназначение: {res.preview.destination}"
                )
                return EXIT_OK
            prev = offline_upload_preview(cfg, owner_id=owner_id, staging_id=staging_id)
            if json_mode:
                ctx.emit({"type": "sync.preview", "staging_id": staging_id, "files": list(prev.files),
                          "excluded": prev.excluded_count, "destination": prev.destination}, env.stdout)
                return EXIT_OK
            env.out(f"offline preview ({staging_id}): файлов={len(prev.files)}, "
                    f"исключено={prev.excluded_count}\nназначение: {prev.destination}")
            for f in prev.files:
                env.out(f"  + {f}")
            return EXIT_OK

        if args.sync_cmd == "upload":
            kr, kh = env.require_ssh()
            if env.server_mode:
                try:
                    out = run_upload(cfg, env.owner(), owner_id=owner_id, staging_label=staging_id, key_resolver=kr,
                                     known_hosts_lines=kh, runner=env.runner)
                except UploadError as exc:
                    env.err(f"ошибка загрузки: {exc}")
                    return EXIT_USAGE
                if json_mode:
                    ctx.emit({"type": "sync.upload", "state": out.state, "upload_id": out.upload_id,
                              "workspace_revision": out.workspace_revision, "manifest_sha256": out.manifest_sha256,
                              "verified_manifest_sha256": out.verified_manifest_sha256, "error_code": out.error_code,
                              "unknown_effect": out.unknown_effect, "source_changed": out.source_changed}, env.stdout)
                else:
                    env.out(f"upload: state={out.state} ревизия={out.workspace_revision} "
                            f"sha256={out.manifest_sha256[:16]} upload_id={out.upload_id}")
                if out.active:
                    return EXIT_OK
                if out.source_changed:
                    return EXIT_CONFLICT
                return EXIT_UNKNOWN if out.state == "unknown" else EXIT_PARTIAL
            rev = upload_staging(cfg, owner_id=owner_id, staging_id=staging_id, key_resolver=kr,
                                 known_hosts_lines=kh, runner=env.runner)
            env.out(f"upload готов: ревизия={rev.revision}  файлов={rev.files_count}  "
                    f"байт={rev.total_bytes}  sha256={rev.manifest_sha256[:16]}")
            return EXIT_OK

        if args.sync_cmd == "download":
            kr, kh = env.require_ssh()
            if env.server_mode:
                if not args.run:
                    env.err("ошибка: в серверном режиме скачивается результат прогона: harness sync download --run <run-uuid>")
                    return EXIT_USAGE
                if not ctx.is_uuid(args.run):
                    env.err("ошибка: --run должен быть UUID прогона")
                    return EXIT_USAGE
                result = env.owner().run_result(args.run)
                dl = download_run_result(cfg, owner_id=owner_id, result=result, staging_id=staging_id,
                                         key_resolver=kr, known_hosts_lines=kh, runner=env.runner, reuse_existing=True)
                if json_mode:
                    ctx.emit({"type": "sync.download", "staging_id": staging_id, "run_id": result.run_id,
                              "files": list(dl.download.files), "deleted": list(dl.deleted),
                              "result_digest": dl.result_digest}, env.stdout)
                else:
                    env.out(f"download готов ({staging_id}): файлов={len(dl.download.files)} удалений={len(dl.deleted)} "
                            f"в {dl.download.local_staging_dir}")
                return EXIT_OK
            dres = download_staging(cfg, owner_id=owner_id, staging_id=staging_id, key_resolver=kr,
                                    known_hosts_lines=kh, runner=env.runner)
            env.out(f"download готов ({dres.staging_id}): скачано файлов={len(dres.files)} в {dres.local_staging_dir}")
            return EXIT_OK

        if args.sync_cmd == "diff":
            diff = compute_local_diff(cfg, owner_id=owner_id, staging_id=staging_id)
            if json_mode:
                ctx.emit({"type": "sync.diff", **diff.to_dict()}, env.stdout)
            else:
                env.out(f"diff ({staging_id}): новых={len(diff.added)}, изменено={len(diff.modified)}, "
                        f"конфликтов={len(diff.conflicts)}, без изменений={len(diff.unchanged)}")
                for entry in diff.entries:
                    if entry.status in {"added", "modified", "conflict"}:
                        env.out(f"[{entry.status.upper()}] {entry.path}")
                        if entry.unified_diff:
                            env.out(entry.unified_diff.rstrip())
            return EXIT_CONFLICT if args.fail_on_conflict and diff.conflicts else EXIT_OK

        if args.sync_cmd == "apply":
            cli_mod = sys.modules.get("harness.cli") or sys.modules.get("sqwidix.cli")
            apply_fn = (
                getattr(cli_mod, "apply_local_diff", _sync_transport.apply_local_diff)
                if cli_mod is not None
                else _sync_transport.apply_local_diff
            )
            applied = apply_fn(cfg, owner_id=owner_id, staging_id=staging_id,
                               selected_files=args.files if args.files else None)
            return _apply_exit(applied, env, ctx, json_mode, args.fail_on_conflict)

        if args.sync_cmd == "rollback":
            rolled = rollback_local_diff(cfg, owner_id=owner_id, staging_id=staging_id, rollback_id=args.rollback_id)
            if json_mode:
                ctx.emit({"type": "sync.rollback", "staging_id": staging_id, "status": rolled.status,
                          "applied": list(rolled.applied), "errors": list(rolled.errors)}, env.stdout)
            else:
                env.out(f"rollback ({staging_id}): статус={rolled.status}, восстановлено={len(rolled.applied)}")
            for error in rolled.errors:
                env.err(error)
            return EXIT_OK if rolled.status == "rolled_back" and not rolled.errors else EXIT_PARTIAL
    except (PreviewError, TransportError) as exc:
        env.err(f"ошибка синхронизации: {exc}")
        return EXIT_USAGE
    except (OwnerClientError, UnsupportedOwnerOperation) as exc:
        return env.fail(exc, json_mode=json_mode)
    except ConfigError as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    return EXIT_USAGE


# ---- server -----------------------------------------------------------------

_OPEN_OPERATION = ("queued", "running")


def _operation_exit(view: dict) -> int:
    state = view.get("state")
    if state == "completed":
        return EXIT_OK
    if state == "failed":
        return EXIT_PARTIAL
    return EXIT_UNKNOWN


def _evidence_line(view: dict) -> str:
    parts = [f"операция={view.get('operation_id')}", f"состояние={view.get('state')}"]
    if view.get("workspace_revision"):
        parts.append(f"ревизия={view['workspace_revision']}")
    if view.get("cwd_ref"):
        parts.append(f"рабочая_копия={view['cwd_ref']}")
    if view.get("exit_status") is not None:
        parts.append(f"exit={view['exit_status']}")
    if view.get("error_code"):
        parts.append(f"причина={view['error_code']}")
    if view.get("stdout_ref"):
        parts.append(f"stdout={view['stdout_ref']}")
    if view.get("stderr_ref"):
        parts.append(f"stderr={view['stderr_ref']}")
    return " | ".join(parts)


def _register_server(sub) -> None:
    srv_p = sub.add_parser("server", help="Управление подключённым сервером и пресетами проверок")
    srv_sub = srv_p.add_subparsers(dest="server_cmd", required=True)

    srv_status = srv_sub.add_parser("status")
    srv_status.add_argument("--config")
    srv_status.add_argument("--server-id")
    srv_status.add_argument("--offline", action="store_true")
    srv_status.add_argument("--json", action="store_true")

    srv_worker = srv_sub.add_parser("worker")
    srv_worker.add_argument("action", choices=["start", "stop", "restart"])
    srv_worker.add_argument("--config")
    srv_worker.add_argument("--server-id")
    srv_worker.add_argument("--offline", action="store_true")
    srv_worker.add_argument("--no-wait", action="store_true", help="не ждать итог: показать принятую операцию (queued)")
    srv_worker.add_argument("--json", action="store_true")

    srv_check = srv_sub.add_parser("check")
    srv_check.add_argument("preset", choices=sorted(CHECK_PRESETS))
    srv_check.add_argument("--config")
    srv_check.add_argument("--server-id")
    srv_check.add_argument("--offline", action="store_true")
    srv_check.add_argument("--revision", help="ссылка активной ревизии входа (по умолчанию — новейшая не снятая)")
    srv_check.add_argument("--run-id", help="UUID прогона: git-пресеты накладывают его результат на копию входа")
    srv_check.add_argument("--deadline", type=int, default=120, help="срок проверки, секунд (1–600)")
    srv_check.add_argument("--no-wait", action="store_true", help="не ждать итог: показать принятую операцию (queued)")
    srv_check.add_argument("--json", action="store_true")

    srv_clean = srv_sub.add_parser("clean")
    srv_clean.add_argument("--keep", type=int, default=3)
    srv_clean.add_argument("--config")
    srv_clean.add_argument("--server-id")
    srv_clean.add_argument("--offline", action="store_true")
    srv_clean.add_argument("--execute", action="store_true", help="после показа точного набора исполнить именно этот preview")
    srv_clean.add_argument("--no-wait", action="store_true", help="не ждать итог исполнения")
    srv_clean.add_argument("--json", action="store_true")


def _server_operation(env: Any, ctx: CliContext, api, srv_id: str) -> int:
    args = env.args
    json_mode = getattr(args, "json", False)
    wait = not getattr(args, "no_wait", False)
    if args.server_cmd == "worker":
        res = api.worker_control(srv_id, args.action, wait=wait)
        view = res["operation"]
        if json_mode:
            ctx.emit({"type": "server.worker", "operation": view}, env.stdout)
        else:
            after = (view.get("observation") or {}).get("after") or {}
            env.out(f"воркер на {srv_id}: действие={args.action} -> {_evidence_line(view)}"
                    + (f" | наблюдаемо: {after.get('state')} (pid={after.get('pid')}, {after.get('observed_at')})" if after else ""))
            if view.get("state") in _OPEN_OPERATION:
                env.err("команда принята сервером, но не завершена: итог — harness server worker с тем же --server-id позже")
            if view.get("state") == "unknown":
                env.err("исход не установлен: служба не подтвердила цель; проверьте `harness server status`/doctor")
        return _operation_exit(view)
    if args.server_cmd == "check":
        res = api.run_check_preset(srv_id, args.preset, workspace_revision=args.revision, run_id=args.run_id,
                                   deadline_s=args.deadline, wait=wait)
        view = res["operation"]
        if json_mode:
            ctx.emit({"type": "server.check", "operation": view}, env.stdout)
        else:
            env.out(f"пресет {args.preset} на {srv_id}: {_evidence_line(view)}")
            for artifact in view.get("artifacts") or []:
                env.out(f"  артефакт: {artifact.get('path')} ({artifact.get('size')} байт) -> {artifact.get('ref')}")
            if view.get("state") in _OPEN_OPERATION:
                env.err("команда принята сервером, но не завершена; сверьте итог по operation_id — harness server check с тем же --server-id позже")
            if view.get("state") == "unknown":
                env.err("исход не установлен: результат проверки не подтверждён; проверьте операцию по operation_id")
        return _operation_exit(view)
    preview = api.cleanup_preview(srv_id, args.keep)
    items = preview["observation"]["items"]
    if json_mode:
        ctx.emit({"type": "server.clean.preview", "operation": preview}, env.stdout)
    else:
        env.out(f"очистка на {srv_id}: кандидатов={len(items)} digest={preview['observation']['digest']} preview={preview['operation_id']}")
        for item in items:
            env.out(f"  {item['kind']}: {item['path']} ({item['fingerprint']['files']} файлов, {item['fingerprint']['bytes']} байт)")
    if not args.execute:
        if not json_mode:
            env.err("это только preview: ничего не удалено; --execute исполняет ровно этот набор")
        return EXIT_OK
    done = api.cleanup_execute(preview, wait=wait)
    if json_mode:
        ctx.emit({"type": "server.clean.execute", "operation": done}, env.stdout)
    else:
        counts = (done.get("observation") or {}).get("counts")
        env.out(f"исполнение: {_evidence_line(done)}" + (f" | выполнено={counts['completed']} конфликтов={counts['conflict']} неизвестно={counts['unknown']}"
                                                          if isinstance(counts, dict) else ""))
        for item in (done.get("observation") or {}).get("items") or []:
            if item.get("status") != "completed":
                env.err(f"  {item['status']}: {item['path']} ({item.get('reason')})")
        if done.get("state") in _OPEN_OPERATION:
            env.err("очистка принята сервером, но не завершена; ничего не считать удалённым; итог — harness server clean позже")
        if done.get("state") == "unknown":
            env.err("исход не установлен: что именно удалено — неизвестно; сверьте операцию по operation_id до повтора")
    return _operation_exit(done) if done.get("state") != "completed" else (
        EXIT_PARTIAL if any(i.get("status") != "completed" for i in (done.get("observation") or {}).get("items") or []) else EXIT_OK)


def _handle_server(args: argparse.Namespace, ctx: CliContext) -> int:
    env = ctx.make_env(ctx.cfg)
    cfg = env.cfg
    try:
        if env.server_mode:
            api = env.owner() if env.client is None else env.client
            srv_id = getattr(args, "server_id", None) or cfg.server.require_node_id()
        else:
            if env.client is None and cfg.server is not None and not getattr(args, "offline", False):
                env.err("ошибка конфигурации: профиль [server] требует раздел [owner] (no local fallback); "
                        "локальный адаптер — только --offline")
                return EXIT_USAGE
            api = env.client or LocalOfflineSwarmdeckClient(cfg)
            srv_id = getattr(args, "server_id", None) or (cfg.server.server_id if cfg.server else "local")
            if env.client is None:
                env.err("локальный offline-адаптер (явный --offline или конфигурация без [server])")
    except (OwnerClientError, UnsupportedOwnerOperation) as exc:
        return env.fail(exc, json_mode=getattr(args, "json", False))
    except (ConfigError, ProfileError) as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    try:
        if args.server_cmd == "status":
            st = api.server_status(srv_id)
            if getattr(args, "json", False):
                ctx.emit({"type": "server.status", "node": st}, env.stdout)
                return EXIT_OK
            if env.server_mode:
                env.out(f"сервер: {st.get('node_id', srv_id)} ({st.get('host', 'unknown')}) | enabled={st.get('enabled')} | "
                        f"approval={st.get('approval_state')} | last_seen={st.get('last_seen_at')} | метрики: {st.get('metrics')}")
                env.err("это профиль и последние метрики узла, а не готовность модели или JEV")
            else:
                env.out(
                    f"сервер: {st.get('server_id', srv_id)} ({st.get('host', 'unknown')}) | "
                    f"воркер: {st.get('worker', 'unknown')} | CPU: {st.get('cpu_load', 0)} | "
                    f"RAM: {st.get('ram_used_mb', 0)}/{st.get('ram_total_mb', 0)} MB | "
                    f"диск свободно: {st.get('disk_free_gb', 0)} GB"
                )
            return EXIT_OK
        if env.server_mode:
            return _server_operation(env, ctx, api, srv_id)
        if args.server_cmd == "worker":
            res = api.worker_control(srv_id, args.action)
            env.out(f"воркер на {srv_id}: действие={res['action']} -> статус={res['worker']}")
            return EXIT_OK
        if args.server_cmd == "check":
            res = api.run_check_preset(srv_id, args.preset)
            env.out(f"пресет проверки {res['preset']} на {srv_id}: {res['status']}")
            return EXIT_OK
        if args.server_cmd == "clean":
            res = api.clean_staging(srv_id, keep=args.keep)
            env.out(f"очистка staging на {srv_id}: оставлено={res['keep']}, удалено={res['removed']}")
            return EXIT_OK
    except (OwnerClientError, UnsupportedOwnerOperation) as exc:
        return env.fail(exc)
    except ConfigError as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    except Exception as exc:  # noqa: BLE001
        env.err(f"ошибка сервера: {exc}")
        return EXIT_USAGE
    return EXIT_USAGE


# ---- self-install -----------------------------------------------------------

def _register_self_install(sub) -> None:
    sel_p = sub.add_parser("self-install", help="Установить воркер на существующий сервер по SSH")
    sel_sub = sel_p.add_subparsers(dest="self_cmd", required=True)

    def add_install_target(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--host", required=True, help="IP или ASCII-имя хоста")
        sp.add_argument("--user", default="root", help="SSH-пользователь")
        sp.add_argument("--workspace", required=True, help="выделенный абсолютный каталог на сервере")
        sp.add_argument("--fingerprint", required=True, help="отпечаток host-ключа SHA256:...")
        sp.add_argument("--port", type=int, default=22)
        _add_ssh(sp)
        sp.add_argument("--json", action="store_true")

    def add_install_id(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--install-id", required=True, help="идентификатор из квитанции apply")

    for name in ("plan", "apply", "verify", "rollback"):
        sp = sel_sub.add_parser(name)
        add_install_target(sp)
        if name in {"apply", "plan"}:
            sp.add_argument("--skills-dir", help="каталог с дополнительными skills/*.md")
            sp.add_argument("--model", default="local")
            sp.add_argument("--model-url", default="http://127.0.0.1:12040/v1")
            sp.add_argument("--jev-url", default="http://127.0.0.1:12043")
        if name in {"verify", "rollback"}:
            add_install_id(sp)
    sel_doc = sel_sub.add_parser("doctor", help="Проверить SSH-доступ и prerequisites сервера")
    add_install_target(sel_doc)


def _installer_from_env(env: Any) -> SelfInstaller:
    args = env.args
    key_file = getattr(args, "key_file", None) or getenv("SSH_KEY_FILE", env.environ)
    if not key_file:
        raise SelfInstallError("нужен --key-file (или SQWIDIX_SSH_KEY_FILE)")
    known_hosts = getattr(args, "known_hosts", None) or getenv("KNOWN_HOSTS", env.environ)
    if not known_hosts or not Path(known_hosts).is_file():
        raise SelfInstallError("нужен --known-hosts (или SQWIDIX_KNOWN_HOSTS)")
    target = InstallTarget(
        host=args.host, user=args.user, workspace=args.workspace,
        fingerprint=args.fingerprint, port=args.port,
    )
    return SelfInstaller(target, runner=env.runner, key_file=key_file, known_hosts_file=known_hosts)


def _handle_self_install(args: argparse.Namespace, ctx: CliContext) -> int:
    env = ctx.make_env(ctx.cfg)
    try:
        installer = _installer_from_env(env)
    except (SelfInstallError, ProfileError, TransportError) as exc:
        env.err(f"ошибка self-install: {exc}")
        return EXIT_USAGE
    try:
        if args.self_cmd == "doctor":
            result = {"mode": MODE_SELF_INSTALL, "preflight": installer.preflight(), "ssh": {
                "host": installer.target.host, "user": installer.target.user, "workspace": installer.target.workspace,
            }}
        elif args.self_cmd in {"plan", "apply"}:
            skills: dict[str, str] = {}
            skills_dir = getattr(args, "skills_dir", None)
            if skills_dir:
                base = Path(skills_dir)
                if not base.is_dir():
                    raise SelfInstallError(f"каталог skills не найден: {skills_dir}")
                for path in sorted(base.rglob("*.md")):
                    if path.is_symlink() or not path.is_file():
                        raise SelfInstallError("skills должны быть обычными Markdown-файлами без симлинков")
                    skills["skills/" + str(path.relative_to(base)).replace(os.sep, "/")] = path.read_text(encoding="utf-8")
            manifest = default_manifest(installer.target, skills=skills, model=args.model,
                                        model_url=args.model_url, jev_url=args.jev_url)
            result = installer.apply(manifest, execute=args.self_cmd == "apply")
        elif args.self_cmd == "verify":
            result = installer.verify(args.install_id)
        elif args.self_cmd == "rollback":
            result = installer.rollback(args.install_id, execute=True)
        else:
            return EXIT_USAGE
    except (SelfInstallError, OSError, UnicodeError) as exc:
        env.err(f"self-install: {exc}")
        return EXIT_UNAVAILABLE
    if args.json:
        ctx.emit(result, env.stdout)
    else:
        env.out(f"self-install: {args.self_cmd} | " + json.dumps(result, ensure_ascii=False, sort_keys=True))
    if args.self_cmd == "verify" and not result.get("in_sync", True):
        return EXIT_PARTIAL
    return EXIT_OK


# ---- parity -----------------------------------------------------------------

def _register_parity(sub) -> None:
    par_p = sub.add_parser("parity")
    par_sub = par_p.add_subparsers(dest="parity_cmd", required=True)
    par_list = par_sub.add_parser("list", help="каталог действий (без сети)")
    par_list.add_argument("--area")
    par_list.add_argument("--json", action="store_true")
    par_run = par_sub.add_parser("run", help="выполнить ОДНО действие каталога; произвольных путей нет")
    par_run.add_argument("action")
    par_run.add_argument("--param", "-p", action="append", default=[], metavar="ИМЯ=ЗНАЧЕНИЕ")
    par_run.add_argument("--params-json", help="параметры одним JSON-объектом (для десктопа)")
    par_run.add_argument("--revision", help="ревизия объекта из чтения: без неё изменение существующего отказывает")
    par_run.add_argument("--command-id", help="UUID команды: повтор с тем же id не создаёт второй эффект")
    par_run.add_argument("--yes", action="store_true", help="подтвердить действие, которое меняет состояние или тратит деньги")
    par_run.add_argument("--config")
    par_run.add_argument("--json", action="store_true")


def _parity_params(args: argparse.Namespace) -> dict:
    params: dict = {}
    if args.params_json:
        try:
            loaded = json.loads(args.params_json)
        except ValueError:
            raise pc.ParityError("--params-json: нужен JSON-объект") from None
        if not isinstance(loaded, dict):
            raise pc.ParityError("--params-json: нужен JSON-объект")
        params.update(loaded)
    for item in args.param:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise pc.ParityError(f"--param {item!r}: нужен вид ИМЯ=ЗНАЧЕНИЕ")
        if name in params:
            raise pc.ParityError(f"--param {name}: параметр указан дважды")
        params[name] = value
    return params


def _handle_parity(args: argparse.Namespace, ctx: CliContext) -> int:
    env = ctx.make_env(ctx.cfg)
    if args.parity_cmd == "list":
        frame = pc.catalog_frame()
        rows = [a for a in frame["actions"] if not args.area or a["area"] == args.area]
        if args.json:
            ctx.emit({**frame, "actions": rows}, env.stdout)
        else:
            for a in rows:
                env.out(f"{a['id']:<26} {a['kind']:<8} {a['method']:<6} {a['path']}  # {a['title']}")
        return EXIT_OK
    json_mode = args.json
    try:
        params = _parity_params(args)
        action = pc.BY_ID.get(args.action)
        if action is None:
            raise pc.ParityError("неизвестное действие (harness parity list)")
        if env.cfg.owner is None:
            env.err("ошибка конфигурации: parity работает только с [owner] (серверный режим, без локального запасного пути)")
            return EXIT_USAGE
        if action.mutation:
            built = pc.build_request(args.action, params, revision=args.revision, command_id=args.command_id, confirmed=args.yes)
            if built.command_id:
                env.err(f"command_id={built.command_id}")
            args.command_id = built.command_id or args.command_id
        if action.style != "composite" and not action.mutation:
            pc.build_request(args.action, params, revision=args.revision)
        client = env.owner()
        frame = pc.run_action(client, args.action, params, revision=args.revision, command_id=args.command_id, confirmed=args.yes)
    except pc.ParityError as exc:
        env.err(f"ошибка: {exc}")
        if json_mode:
            ctx.emit({"type": "error", "message": str(exc), "code": "invalid_argument", "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE
    except (OwnerClientError, UnsupportedOwnerOperation) as exc:
        return env.fail(exc, json_mode=json_mode)
    except (ConfigError, ProfileError) as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    ctx.emit(frame, env.stdout) if json_mode else env.out(json.dumps(frame.get("data", frame), ensure_ascii=False, indent=2))
    return EXIT_OK


# ---- desktop-resources & execution-policy -----------------------------------

def _register_owner_settings(sub, group: str, actions: tuple[str, ...]) -> None:
    settings_p = sub.add_parser(group)
    settings_sub = settings_p.add_subparsers(dest="settings_cmd", required=True)
    for action in actions:
        sp = settings_sub.add_parser(action)
        sp.add_argument("--config")
        sp.add_argument("--json", action="store_true", help="одна JSON-квитанция в stdout")
        if action == "set":
            sp.add_argument("--expected-revision", required=True, help="ревизия из явного show; при replay не менять")
            sp.add_argument("--command-id", required=True, help="UUID; unknown повторять только с тем же UUID и телом")
            if group == "desktop-resources":
                sp.add_argument("--tasks-max", required=True, type=int)
                sp.add_argument("--memory-max-mib", required=True, type=int)
                sp.add_argument("--cpu-quota-percent", required=True, type=int)
            else:
                sp.add_argument("--settings-json", required=True, help="полный settings из show с намеренными изменениями (JSON, не путь)")


def _handle_owner_settings(args: argparse.Namespace, ctx: CliContext) -> int:
    env = ctx.make_env(ctx.cfg)
    try:
        body = None
        desktop = args.cmd == "desktop-resources"
        if args.settings_cmd == "set":
            if desktop:
                body = desktop_resources.update(args.expected_revision, args.command_id, {
                    "tasks_max": args.tasks_max, "memory_max_mib": args.memory_max_mib,
                    "cpu_quota_percent": args.cpu_quota_percent,
                })
            else:
                body = execution_policy.update(args.expected_revision, args.command_id,
                                               execution_policy.settings_json(args.settings_json))
        api = env.owner()
        if desktop:
            value = api.set_desktop_resources(**body) if body else api.desktop_resources()
            kind = "desktop.resources"
        elif args.settings_cmd == "models":
            value, kind = api.execution_models(), "execution.models"
        else:
            value = api.set_execution_policy(**body) if body else api.execution_policy()
            kind = "execution.policy"
        if args.json:
            ctx.emit({"type": kind, **value, **({"command_id": body["command_id"]} if body else {})}, env.stdout)
        else:
            env.out(json.dumps(value, ensure_ascii=False, indent=2))
            if args.settings_cmd != "models":
                env.err("Изменения применяются только к новой работе; текущая работа не прерывается.")
            if not desktop:
                env.err("context_tokens — локальный порог сжатия, не lifetime-расход или гарантия ёмкости upstream. "
                        "Резервные попытки — всего, не на каждую модель; declared не подтверждает работоспособность, available=null — неизвестно.")
        return EXIT_OK
    except (OwnerClientError, ConfigError, ValueError, UnsupportedOwnerOperation) as exc:
        if isinstance(exc, OwnerClientError) and exc.outcome_unknown:
            env.err("Исход неизвестен: сохраните тело и UUID; явный replay — только та же команда. show не является квитанцией команды.")
        if isinstance(exc, ConfigError):
            return env.fail(ValueError("owner configuration required"), json_mode=args.json)
        if isinstance(exc, OwnerClientError):
            safe_codes = {"operation_unknown", "stale_revision", "idempotency_conflict", "unauthenticated",
                          "forbidden", "validation_error", "network_error", "dependency_unavailable",
                          "invalid_response", "unsupported_feature"}
            safe = OwnerClientError(status=exc.status, code=("operation_unknown" if exc.outcome_unknown else
                                    exc.code if exc.code in safe_codes else "remote_error"),
                                    outcome_unknown=exc.outcome_unknown, login_required=exc.login_required)
            return env.fail(safe, json_mode=args.json)
        return env.fail(exc, json_mode=args.json)


# ---- desktop-workspace ------------------------------------------------------

def _register_desktop_workspace(sub) -> None:
    sub.add_parser("desktop-workspace")


def _raw_desktop_workspace(argv: list[str], *, stdin=None, stdout=None) -> int | None:
    if argv and argv[0] == "desktop-workspace":
        from .desktop_workspace import main as desktop_workspace_main

        return desktop_workspace_main(argv[1:], stdin=stdin, stdout=stdout)
    return None


def _handle_desktop_workspace(_args: argparse.Namespace, _ctx: CliContext) -> int:
    return EXIT_USAGE


# ---- sidecar ----------------------------------------------------------------

def _register_sidecar(sub) -> None:
    sidecar_p = sub.add_parser("sidecar")
    sidecar_p.add_argument("--config")
    sidecar_p.add_argument("--json", action="store_true", required=True, help="JSONL протокол (обязателен)")
    sidecar_p.add_argument("--trusted-command", action="append", default=[], metavar="NAME=SHA256")
    sidecar_p.add_argument("--trusted-mcp-file", metavar="FILE")
    _add_cycle_profile_option(sidecar_p)


def _handle_sidecar(args: argparse.Namespace, ctx: CliContext) -> int:
    from .sidecar import SidecarServer

    env = ctx.make_env(ctx.cfg)
    deps_fn = None
    if env.deps is not None:
        fixed = env.deps
        deps_fn = lambda _cfg, _cmd: fixed
    return SidecarServer(
        env.cfg,
        trusted_project_commands=ctx.trusted_command_hashes(args.trusted_command),
        trusted_mcp_file=Path(args.trusted_mcp_file) if args.trusted_mcp_file else None,
        stdin=env.stdin if env.stdin is not None else sys.stdin,
        stdout=env.stdout if env.stdout is not None else sys.stdout,
        stderr=env.stderr if env.stderr is not None else sys.stderr,
        deps_factory=deps_fn,
    ).serve()


# ---- handoff ----------------------------------------------------------------

def _register_handoff(sub) -> None:
    handoff_p = sub.add_parser("handoff", help="Терминальный статус и квитанция передачи сессии (даже после смерти агента)")
    handoff_p.add_argument("session_id")
    handoff_p.add_argument("--config")
    handoff_p.add_argument("--json", action="store_true")
    handoff_p.add_argument("--finalize", action="store_true", help="совместимость: прерванные попытки закрываются при чтении")


def _handle_handoff(args: argparse.Namespace, ctx: CliContext) -> int:
    env = ctx.make_env(ctx.cfg)
    sid = args.session_id
    if not SESSION_ID.fullmatch(sid):
        env.err(f"недопустимое имя сессии: {sid!r}")
        return EXIT_USAGE
    if sid.startswith("eph-"):
        env.err(f"сессия {sid} эфемерная: терминального статуса на диске нет")
        return EXIT_USAGE
    session_dir = Path(env.cfg.session.dir) / sid
    try:
        receipt = load_handoff(session_dir)
    except HandoffBusy as exc:
        env.err(str(exc))
        return EXIT_PARTIAL
    except HandoffError as exc:
        env.err(f"терминальный статус не подтверждён: {exc}")
        return EXIT_PARTIAL
    if receipt is None:
        env.err(f"у сессии {sid} ещё нет терминального статуса")
        return EXIT_PARTIAL
    if args.json:
        ctx.emit({"type": "handoff.terminal", **receipt.to_dict()}, env.stdout)
    else:
        env.out(f"сессия {sid}: статус={receipt.status}, исход={receipt.outcome}, причина={receipt.stop_reason}")
        env.out(f"продолжение: {receipt.continuation.get('resume_command', 'нет')}")
    return EXIT_OK


# ---- web --------------------------------------------------------------------

def _register_web(sub) -> None:
    web_p = sub.add_parser("web", help="Тонкий локальный HTTP/SSE/WS шлюз (status, review, steer)")
    web_p.add_argument("--host", default="127.0.0.1", help="Адрес привязки (по умолчанию 127.0.0.1; wildcard запрещён)")
    web_p.add_argument("--port", type=int, default=0, help="TCP-порт (0 — свободный порт)")
    web_p.add_argument("--session", dest="session_id", default=None, help="Идентификатор сессии для просмотра")
    web_p.add_argument("--allow-non-loopback", action="store_true", help="Явно разрешить не-loopback адрес (wildcard запрещён)")
    web_p.add_argument("--pairing-store", default=None, help="Путь к 0600 JSON-файлу PairingStore")
    web_p.add_argument("--config", default=None, help="Путь к конфигурации")
    web_p.add_argument("--once-info", action="store_true", help="Поднять шлюз, вывести bootstrap-информацию и сразу завершиться")
    web_p.add_argument("--json", action="store_true", help="Вывести JSON-объект в stdout")


def _handle_web(args: argparse.Namespace, ctx: CliContext) -> int:
    env = ctx.make_env(ctx.cfg)
    json_mode = bool(getattr(args, "json", False))
    try:
        canonical_host = validate_web_bind_host(
            args.host,
            allow_non_loopback=bool(getattr(args, "allow_non_loopback", False)),
        )
    except WebAuthConfigError as exc:
        env.err(f"ошибка web: {exc}")
        if json_mode:
            ctx.emit({"type": "error", "code": exc.code, "message": str(exc), "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE

    if type(args.port) is not int or not (0 <= args.port <= 65535):
        msg = f"недопустимый порт: {args.port!r}"
        env.err(f"ошибка web: {msg}")
        if json_mode:
            ctx.emit({"type": "error", "code": "invalid_port", "message": msg, "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE

    session_id = getattr(args, "session_id", None)
    session_dir: Path | None = None
    if session_id is not None:
        if not SESSION_ID.fullmatch(session_id):
            msg = f"недопустимое имя сессии: {session_id!r}"
            env.err(f"ошибка web: {msg}")
            if json_mode:
                ctx.emit({"type": "error", "code": "invalid_session", "message": msg, "exit_code": EXIT_USAGE}, env.stdout)
            return EXIT_USAGE
        try:
            cfg = ctx.resolve_config(args)
            session_dir = Path(cfg.session.dir) / session_id
        except (ConfigError, OSError) as exc:
            env.err(f"ошибка конфигурации: {exc}")
            if json_mode:
                ctx.emit({"type": "error", "code": "invalid_config", "message": str(exc), "exit_code": EXIT_USAGE}, env.stdout)
            return EXIT_USAGE

    pairing_path = Path(args.pairing_store) if getattr(args, "pairing_store", None) else None
    try:
        gw = build_web_gateway(
            host=canonical_host,
            port=args.port,
            allow_non_loopback=bool(getattr(args, "allow_non_loopback", False)),
            session_id=session_id,
            session_dir=session_dir,
            pairing_storage_path=pairing_path,
        )
    except (WebAuthConfigError, OSError) as exc:
        env.err(f"ошибка запуска web gateway: {exc}")
        if json_mode:
            ctx.emit({"type": "error", "code": "gateway_start_error", "message": str(exc), "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE

    try:
        bootstrap_token = gw.issue_bootstrap_token()
        info = {
            "type": "web.gateway",
            "host": gw.bind_host,
            "port": gw.port,
            "base_url": gw.base_url,
            "bootstrap_url": gw.bootstrap_url(bootstrap_token),
            "session_id": session_id,
            "capabilities": list(WEB_CAPABILITIES),
            "allow_non_loopback": bool(getattr(args, "allow_non_loopback", False)),
            "pairing_store": str(pairing_path) if pairing_path is not None else None,
            "once": bool(getattr(args, "once_info", False)),
        }
        if json_mode:
            ctx.emit(info, env.stdout)
        else:
            env.out(f"sqwidix web: {info['base_url']} (capabilities: {', '.join(WEB_CAPABILITIES)})")
            env.out(f"bootstrap: {info['bootstrap_url']}")
        if getattr(args, "once_info", False):
            return EXIT_OK
        gw.serve_forever()
        return EXIT_OK
    except KeyboardInterrupt:
        return EXIT_OK
    finally:
        gw.close()


sync_plugin = CliPlugin(name="sync", register=_register_sync, handler=_handle_sync)
server_plugin = CliPlugin(name="server", register=_register_server, handler=_handle_server)
self_install_plugin = CliPlugin(name="self-install", register=_register_self_install, handler=_handle_self_install)
parity_plugin = CliPlugin(
    name="parity", register=_register_parity, handler=_handle_parity,
    internal=True, help_text="Типизированные действия владельца (как у десктопа)",
)
desktop_resources_plugin = CliPlugin(
    name="desktop-resources",
    register=lambda sub: _register_owner_settings(sub, "desktop-resources", ("show", "set")),
    handler=_handle_owner_settings,
    internal=True, help_text="Лимиты ресурсов десктопа (show/set)",
)
desktop_workspace_plugin = CliPlugin(
    name="desktop-workspace",
    register=_register_desktop_workspace,
    handler=_handle_desktop_workspace,
    internal=True, help_text="Служебный мост рабочей папки для десктопа",
    needs_config=False, raw_dispatch=_raw_desktop_workspace,
)
execution_policy_plugin = CliPlugin(
    name="execution-policy",
    register=lambda sub: _register_owner_settings(sub, "execution-policy", ("show", "models", "set")),
    handler=_handle_owner_settings,
    internal=True, help_text="Политика исполнения и модели (show/models/set)",
)
sidecar_plugin = CliPlugin(
    name="sidecar", register=_register_sidecar, handler=_handle_sidecar,
    internal=True, help_text="Долгоживущий duplex stdio JSONL sidecar",
)
handoff_plugin = CliPlugin(name="handoff", register=_register_handoff, handler=_handle_handoff)
web_plugin = CliPlugin(
    name="web",
    register=_register_web,
    handler=_handle_web,
    needs_config=False,
    help_text="Тонкий локальный HTTP/SSE/WS шлюз (status, review, steer)",
)

PLUGINS: tuple[CliPlugin, ...] = (
    sync_plugin,
    server_plugin,
    self_install_plugin,
    parity_plugin,
    desktop_resources_plugin,
    desktop_workspace_plugin,
    execution_policy_plugin,
    sidecar_plugin,
    handoff_plugin,
    web_plugin,
)
