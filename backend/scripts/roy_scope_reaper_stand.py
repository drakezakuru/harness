"""Ручной стенд L8-REAPER: настоящие systemd scope и настоящий systemctl.

Запуск (на хосте с systemd, от root или пользователя с правом stop своих scope):
    cd backend && PYTHONPATH=. python scripts/roy_scope_reaper_stand.py

Сценарий: задача помечена done (маркер), но её scope активен из-за ребёнка,
ушедшего в свою сессию (killpg его не достаёт). Реапер снимает scope и пишет
запись в журнал. Живая задача, чужой scope и не-терминальная задача выживают.
Затем lifecycle-остановка cancelled воркером. Все стендовые unit убираются
в конце, включая случай падения проверок.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from swarmdeck.services import roy_worker
from swarmdeck.services.roy_scope_reaper import ScopeController, ScopeJournal, reap_orphan_scopes

PREFIX = "roy-"
UNITS = {
    "done": "roy-job-standdone1",
    "live": "roy-job-standlive1",
    "foreign": "roy-foreign-stand1",
    "cancel": "roy-job-standcancel1",
    "unconfirmed": "roy-job-standunc1",
    "err": "roy-job-standerr1",
}
ESCAPED_CHILD = ["/bin/bash", "-c", "setsid /bin/sleep 300 >/dev/null 2>&1 & exit 0"]
REPORT_STAND = """# REPORT — stand

## Что сделано
- сценарий реапера

## Файлы
- backend/scripts/roy_scope_reaper_stand.py

## Точки подключения
- roy_worker._stop_scope

## Миграции
Не требуются.

## Команды проверки и их итог
- python scripts/roy_scope_reaper_stand.py — 0

