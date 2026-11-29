"""vault-keeper: переходы состояний жив/умирает/умер, расписание проверок по свежести,
ведомость «добыто/живо/умирает/умерло», сигнал ротации resolver'у (PostgreSQL для БД-части).

Чистые функции (derive_state, check_interval, format_statement) — без БД; реестр, обход и
ведомость — на PostgreSQL, как у соседних тестов сервисов (фикстура sessionmaker, метка pg).
Секреты в тестах синтетические; сервис значений не читает — это тоже проверяется.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialAuditRow
from swarmdeck.services import vault_keeper
from swarmdeck.services.credentials import ingest_credential
from swarmdeck.services.vault_keeper import VaultState
from swarmdeck.testing.claims import make_claim_approval
from swarmdeck.wire.errors import ErrorCode, SwarmError

NOW = datetime(2026, 10, 17, 12, 0, 0, tzinfo=UTC)
ACTOR = "vault-keeper"


# ----------------------------------------------------------------------------------------------
# Чистые функции: состояние и расписание (без БД)
# ----------------------------------------------------------------------------------------------


def _state(**kw):
    base = {"health": "healthy", "expires_at": None, "secret_present": True, "now": NOW}
    base.update(kw)
    return vault_keeper.derive_state(**base)


class TestDeriveState:
    def test_alive_when_healthy_without_expiry(self):
        state, reasons = _state()
        assert state is VaultState.alive and reasons == ()

    def test_unverified_is_alive_but_not_proven(self):
        state, _ = _state(health="unverified")
        assert state is VaultState.alive

    def test_dying_on_transient_health(self):
        state, reasons = _state(health="transient")
        assert state is VaultState.dying
        assert any("сбо" in reason for reason in reasons)

    def test_dying_when_expiring_within_window(self):
        soon = NOW + vault_keeper.DYING_WINDOW - timedelta(hours=1)
        state, reasons = _state(expires_at=soon)
        assert state is VaultState.dying
        assert any("срок" in reason for reason in reasons)

    def test_alive_when_expiry_beyond_window(self):
        state, _ = _state(expires_at=NOW + vault_keeper.DYING_WINDOW + timedelta(hours=1))
        assert state is VaultState.alive

    def test_dead_on_dead_health(self):
        state, reasons = _state(health="dead")
        assert state is VaultState.dead
        assert any("мёртв" in reason for reason in reasons)

    def test_dead_on_exhausted_quota(self):
        state, reasons = _state(health="exhausted")
        assert state is VaultState.dead
        assert any("квота" in reason for reason in reasons)

    def test_dead_on_expired(self):
        state, reasons = _state(expires_at=NOW - timedelta(seconds=1))
        assert state is VaultState.dead
        assert any("истёк" in reason for reason in reasons)

    def test_dead_on_cleared_secret(self):
        state, reasons = _state(secret_present=False)
        assert state is VaultState.dead
        assert any("очищен" in reason for reason in reasons)

    def test_dead_beats_dying_and_collects_reasons(self):
        state, reasons = _state(
            health="transient", expires_at=NOW - timedelta(days=1)
        )
        assert state is VaultState.dead
        assert len(reasons) == 1  # transient — не причина смерти, а истёкший срок — да

    def test_naive_now_rejected(self):
        with pytest.raises(SwarmError) as info:
            _state(now=NOW.replace(tzinfo=None))
        assert info.value.code is ErrorCode.validation_error


class TestCheckInterval:
    def _interval(self, **kw):
        base = {"state": VaultState.alive, "health": "healthy", "expires_at": None, "now": NOW}
        base.update(kw)
        return vault_keeper.check_interval(**base)

    def test_dead_keys_are_not_checked(self):
        assert self._interval(state=VaultState.dead, health="dead") is None

    def test_unverified_without_expiry_is_immediate(self):
        assert self._interval(health="unverified") == timedelta(0)

    def test_regular_healthy_daily(self):
        assert self._interval() == vault_keeper.INTERVAL_REGULAR

    def test_the_closer_expiry_the_more_often(self):
        week = self._interval(expires_at=NOW + timedelta(days=6))
        soon = self._interval(expires_at=NOW + timedelta(days=2))
        last_day = self._interval(expires_at=NOW + timedelta(hours=12))
        assert week == vault_keeper.INTERVAL_WEEK
        assert soon == vault_keeper.INTERVAL_SOON
        assert last_day == vault_keeper.INTERVAL_URGENT
        assert last_day < soon < week < vault_keeper.INTERVAL_REGULAR

    def test_dying_without_expiry_is_urgent(self):
        assert self._interval(state=VaultState.dying, health="transient") == vault_keeper.INTERVAL_URGENT

    def test_expiry_window_wins_over_health(self):
        # transient + неделя до срока: расписание гоняет срок (12 ч), а не сбой (1 ч)
        assert self._interval(
            state=VaultState.dying, health="transient", expires_at=NOW + timedelta(days=6)
        ) == vault_keeper.INTERVAL_WEEK


class TestFormatStatement:
    def test_single_format_sections_and_counts(self):
        text = vault_keeper.format_statement(
            "2026-10-17 00:00Z — 2026-10-17 12:00Z",
            harvested=2, checked=5, alive=3, dying=1, dead=1, due=2,
        )
        assert text.startswith("# Ведомость хранилища ключей (vault-keeper)")
        assert "Период: 2026-10-17 00:00Z — 2026-10-17 12:00Z" in text
        for section in ("## Что проверено", "## Находки", "## Действия", "## Предложения владельцу"):
            assert section in text
        assert "добыто за период: 2" in text
        assert "живо 3, умирает 1, умерло 1" in text

    def test_transitions_and_signals_are_listed(self):
        cid = uuid.uuid4()
        transition = vault_keeper.StateTransition(
            credential_id=cid, provider="provider", mask="wxyz",
            previous=VaultState.alive, current=VaultState.dead, reasons=("проверка: ключ мёртв",),
        )
        signal = vault_keeper.RotationSignal(
            credential_id=cid, provider="provider", mask="wxyz", reasons=("проверка: ключ мёртв",),
        )
        text = vault_keeper.format_statement(
            "p", harvested=0, checked=0, alive=0, dying=0, dead=1, due=0,
            transitions=(transition,), signals=(signal,),
        )
        assert "provider …wxyz: alive → dead" in text
        assert "сигналов ротации resolver'у: 1" in text
        assert "доклейм вместо умерших: provider …wxyz" in text

    def test_quiet_statement_proposes_nothing(self):
        text = vault_keeper.format_statement("p", harvested=0, checked=0, alive=1, dying=0, dead=0, due=0)
        assert "хранилище в порядке, предложений нет" in text


# ----------------------------------------------------------------------------------------------
# БД-часть (PostgreSQL): реестр, план проверок, обход, сигнал ротации, ведомость
# ----------------------------------------------------------------------------------------------


@pytest.fixture
def material():
    master, hmac_key = os.urandom(32), os.urandom(32)
    while master == hmac_key:
        hmac_key = os.urandom(32)
    return CryptoKeyRing({1: master}, 1), hmac_key


def _secret() -> str:
    return "synthetic-vault-" + os.urandom(24).hex()


async def _harvest(sessionmaker, material, *, label, secret=None, expires_at=None, harvested_at=None):
    async with transaction(sessionmaker) as session:
        claim = await make_claim_approval(session)
        return await ingest_credential(
            session, provider="provider", kind="api_key", label=label, secret=secret or _secret(),
            master_keys=material[0], hmac_key=material[1], actor_id="vault-test", zone="harvested",
            provenance="synthetic", harvested_at=harvested_at or datetime.now(UTC),
            expires_at=expires_at, trusted_claim_sink=True, claim_approval=claim,
        )


async def _sweep(sessionmaker, **kw):
    async with transaction(sessionmaker) as session:
        return await vault_keeper.sweep(session, **kw)


@pytest.mark.pg
class TestRegistryAndPlan:
    @pytest.fixture(autouse=True)
    def _recorded(self, recorded_events):
        return recorded_events

    async def test_registry_states_are_masked_and_secret_free(self, sessionmaker, material):
        secret = _secret()
        living = await _harvest(sessionmaker, material, label="living", secret=secret)
        await _harvest(
            sessionmaker, material, label="expiring",
            expires_at=datetime.now(UTC) + timedelta(days=2),
        )
        async with transaction(sessionmaker) as session:
            await vault_keeper.apply_check_result(session, living.credential_id, "healthy", actor_id="vault-test")
            entries = await vault_keeper.registry(session)
        by_label = {entry.label: entry for entry in entries}
        assert by_label["living"].state is VaultState.alive
        assert by_label["living"].health == "healthy"
        assert by_label["living"].last_checked_at is not None
        assert by_label["expiring"].state is VaultState.dying  # срок через 2 суток — в окне
        assert by_label["expiring"].health == "unverified"
        for entry in entries:
            assert entry.zone == "harvested"
            assert len(entry.mask) <= 4 and entry.fingerprint
            blob = repr(entry)
            assert secret not in blob and "synthetic-vault-" not in blob  # только masked/отпечаток

    async def test_due_checks_unverified_first_then_by_interval(self, sessionmaker, material):
        fresh = await _harvest(sessionmaker, material, label="fresh")
        checked = await _harvest(sessionmaker, material, label="checked")
        async with transaction(sessionmaker) as session:
            await vault_keeper.apply_check_result(session, checked.credential_id, "healthy", actor_id="vault-test")
            due = await vault_keeper.due_checks(session)
        assert [item.credential_id for item in due] == [uuid.UUID(fresh.credential_id)]
        assert due[0].reason == "unverified" and due[0].interval == timedelta(0)

        # спустя двое суток после проверки (параметр `at`) ключ снова в плане, уже с регулярным интервалом
        later = datetime.now(UTC) + timedelta(days=2)
        async with transaction(sessionmaker) as session:
            due = await vault_keeper.due_checks(session, at=later)
        by_id = {item.credential_id: item for item in due}
        item = by_id[uuid.UUID(checked.credential_id)]
        assert item.reason == "regular" and item.interval == vault_keeper.INTERVAL_REGULAR

    async def test_due_checks_expire_soon_reason_and_dead_skipped(self, sessionmaker, material):
        expiring = await _harvest(
            sessionmaker, material, label="expiring", expires_at=datetime.now(UTC) + timedelta(days=6),
        )
        dead = await _harvest(sessionmaker, material, label="dead")
        async with transaction(sessionmaker) as session:
            await vault_keeper.apply_check_result(session, expiring.credential_id, "healthy", actor_id="vault-test")
            await vault_keeper.apply_check_result(session, dead.credential_id, "dead", actor_id="vault-test")
            due = await vault_keeper.due_checks(session)
        by_id = {item.credential_id: item for item in due}
        assert uuid.UUID(dead.credential_id) not in by_id  # мёртвых не проверяем
        # живой ключ с истечением через 6 суток, проверенный только что, — пока не в плане;
        # спустя сутки (параметр `at`) — в плане с причиной «expires_soon» и недельным интервалом
        async with transaction(sessionmaker) as session:
            due_later = await vault_keeper.due_checks(session, at=datetime.now(UTC) + timedelta(days=1))
        item = next(i for i in due_later if i.credential_id == uuid.UUID(expiring.credential_id))
        assert item.reason == "expires_soon" and item.interval == vault_keeper.INTERVAL_WEEK

    async def test_apply_check_result_isolated_environment_only(self, sessionmaker, material):
        stored = await _harvest(sessionmaker, material, label="iso")
        async with transaction(sessionmaker) as session:
            read = await vault_keeper.apply_check_result(session, stored.credential_id, "healthy", actor_id="vault-test")
        assert read.technical_health == "healthy"
        async with transaction(sessionmaker) as session:
            with pytest.raises(SwarmError) as info:
                await vault_keeper.apply_check_result(session, stored.credential_id, "bogus", actor_id="vault-test")
            assert info.value.code is ErrorCode.validation_error


@pytest.mark.pg
class TestSweepTransitionsAndSignals:
    @pytest.fixture(autouse=True)
    def _recorded(self, recorded_events):
        self.events = recorded_events

    async def _audit_rows(self, sessionmaker, credential_id):
        async with transaction(sessionmaker) as session:
            return list(await session.scalars(
                select(CredentialAuditRow)
                .where(CredentialAuditRow.credential_id == uuid.UUID(credential_id))
                .order_by(CredentialAuditRow.created_at, CredentialAuditRow.audit_id)
            ))

    async def test_first_sweep_marks_state_without_signal(self, sessionmaker, material):
        stored = await _harvest(sessionmaker, material, label="first")
        result = await _sweep(sessionmaker)
        transition = next(t for t in result.transitions if str(t.credential_id) == stored.credential_id)
        assert transition.previous is None and transition.current is VaultState.alive
        assert result.signals == ()
        rows = [r for r in await self._audit_rows(sessionmaker, stored.credential_id)
                if r.action == vault_keeper.ACTION_STATE_MARKED]
        assert len(rows) == 1 and rows[0].details["to"] == "alive" and rows[0].details["from"] is None

    async def test_death_marks_state_and_signals_rotation_once(self, sessionmaker, material):
        stored = await _harvest(sessionmaker, material, label="doomed")
        await _sweep(sessionmaker)  # alive
        async with transaction(sessionmaker) as session:
            await vault_keeper.apply_check_result(session, stored.credential_id, "dead", actor_id="vault-test")
        result = await _sweep(sessionmaker)
        transition = next(t for t in result.transitions if str(t.credential_id) == stored.credential_id)
        assert (transition.previous, transition.current) == (VaultState.alive, VaultState.dead)
        signal = next(s for s in result.signals if str(s.credential_id) == stored.credential_id)
        assert "проверка: ключ мёртв" in signal.reasons

        # сигнал ротации: append-only запись + событие для event-bus (jsonl), без значений секрета
        rows = [r for r in await self._audit_rows(sessionmaker, stored.credential_id)
                if r.action == vault_keeper.ACTION_ROTATION_SIGNAL]
        assert len(rows) == 1
        details = rows[0].details
        assert details["signal"] == "rotate" and len(details["mask"]) <= 4 and details["fingerprint"]
        rotation_events = [e for e in self.events if e.entity_id == uuid.UUID(stored.credential_id)]
        assert len(rotation_events) == 1 and rotation_events[0].consumers == ("jsonl",)
        assert rotation_events[0].payload == {"invalidate": True, "reason": "changed"}

        again = await _sweep(sessionmaker)  # идемпотентно: ни перехода, ни второго сигнала
        assert [t for t in again.transitions if str(t.credential_id) == stored.credential_id] == []
        rows = [r for r in await self._audit_rows(sessionmaker, stored.credential_id)
                if r.action == vault_keeper.ACTION_ROTATION_SIGNAL]
        assert len(rows) == 1

    async def test_expiry_and_quota_paths_to_death(self, sessionmaker, material, owner_sessionmaker):
        expired = await _harvest(
            sessionmaker, material, label="expired", expires_at=datetime.now(UTC) - timedelta(hours=1),
        )
        quota = await _harvest(sessionmaker, material, label="quota")
        async with transaction(owner_sessionmaker) as session:  # квоту съел шлюз: health=exhausted ставит не keeper
            await session.execute(
                text("UPDATE credentials SET health = 'exhausted' WHERE credential_id = :c"),
                {"c": uuid.UUID(quota.credential_id)},
            )
        result = await _sweep(sessionmaker)
        transitions = {str(t.credential_id): t for t in result.transitions}
        assert transitions[expired.credential_id].current is VaultState.dead
        assert any("истёк" in r for r in transitions[expired.credential_id].reasons)
        assert transitions[quota.credential_id].current is VaultState.dead
        assert any("квота" in r for r in transitions[quota.credential_id].reasons)
        assert {str(s.credential_id) for s in result.signals} == {expired.credential_id, quota.credential_id}

    async def test_nothing_is_deleted_or_rewritten(self, sessionmaker, material, owner_sessionmaker):
        stored = await _harvest(sessionmaker, material, label="kept")
        await _sweep(sessionmaker)
        async with transaction(sessionmaker) as session:
            await vault_keeper.apply_check_result(session, stored.credential_id, "dead", actor_id="vault-test")
        await _sweep(sessionmaker)
        async with transaction(owner_sessionmaker) as session:
            count = await session.scalar(text("SELECT count(*) FROM credentials WHERE credential_id = :c"),
                                         {"c": uuid.UUID(stored.credential_id)})
            row = (await session.execute(
                text("SELECT health, secret_ciphertext IS NOT NULL FROM credentials WHERE credential_id = :c"),
                {"c": uuid.UUID(stored.credential_id)},
            )).one()
        assert count == 1  # запись на месте: смерть — пометка состоянием, не удаление
        assert row[0] == "dead"  # health меняет доверенная проверка (apply_check_result), не обход
        assert row[1] is True  # секрет не тронут


@pytest.mark.pg
class TestStatement:
    @pytest.fixture(autouse=True)
    def _recorded(self, recorded_events):
        return recorded_events

    async def test_statement_counts_and_format(self, sessionmaker, material):
        since = datetime.now(UTC) - timedelta(hours=1)
        living = await _harvest(sessionmaker, material, label="st-live")
        doomed = await _harvest(sessionmaker, material, label="st-dead")
        async with transaction(sessionmaker) as session:
            await vault_keeper.apply_check_result(session, living.credential_id, "healthy", actor_id="vault-test")
            await vault_keeper.apply_check_result(session, doomed.credential_id, "dead", actor_id="vault-test")
            statement = await vault_keeper.build_statement(session, since=since)
        assert statement.harvested == 2  # добыто за период
        assert statement.checked == 2  # результаты проверок за период
        assert statement.alive == 1 and statement.dead == 1 and statement.dying == 0
        text = statement.text
        assert text.startswith("# Ведомость хранилища ключей (vault-keeper)")
        assert "добыто за период: 2" in text and "живо 1, умирает 0, умерло 1" in text
        assert "сигналов ротации resolver'у: 1" in text
        assert "доклейм вместо умерших" in text  # мёртвый — цель для scout

    async def test_statement_window_validated(self, sessionmaker):
        now = datetime.now(UTC)
        async with transaction(sessionmaker) as session:
            with pytest.raises(SwarmError) as info:
                await vault_keeper.build_statement(session, since=now, until=now - timedelta(hours=1))
            assert info.value.code is ErrorCode.validation_error
