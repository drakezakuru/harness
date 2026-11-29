"""sentinel: секрет в логе/диффе/черновике, хранилища секретов не читаются, алерт через почтальона, дедуп 30 мин.

Синтетические секреты собираются на лету (как в dontdo/tests/test_secrets_guard.py) — репозиторий не
содержит их буквально и сам на себя не срабатывает. Чистые проверки — без БД; коллекторы и реальный
postman.enqueue — на PostgreSQL (маркер `pg`; без сервера — skipped).
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text as sql_text

from swarmdeck.core.db import transaction
from swarmdeck.core.models.posts import PostDraft
from swarmdeck.db.roles import RUNTIME
from swarmdeck.services import postman, sentinel

T0 = datetime(2026, 10, 17, 12, 0, tzinfo=UTC)

# Синтетические образцы (собраны на лету — не настоящие секреты).
KEY = "sk-" + "a1B2" * 8
PASSWORD = "password = " + "p" * 20

POSTMAN_DDL = (
    """
    CREATE TABLE IF NOT EXISTS postman_messages (
        message_id uuid PRIMARY KEY,
        source text NOT NULL,
        priority text NOT NULL CHECK (priority IN ('alert', 'digest', 'info')),
        incident boolean NOT NULL,
        text text NOT NULL,
        buttons jsonb NOT NULL DEFAULT '[]'::jsonb,
        dedupe_key text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        not_before timestamptz NOT NULL DEFAULT clock_timestamp(),
        sent_at timestamptz,
        sent_ref text,
        attempts integer NOT NULL DEFAULT 0,
        last_error text
    )
    """,
    f"GRANT SELECT, INSERT, UPDATE ON postman_messages TO {RUNTIME}",
)


@pytest.fixture
async def postman_schema(owner_engine):
    async with owner_engine.begin() as conn:
        for stmt in POSTMAN_DDL:
            await conn.execute(sql_text(stmt))


class MockEnqueue:
    """Мок postman.enqueue: журналирует вызовы, ничего не отправляет."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        return postman.EnqueueResult(accepted=True, message_id="00000000-0000-0000-0000-000000000001")


class Clock:
    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


# ---- Сканирование: секреты -----------------------------------------------------------------------------------


def test_finds_secret_in_log(tmp_path: Path):
    log = tmp_path / "agent.log"
    log.write_text(f"строка нормальная\nошибка: ключ {KEY} не подошёл\nещё строка\n", encoding="utf-8")
    scan = sentinel.scan_file(log)
    assert scan.skipped is None and not scan.truncated
    kinds = [f.kind for f in scan.findings]
    assert kinds == ["llm_key"]
    finding = scan.findings[0]
    assert finding.source == str(log) and finding.location == "строка 2"
    assert finding.fingerprint.startswith("sha256:")
    assert KEY not in repr(finding)  # значения нет ни в одном поле находки


def test_clean_log_has_no_findings(tmp_path: Path):
    log = tmp_path / "clean.log"
    log.write_text("обычные строки\nsha256:" + "a" * 64 + "\nничего\n", encoding="utf-8")
    scan = sentinel.scan_file(log)
    assert scan.findings == () and scan.skipped is None


def test_assigned_secret_and_multiple_lines(tmp_path: Path):
    log = tmp_path / "run.log"
    log.write_text(f"{PASSWORD}\nok\n{KEY}\n", encoding="utf-8")
    findings = sentinel.scan_file(log).findings
    assert [f.kind for f in findings] == ["assigned_secret", "llm_key"]
    assert [f.location for f in findings] == ["строка 1", "строка 3"]


# ---- Хранилища секретов не читаются --------------------------------------------------------------------------


def test_secret_stores_are_never_read(tmp_path: Path, monkeypatch):
    (tmp_path / ".env").write_text(f"TOKEN={KEY}\n", encoding="utf-8")
    (tmp_path / ".env.prod").write_text(f"TOKEN={KEY}\n", encoding="utf-8")
    (tmp_path / "reader.session").write_text(f"{KEY}\n", encoding="utf-8")
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "id_ed25519").write_text(f"{KEY}\n", encoding="utf-8")
    store = tmp_path / "secrets"
    store.mkdir()
    (store / "note.txt").write_text(f"{KEY}\n", encoding="utf-8")

    opened: list[str] = []
    original_open = Path.open

    def spying_open(self, *args, **kwargs):
        opened.append(str(self))
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spying_open)
    for path in [tmp_path / ".env", tmp_path / ".env.prod", tmp_path / "reader.session",
                 keys / "id_ed25519", store / "note.txt"]:
        scan = sentinel.scan_file(path)
        assert scan.findings == () and scan.skipped is not None
        assert scan.skipped.startswith("secret_store")
    # и через обход дерева — тоже не открываются
    scans = [sentinel.scan_file(p) for p in sentinel.collect_files(tmp_path)]
    assert all(s.skipped is not None and s.skipped.startswith("secret_store") for s in scans)
    assert opened == []  # ни один файл хранилища даже не открывался