## Что не вышло
- ничего
"""


class UnconfirmedApi:
    def __init__(self):
        self.complete_calls = 0

    async def complete(self, job_id, *, lease_epoch, result):
        self.complete_calls += 1
        raise roy_worker.RoyApiError(503, "master down")


class UnexpectedCompleteApi:
    def __init__(self):
        self.complete_calls = 0

    async def complete(self, job_id, *, lease_epoch, result):
        self.complete_calls += 1
        raise OSError("driver broke")


def launch(cfg: roy_worker.WorkerConfig, unit_stem: str) -> None:
    # Параметры scope берём из релиза, вместо модели запускаем безопасный sleep.
    argv = roy_worker.build_launch_argv(cfg, unit_stem.removeprefix(PREFIX), Path("/unused"))
    subprocess.run(
        [*argv[:argv.index("--") + 1], *ESCAPED_CHILD],
        check=True, start_new_session=True, capture_output=True, text=True, timeout=30,
    )


def is_active(unit: str) -> str:
    result = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True)
    return result.stdout.strip()


def make_dir(root: Path, job_id: str, *, finished: bool) -> Path:
    name = f"job-{job_id}"
    directory = root / f"{PREFIX}{name}"
    directory.mkdir(parents=True, exist_ok=True)
    job = roy_worker.ActiveJob(
        job_id=job_id, title="stand", zone="swarmdeck", model=None, role="",
        original_prompt="stand", agent_name=name, agent_dir=directory,
        prompt_file=directory / "p.prompt", log_file=directory / "agent.log",
        report_file=directory / "REPORT.md", pid_file=directory / "roy.pid",
        pid=None, cgroup=True,
    )
    roy_worker.write_job_manifest(job)
    if finished:
        roy_worker.mark_finished(directory)
    return directory


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="roy-reaper-stand-"))
    cfg = roy_worker.WorkerConfig(
        api_base="http://127.0.0.1:8000", node_name="stand", node_id=None, token_file=None,
        zones=("swarmdeck",), work_root=str(root), base_dir=str(root / "roy-base"),
        dirprefix=str(root / PREFIX), roy_bin="/nonexistent", use_cgroups=True,
        retention_days=1,
    )
    started = []
    try:
        for stem in UNITS.values():
            if is_active(stem + ".scope") != "inactive":
                raise RuntimeError(f"стендовый unit занят или недоступен: {stem}")
            launch(cfg, stem)
            started.append(stem)
        time.sleep(0.7)
        done_dir = make_dir(root, "standdone1", finished=True)
        now = time.time()
        roy_worker.mark_finished(done_dir, at=now - 172800)
        make_dir(root, "standlive1", finished=False)
        make_dir(root, "standcancel1", finished=False)
        unc_dir = make_dir(root, "standunc1", finished=False)
        (unc_dir / "REPORT.md").write_text(REPORT_STAND, encoding="utf-8")
        err_dir = make_dir(root, "standerr1", finished=False)
        (err_dir / "REPORT.md").write_text(REPORT_STAND, encoding="utf-8")
        for key, stem in UNITS.items():
            state = is_active(stem + ".scope")
            print(f"до реапера: {stem}.scope = {state}")
            assert state == "active", f"стенд не поднялся: {key}"

        controller = ScopeController()
        cleanup_worker = roy_worker.Worker(cfg, scope_controller=controller)
        asyncio.run(cleanup_worker._cleanup(now))
        assert (done_dir / roy_worker.JOB_MANIFEST).is_file()
        print("ретеншн до реапера: манифест сохранён")
        journal = ScopeJournal(root / roy_worker.JOB_DIR / "scope-reaper.jsonl")
        report = reap_orphan_scopes(
            work_root=str(root),
            dirprefix=str(root / PREFIX),
            base_dir=str(root / "roy-base"),
            active_job_ids={"standlive1", "standcancel1", "standunc1", "standerr1"},
            controller=controller,
            journal=journal,
            master_active={"standlive1", "standcancel1", "standunc1", "standerr1"},
        )
        print("отчёт реапера:", json.dumps(report, ensure_ascii=False))
        assert report["reaped"] == ["roy-job-standdone1"], report
        assert is_active(UNITS["done"] + ".scope") != "active", "done scope не снят"
        assert is_active(UNITS["live"] + ".scope") == "active", "живая задача задета"
        assert is_active(UNITS["foreign"] + ".scope") == "active", "чужой scope задет"
        assert is_active(UNITS["cancel"] + ".scope") == "active", "reaper тронул не-терминальную задачу"
        assert is_active(UNITS["unconfirmed"] + ".scope") == "active", "reaper тронул задачу с отчётом"
        assert is_active(UNITS["err"] + ".scope") == "active", "reaper тронул задачу с непредвиденной ошибкой"

        entries = [json.loads(x) for x in journal.path.read_text(encoding="utf-8").splitlines()]
        print("журнал:", json.dumps(entries, ensure_ascii=False))
        assert entries[0]["unit"] == UNITS["done"] + ".scope"
        assert entries[0]["outcome"] == "stopped"
        assert entries[0]["reason"] == "finish_marker"
        asyncio.run(cleanup_worker._cleanup(now + 3600))
        assert not done_dir.exists()
        print("ретеншн после реапера: каталог удалён")

        report2 = reap_orphan_scopes(
            work_root=str(root),
            dirprefix=str(root / PREFIX),
            base_dir=str(root / "roy-base"),
            active_job_ids=set(),
            controller=controller,
            journal=journal,
            master_active=None,
        )
        print("мастер недоступен, без маркера:", json.dumps(report2, ensure_ascii=False))
        assert report2["reaped"] == [], report2
        assert is_active(UNITS["live"] + ".scope") == "active"
        assert is_active(UNITS["cancel"] + ".scope") == "active"
        assert is_active(UNITS["err"] + ".scope") == "active"

        worker = roy_worker.Worker(cfg)
        assert isinstance(worker.scope_controller, ScopeController)
        cancel_job = roy_worker.ActiveJob(
            job_id="standcancel1", title="stand", zone="swarmdeck", model=None, role="",
            original_prompt="stand", agent_name="job-standcancel1",
            agent_dir=root / "roy-job-standcancel1",
            prompt_file=root / "roy-job-standcancel1" / "p.prompt",
            log_file=root / "roy-job-standcancel1" / "agent.log",
            report_file=root / "roy-job-standcancel1" / "REPORT.md",
            pid_file=root / "roy-job-standcancel1" / "roy.pid",
            pid=None, cgroup=True,
        )
        worker.active[cancel_job.job_id] = cancel_job
        asyncio.run(worker._stop_cancelled(cancel_job, "stand"))
        print("lifecycle cancelled:", is_active(UNITS["cancel"] + ".scope"))
        assert is_active(UNITS["cancel"] + ".scope") == "inactive"
        assert cancel_job.job_id not in worker.active

        entries = [json.loads(x) for x in journal.path.read_text(encoding="utf-8").splitlines()]
        assert entries[-1]["kind"] == "scope_stop"
        assert entries[-1]["reason"] == "cancelled"
        assert entries[-1]["outcome"] == "stopped"
        print("итог журнала:", json.dumps(entries[-1], ensure_ascii=False))

        unconfirmed_job = roy_worker.ActiveJob(
            job_id="standunc1", title="stand", zone="swarmdeck", model=None, role="",
            original_prompt="stand", agent_name="job-standunc1",
            agent_dir=unc_dir, prompt_file=unc_dir / "p.prompt",
            log_file=unc_dir / "agent.log", report_file=unc_dir / "REPORT.md",
            pid_file=unc_dir / "roy.pid", pid=None, cgroup=True,
        )
        api = UnconfirmedApi()
        worker = roy_worker.Worker(cfg, api=api)
        worker.active[unconfirmed_job.job_id] = unconfirmed_job
        asyncio.run(worker._complete(api, unconfirmed_job))
        print("complete=503, модель завершилась:", api.complete_calls, "scope =",
              is_active(UNITS["unconfirmed"] + ".scope"))
        assert api.complete_calls == 1
        assert is_active(UNITS["unconfirmed"] + ".scope") != "active"
        assert unconfirmed_job.job_id in worker.active
        assert not (unc_dir / roy_worker.FINISH_MARKER).exists()
        entries = [json.loads(x) for x in journal.path.read_text(encoding="utf-8").splitlines()]
        assert entries[-1]["reason"] == "done_unconfirmed"
        assert entries[-1]["outcome"] == "stopped"
        print("не-complete исход мастера:", json.dumps(entries[-1], ensure_ascii=False))

        err_job = roy_worker.ActiveJob(
            job_id="standerr1", title="stand", zone="swarmdeck", model=None, role="",
            original_prompt="stand", agent_name="job-standerr1",
            agent_dir=err_dir, prompt_file=err_dir / "p.prompt",
            log_file=err_dir / "agent.log", report_file=err_dir / "REPORT.md",
            pid_file=err_dir / "roy.pid", pid=None, cgroup=True,
        )
        unexpected_api = UnexpectedCompleteApi()
        worker = roy_worker.Worker(cfg, api=unexpected_api)
        worker.active[err_job.job_id] = err_job
        asyncio.run(worker._complete(unexpected_api, err_job))
        print("complete=OSError, модель завершилась:", unexpected_api.complete_calls, "scope =",
              is_active(UNITS["err"] + ".scope"))
        assert unexpected_api.complete_calls == 1
        assert is_active(UNITS["err"] + ".scope") != "active"
        assert err_job.job_id in worker.active
        assert not (err_dir / roy_worker.FINISH_MARKER).exists()
        entries = [json.loads(x) for x in journal.path.read_text(encoding="utf-8").splitlines()]
        assert entries[-1]["reason"] == "done_unconfirmed"
        assert entries[-1]["outcome"] == "stopped"
        print("непредвиденный исход мастера:", json.dumps(entries[-1], ensure_ascii=False))
        print("journal mode:", oct(journal.path.stat().st_mode & 0o777))
        print("СТЕНД: все проверки прошли")
        return 0
    finally:
        for stem in started:
            subprocess.run(["systemctl", "stop", f"{stem}.scope"], capture_output=True, timeout=30)
        shutil.rmtree(root, ignore_errors=True)
        for stem in started:
            assert is_active(stem + ".scope") == "inactive", f"не убран стенд {stem}"
        print("стендовые scope убраны, каталог удалён")


if __name__ == "__main__":
    sys.exit(main())