def test_broken_symlink_is_not_followed(tmp_path: Path):
    link = tmp_path / "linked.log"
    link.symlink_to(tmp_path / "nonexistent-target")
    assert list(sentinel.collect_files(tmp_path)) == []  # симлинки пропускаются


# ---- Сетевые аномалии ----------------------------------------------------------------------------------------


def test_metadata_ip_flagged_bare_and_in_url():
    findings, _ = sentinel.scan_item(sentinel.ScanItem("svc.log", "GET http://169.254.169.254/latest/meta-data\n"))
    assert [(f.kind, f.detail) for f in findings] == [("net_metadata", "169.254.169.254")]
    findings2, _ = sentinel.scan_item(sentinel.ScanItem("svc.log", "curl 169.254.170.2 --silent\n"))
    assert [(f.kind, f.detail) for f in findings2] == [("net_metadata", "169.254.170.2")]


def test_subnet_neighbor_and_internal_names_flagged():
    text = "fetch http://192.168.1.5/admin и http://node.corp.internal/x\n"
    findings, _ = sentinel.scan_item(sentinel.ScanItem("svc.log", text))
    assert sorted((f.kind, f.detail) for f in findings) == [
        ("net_subnet_neighbor", "192.168.1.5"),
        ("net_subnet_neighbor", "node.corp.internal"),
    ]


def test_host_network_markers_flagged():
    for line in ("docker run --network host app", "network_mode: host", "curl http://host.docker.internal:9000"):
        findings, _ = sentinel.scan_item(sentinel.ScanItem("deploy.log", line + "\n"))
        assert any(f.kind == "net_host_network" for f in findings), line


def test_loopback_and_plain_private_text_not_flagged():
    # мосты роя на 127.0.0.1 — норма; голый адрес docker-сети в логе — не попытка достучаться
    text = "bridge http://127.0.0.1:12044/ answered; iface 172.17.0.1 up; bind 0.0.0.0 done\n"
    findings, _ = sentinel.scan_item(sentinel.ScanItem("svc.log", text))
    assert findings == []


def test_invalid_octets_not_flagged():
    findings, _ = sentinel.scan_item(sentinel.ScanItem("x.log", "version 999.999.1.2 released\n"))
    assert findings == []


# ---- Алерт через почтальона (мок) и дедуп --------------------------------------------------------------------


async def test_alert_goes_through_postman_mock():
    findings = [
        sentinel.Finding(kind="llm_key", source="agent.log", location="строка 2",
                         fingerprint=sentinel._fingerprint("llm_key", "x")),
        sentinel.Finding(kind="net_metadata", source="agent.log", location="строка 9",
                         fingerprint=sentinel._fingerprint("net_metadata", "169.254.169.254"),
                         detail="169.254.169.254"),
        sentinel.Finding(kind="aws_key", source="other.log", location="строка 1",
                         fingerprint=sentinel._fingerprint("aws_key", "y")),
    ]
    enqueue = MockEnqueue()
    sent, deduped = await sentinel.alert_findings(None, findings, now=T0, enqueue=enqueue)  # type: ignore[arg-type]
    assert (sent, deduped) == (2, 0)  # по одному алерту на источник
    assert len(enqueue.calls) == 2
    for call in enqueue.calls:
        assert call["source"] == "sentinel"
        assert call["priority"] is postman.Priority.alert
        assert call["incident"] is True
        assert call["dedupe_key"].startswith("sentinel:")
        assert KEY not in call["text"]
    by_source = {c["dedupe_key"]: c["text"] for c in enqueue.calls}
    assert "llm_key" in by_source["sentinel:agent.log"] and "net_metadata" in by_source["sentinel:agent.log"]
    assert "169.254.169.254" in by_source["sentinel:agent.log"]  # адрес — не секрет, показывается


async def test_dedup_by_time_per_source():
    enqueue = MockEnqueue()
    clock = Clock()
    deduper = sentinel.SourceDeduper(clock=clock)
    findings = [sentinel.Finding(kind="llm_key", source="agent.log", location="строка 2",
                                 fingerprint=sentinel._fingerprint("llm_key", "x"))]

    sent, deduped = await sentinel.alert_findings(None, findings, deduper=deduper, enqueue=enqueue)  # type: ignore[arg-type]
    assert (sent, deduped) == (1, 0)

    clock.now += timedelta(minutes=10)  # тот же источник внутри окна — молчим
    sent, deduped = await sentinel.alert_findings(None, findings, deduper=deduper, enqueue=enqueue)  # type: ignore[arg-type]
    assert (sent, deduped) == (0, 1)
    assert len(enqueue.calls) == 1

    clock.now += timedelta(minutes=21)  # 31 минута от первого — снова можно
    sent, deduped = await sentinel.alert_findings(None, findings, deduper=deduper, enqueue=enqueue)  # type: ignore[arg-type]
    assert (sent, deduped) == (1, 0)
    assert len(enqueue.calls) == 2

    other = [sentinel.Finding(kind="llm_key", source="other.log", location="строка 1",
                              fingerprint=sentinel._fingerprint("llm_key", "z"))]
    sent, _ = await sentinel.alert_findings(None, other, deduper=deduper, enqueue=enqueue)  # type: ignore[arg-type]
    assert sent == 1  # другой источник не задедуплен


def test_deduper_window_must_be_positive():
    with pytest.raises(ValueError):
        sentinel.SourceDeduper(window=timedelta(0))


# ---- Формат алерта: гигиена текста ----------------------------------------------------------------------------


def test_alert_text_has_no_secret_and_is_html_safe():
    findings, _ = sentinel.scan_item(sentinel.ScanItem("dir/<b>.log", f"ключ {KEY} тут\n"))
    text = sentinel.format_alert("dir/<b>.log", findings)
    assert KEY not in text
    assert "<b>" not in text.split("\n", 2)[1]  # источник экранирован
    assert "dir/&lt;b&gt;.log" in text
    assert "Значения не приводятся" in text


def test_alert_text_clips_long_lists():
    findings = [
        sentinel.Finding(kind="llm_key", source="big.log", location=f"строка {i}",
                         fingerprint=sentinel._fingerprint("llm_key", str(i)))
        for i in range(50)
    ]
    text = sentinel.format_alert("big.log", findings)
    assert "…и ещё 30 находок" in text and len(text) <= sentinel.ALERT_TEXT_LIMIT


# ---- Отпечаток не раскрывает значение -------------------------------------------------------------------------


def test_fingerprint_changes_with_line_and_kind():
    a = sentinel._fingerprint("llm_key", "x")
    b = sentinel._fingerprint("llm_key", "y")
    c = sentinel._fingerprint("aws_key", "x")
    assert a != b and a != c and a.startswith("sha256:")


# ---- PostgreSQL: коллекторы и реальный почтальон ---------------------------------------------------------------


@pytest.mark.pg
async def test_post_drafts_collector_and_real_postman(sessionmaker, postman_schema):
    import uuid

    owner = uuid.UUID(int=91)
    async with transaction(sessionmaker) as session:
        session.add(PostDraft(id=uuid.uuid4(), owner_id=owner, title="черновик",
                              html=f"пост с ключом {KEY}", status="draft", revision=1))
        session.add(PostDraft(id=uuid.uuid4(), owner_id=owner, title="чистый",
                              html="ничего лишнего", status="draft", revision=1))
    deduper = sentinel.SourceDeduper()
    async with transaction(sessionmaker) as session:
        report = await sentinel.run_scan(session, db_sources=("post_drafts",), deduper=deduper, now=T0)
    assert report.scanned == 2
    assert [f.kind for f in report.findings] == ["llm_key"]
    assert report.findings[0].source.startswith("post_drafts/")
    assert (report.alerts_sent, report.alerts_deduped) == (1, 0)

    # алет реально лёг в очередь почтальона, а не в TG напрямую
    async with transaction(sessionmaker) as session:
        rows = (await session.execute(sql_text(
            "SELECT source, priority, incident, text, dedupe_key FROM postman_messages"
        ))).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.source == "sentinel" and row.priority == "alert" and row.incident
    assert KEY not in row.text  # значение не уехало даже в очередь (санитайз почтальона + контракт sentinel)

    # повторный проход тем же дедупером — без нового алерта; и очередь почтальона сама режет дубль
    async with transaction(sessionmaker) as session:
        report2 = await sentinel.run_scan(
            session, db_sources=("post_drafts",), deduper=deduper, now=T0 + timedelta(minutes=5)
        )
    assert (report2.alerts_sent, report2.alerts_deduped) == (0, 1)
    async with transaction(sessionmaker) as session:
        n = await session.scalar(sql_text("SELECT count(*) FROM postman_messages"))
    assert n == 1
