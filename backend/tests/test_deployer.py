"""deployer: деплой и откат только по одобрению владельца (ПД-2/B41).

Внешние команды (bash deploy/*.sh) и HTTP-дымовые подменены: FakeRunner/FakeSmoke. Гейт согласия —
заглушка в юнит-части; настоящий OwnerApprovalGate поверх C05 проверяется на PostgreSQL
(помечены pg): согласие расходуется до первого шага, повторный деплой по тому же согласию —
отказ, согласие на деплой откат не покрывает."""

from __future__ import annotations

import uuid

import pytest

from swarmdeck.core.db import transaction
from swarmdeck.services import approvals as approvals_svc
from swarmdeck.services import deployer
from swarmdeck.services.deployer import (
    CompletedRun,
    DeployPlan,
    DeploySpec,
    SmokeCheck,
    SmokeResult,
    render_statement_markdown,
    run_deploy,
    run_rollback,
    statement_from_dict,
    statement_to_dict,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

OWNER = uuid.UUID(int=701)
RELEASE_ID = uuid.UUID(int=702)
MIGRATIONS_OUT = "INFO  [alembic] Running upgrade 0001 -> 0002, add table\n"
SWITCH_OUT = "панель собрана\nactive\n"
RESTORE_OUT = "готово. Система на паузе до решения владельца.\n"
SECRET_OUT = "деплой с ключом sk-abcdef1234567890abcdef в выводе\n"


def _spec(**kw) -> DeploySpec:
    base = {
        "release_id": str(RELEASE_ID),
        "target_revision": 3,
        "build_ref": "build-2026-10-17-abc123",
        "migrations": ("20261017_01_add_deploy_ledger",),
        "versions": (("backend", "0.2.0.dev0"), ("panel", "1.4.0")),
    }
    return DeploySpec(**{**base, **kw})


class FakeGate:
    """ApprovalGate-заглушка: пропускает только заранее вооружённую цель, остальное — approval_required."""

    def __init__(self, armed_for: approvals_svc.ActionTarget | None = None) -> None:
        self.armed_for = armed_for
        self.calls: list[tuple[uuid.UUID, approvals_svc.ActionTarget, uuid.UUID]] = []

    async def consume(self, *, approval_id, target, operation_id) -> None:
        self.calls.append((approval_id, target, operation_id))
        if self.armed_for is None or self.armed_for != target:
            raise SwarmError(ErrorCode.approval_required)


class FakeRunner:
    """CommandRunner-заглушка: консервированный вывод по подстроке команды (alembic / update-server / restore-server)."""

    def __init__(self, results: dict[str, CompletedRun] | None = None) -> None:
        self.results = results or {}
        self.commands: list[tuple[str, ...]] = []

    async def __call__(self, command: tuple[str, ...], *, timeout_seconds: float) -> CompletedRun:
        self.commands.append(command)
        text = " ".join(command)
        for needle, result in self.results.items():
            if needle in text:
                return result
        return CompletedRun(exit_code=0, output="ok\n", timed_out=False, duration_seconds=1.0)


class FakeSmoke:
    """SmokeChecker-заглушка: исходы по очереди вызовов (последний повторяется); без сети."""

    def __init__(self, outcomes: list[bool] | bool = True) -> None:
        self.outcomes = outcomes if isinstance(outcomes, list) else [outcomes]
        self.calls: list[str] = []

    async def __call__(self, check: SmokeCheck) -> SmokeResult:
        self.calls.append(check.name)
        ok = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        return SmokeResult(
            name=check.name,
            url=check.url,
            ok=ok,
            status=200 if ok else 503,
            detail="HTTP 200" if ok else "HTTP 503, ждали 200",
            duration_seconds=0.1,
        )


class MemStore:
    """DeployStatementStore в памяти."""

    def __init__(self) -> None:
        self.statements = []

    async def save(self, statement):
        self.statements.append(statement)
        return f"mem-{len(self.statements)}"


def _ok(output: str) -> CompletedRun:
    return CompletedRun(exit_code=0, output=output, timed_out=False, duration_seconds=2.0)


def _fail(output: str, *, exit_code: int | None = 1, timed_out: bool = False) -> CompletedRun:
    return CompletedRun(exit_code=exit_code, output=output, timed_out=timed_out, duration_seconds=2.0)


# --- гейт согласия (ПД-2/B41): без одобрения — отказ, ничего не запускается ----------------------------


async def test_deploy_without_approval_refuses_and_runs_nothing():
    runner, smoke, store = FakeRunner(), FakeSmoke(), MemStore()
    with pytest.raises(SwarmError) as caught:
        await run_deploy(_spec(), approval_id=uuid.uuid4(), gate=FakeGate(), runner=runner, smoke=smoke, store=store)
    assert caught.value.code is ErrorCode.approval_required
    assert runner.commands == [] and smoke.calls == [] and store.statements == []


async def test_rollback_without_approval_refuses_and_runs_nothing():
    runner, smoke = FakeRunner(), FakeSmoke()
    with pytest.raises(SwarmError) as caught:
        await run_rollback(_spec(), approval_id=uuid.uuid4(), gate=FakeGate(), runner=runner, smoke=smoke)
    assert caught.value.code is ErrorCode.approval_required
    assert runner.commands == [] and smoke.calls == []


async def test_approval_for_another_build_refuses():
    spec = _spec()
    other = _spec(build_ref="build-other").approval_target("deploy")
    with pytest.raises(SwarmError) as caught:
        await run_deploy(spec, approval_id=uuid.uuid4(), gate=FakeGate(armed_for=other), runner=FakeRunner(), smoke=FakeSmoke())
    assert caught.value.code is ErrorCode.approval_required


async def test_approval_for_deploy_does_not_cover_rollback():
    spec = _spec()
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    with pytest.raises(SwarmError) as caught:
        await run_rollback(spec, approval_id=uuid.uuid4(), gate=gate, runner=FakeRunner(), smoke=FakeSmoke())
    assert caught.value.code is ErrorCode.approval_required


# --- порядок шагов и ведомость ---------------------------------------------------------------------------


async def test_green_deploy_order_migrations_switch_smoke_and_statement():
    spec = _spec()
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    runner = FakeRunner({"alembic": _ok(MIGRATIONS_OUT), "update-server.sh": _ok(SWITCH_OUT)})
    smoke, store = FakeSmoke(True), MemStore()
    approval_id = uuid.uuid4()

    statement = await run_deploy(
        spec, approval_id=approval_id, gate=gate, runner=runner, smoke=smoke, store=store
    )

    assert statement.verdict == deployer.GREEN
    assert [cmd[1] if cmd[0] == "bash" and len(cmd) > 1 else cmd[0] for cmd in runner.commands] == [
        "-c",  # миграции — bash -c 'alembic upgrade head'
        f"{deployer.APP_ROOT}/deploy/update-server.sh",
    ]
    assert "alembic upgrade head" in runner.commands[0][2]
    assert smoke.calls == ["api-healthz"]  # дымовые — после переключения
    # согласие израсходовано ровно на операцию деплоя
    consumed_approval, target, operation_id = gate.calls[0]
    assert consumed_approval == approval_id and target == spec.approval_target("deploy")
    assert operation_id.hex == statement.deploy_id
    # ведомость: что встало, версии, миграции дословно, вывод дословно
    assert statement.build_ref == "build-2026-10-17-abc123"
    assert statement.versions == (("backend", "0.2.0.dev0"), ("panel", "1.4.0"))
    assert statement.migrations == ("20261017_01_add_deploy_ledger",)
    assert [step.name for step in statement.steps] == ["migrations", "switch"]
    assert MIGRATIONS_OUT.strip() in statement.steps[0].output_tail
    assert statement.steps[1].ok and not statement.steps[1].timed_out
    assert len(store.statements) == 1
    # в сохранённом артефакте ссылки на самого себя нет (id появляется при записи), в возвращённой ведомости — есть
    assert store.statements[0].verdict == statement.verdict
    assert any("ведомость сохранена артефактом mem-1" in finding for finding in statement.findings)


async def test_migrations_failure_stops_before_switch_and_smoke():
    spec = _spec()
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    runner = FakeRunner({"alembic": _fail("ОШИБКА миграции\n")})
    smoke = FakeSmoke(True)

    statement = await run_deploy(spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=smoke)

    assert statement.verdict == deployer.RED
    assert [step.name for step in statement.steps] == ["migrations"]
    assert len(runner.commands) == 1 and smoke.calls == []
    assert any("прод на прежней версии" in action for action in statement.actions)


async def test_switch_failure_stops_before_smoke():
    spec = _spec()
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    runner = FakeRunner({"update-server.sh": _fail("pnpm build упал\n")})
    smoke = FakeSmoke(True)

    statement = await run_deploy(spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=smoke)

    assert statement.verdict == deployer.RED
    assert [step.name for step in statement.steps] == ["migrations", "switch"]
    assert smoke.calls == []
    assert any("откат не выполнялся" in action for action in statement.actions)


async def test_switch_exit_zero_without_active_anchor_is_red():
    """B40: код 0 без якоря «active» в выводе успехом не считается."""
    spec = _spec()
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    runner = FakeRunner({"update-server.sh": _ok("тишина, служба молчит\n")})

    statement = await run_deploy(spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=FakeSmoke())

    assert statement.verdict == deployer.RED
    assert statement.steps[-1].name == "switch" and not statement.steps[-1].ok


async def test_command_timeout_is_failure():
    spec = _spec()
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    runner = FakeRunner({"alembic": _fail("зависло\n", exit_code=None, timed_out=True)})

    statement = await run_deploy(spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=FakeSmoke())

    assert statement.verdict == deployer.RED
    assert statement.steps[0].timed_out and statement.steps[0].exit_code is None


async def test_output_tail_is_redacted_in_statement():
    """B5/B7: секреты из вывода команд в ведомость не попадают."""
    spec = _spec()
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    runner = FakeRunner({"update-server.sh": _ok(SECRET_OUT + "active\n")})

    statement = await run_deploy(spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=FakeSmoke(True))

    tail = statement.steps[-1].output_tail
    assert "sk-abcdef1234567890abcdef" not in tail and "…redacted…" in tail


async def test_empty_smoke_plan_cannot_be_green():
    """B40: без дымовых проверок успех не подтверждён — деплой красный."""
    spec = _spec()
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    runner = FakeRunner({"update-server.sh": _ok(SWITCH_OUT)})
    plan = DeployPlan(smoke_checks=())

    statement = await run_deploy(
        spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=FakeSmoke(), plan=plan
    )

    assert statement.verdict == deployer.RED


# --- красная дымовая: стоп + доклад; авто-откат только по заранее оговорённому флагу ---------------------


async def test_red_smoke_stops_without_rollback_by_default():
    spec = _spec()  # auto_rollback=False по умолчанию (ПД-2)
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    runner = FakeRunner({"update-server.sh": _ok(SWITCH_OUT)})
    smoke = FakeSmoke(False)

    statement = await run_deploy(spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=smoke)

    assert statement.verdict == deployer.RED
    assert [step.name for step in statement.steps] == ["migrations", "switch"]  # откат НЕ запускался
    assert not any("restore-server" in " ".join(cmd) for cmd in runner.commands)
    assert any("СТОП" in action and "авто-откат НЕ оговорён" in action for action in statement.actions)
    assert any("красная дымовая" in finding for finding in statement.findings)
    assert any("api-healthz" in finding and "503" in finding for finding in statement.findings)


async def test_red_smoke_with_preagreed_flag_rolls_back_and_reports():
    spec = _spec(auto_rollback=True)  # флаг входит в payload согласия: владелец одобрил именно это
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    runner = FakeRunner({"update-server.sh": _ok(SWITCH_OUT), "restore-server.sh": _ok(RESTORE_OUT)})
    smoke = FakeSmoke([False, True])  # после деплоя красная, после отката зелёная

    statement = await run_deploy(spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=smoke)

    assert statement.verdict == deployer.ROLLED_BACK
    assert [step.name for step in statement.steps] == ["migrations", "switch", "rollback"]
    assert runner.commands[-1] == ("bash", f"{deployer.APP_ROOT}/deploy/restore-server.sh")
    assert smoke.calls == ["api-healthz", "api-healthz"]  # дымовая повторилась после отката
    assert [item.ok for item in statement.smoke] == [False]
    assert [item.ok for item in statement.post_rollback_smoke] == [True]
    assert any("авто-откат был заранее оговорён" in finding for finding in statement.findings)


async def test_red_smoke_with_flag_but_failed_rollback_is_red_escalation():
    spec = _spec(auto_rollback=True)
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    runner = FakeRunner({"update-server.sh": _ok(SWITCH_OUT), "restore-server.sh": _fail("копия битая\n")})
    smoke = FakeSmoke(False)

    statement = await run_deploy(spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=smoke)

    assert statement.verdict == deployer.RED
    assert any("ОТКАТ НЕ УДАЛСЯ" in finding for finding in statement.findings)
    assert any("ЭСКАЛАЦИЯ" in proposal for proposal in statement.proposals)


# --- откат по одобрению -----------------------------------------------------------------------------------


async def test_rollback_by_approval_runs_restore_then_smoke():
    spec = _spec()
    gate = FakeGate(armed_for=spec.approval_target("rollback"))
    runner = FakeRunner({"restore-server.sh": _ok(RESTORE_OUT)})
    smoke, store = FakeSmoke(True), MemStore()

    statement = await run_rollback(
        spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=smoke, store=store
    )

    assert statement.verdict == deployer.ROLLED_BACK and statement.operation == "rollback"
    assert [step.name for step in statement.steps] == ["rollback"]
    assert len(runner.commands) == 1 and smoke.calls == ["api-healthz"]
    assert gate.calls[0][1] == spec.approval_target("rollback")
    assert len(store.statements) == 1


async def test_rollback_with_explicit_archive_passes_it_to_script():
    spec = _spec(rollback_archive="swarmdeck-backup-20261017T030000Z.tar.gz")
    gate = FakeGate(armed_for=spec.approval_target("rollback"))
    runner = FakeRunner({"restore-server.sh": _ok(RESTORE_OUT)})

    statement = await run_rollback(spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=FakeSmoke(True))

    assert runner.commands[0] == (
        "bash",
        f"{deployer.APP_ROOT}/deploy/restore-server.sh",
        "swarmdeck-backup-20261017T030000Z.tar.gz",
    )
    assert statement.verdict == deployer.ROLLED_BACK


async def test_rollback_failed_restore_is_red():
    spec = _spec()
    gate = FakeGate(armed_for=spec.approval_target("rollback"))
    runner = FakeRunner({"restore-server.sh": _fail("копия не найдена\n")})

    statement = await run_rollback(spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=FakeSmoke(False))

    assert statement.verdict == deployer.RED
    assert any("ЭСКАЛАЦИЯ" in proposal for proposal in statement.proposals)


# --- спецификация, сериализация, рендер ------------------------------------------------------------------


def test_spec_validation_rejects_bad_input():
    with pytest.raises(SwarmError):
        _spec(release_id="не-uuid")
    with pytest.raises(SwarmError):
        _spec(target_revision=-1)
    with pytest.raises(SwarmError):
        _spec(build_ref="  ")
    with pytest.raises(SwarmError):
        _spec(rollback_archive="--exec=rm")  # не даём подсунуть опцию скриптам deploy/
    with pytest.raises(SwarmError):
        _spec(migrations=("ок", ""))


def test_spec_payload_binds_flag_and_operation():
    spec = _spec()
    assert spec.approval_target("deploy").payload_hash != spec.approval_target("rollback").payload_hash
    assert spec.approval_target("deploy").payload_hash != _spec(auto_rollback=True).approval_target("deploy").payload_hash


async def test_statement_roundtrip_and_markdown():
    spec = _spec()
    gate = FakeGate(armed_for=spec.approval_target("deploy"))
    runner = FakeRunner({"update-server.sh": _ok(SWITCH_OUT)})
    statement = await run_deploy(spec, approval_id=uuid.uuid4(), gate=gate, runner=runner, smoke=FakeSmoke(True))
    clone = statement_from_dict(statement_to_dict(statement))
    assert clone == statement
    text = render_statement_markdown(statement)
    for section in ("## Период", "## Что встало", "## Что проверено", "## Находки", "## Действия", "## Предложения владельцу"):
        assert section in text
    assert "build-2026-10-17-abc123" in text and "20261017_01_add_deploy_ledger" in text
    assert "update-server.sh" in text and "api-healthz" in text


def test_statement_from_dict_rejects_foreign_format():
    with pytest.raises(SwarmError):
        statement_from_dict({"version": 999})
    with pytest.raises(SwarmError):
        statement_from_dict("мусор")


# --- настоящий гейт согласия поверх C05 (PostgreSQL) ------------------------------------------------------


@pytest.mark.pg
async def test_real_gate_consumes_approval_once_and_blocks_reuse(sessionmaker):
    spec = _spec()
    target = spec.approval_target("deploy")
    async with transaction(sessionmaker) as session:
        row = await approvals_svc.create_approval(session, owner_id=OWNER, target=target, approved=True)
    gate = deployer.OwnerApprovalGate(sessionmaker, OWNER)
    runner = FakeRunner({"update-server.sh": _ok(SWITCH_OUT)})

    statement = await run_deploy(spec, approval_id=row.approval_id, gate=gate, runner=runner, smoke=FakeSmoke(True))
    assert statement.verdict == deployer.GREEN

    async with transaction(sessionmaker) as session:
        view = await approvals_svc.get_approval(session, owner_id=OWNER, approval_id=row.approval_id)
    assert view.status.value == "consumed"
    assert uuid.UUID(view.consumed_by_operation_id).hex == statement.deploy_id

    # повторный деплой по израсходованному согласию — отказ, ничего не запускается
    runner2 = FakeRunner()
    with pytest.raises(SwarmError) as caught:
        await run_deploy(spec, approval_id=row.approval_id, gate=gate, runner=runner2, smoke=FakeSmoke())
    assert caught.value.code is ErrorCode.state_conflict
    assert runner2.commands == []


@pytest.mark.pg
async def test_real_gate_rejects_pending_and_foreign_approval(sessionmaker):
    spec = _spec()
    target = spec.approval_target("deploy")
    async with transaction(sessionmaker) as session:
        pending = await approvals_svc.create_approval(session, owner_id=OWNER, target=target)  # не решено
    gate = deployer.OwnerApprovalGate(sessionmaker, OWNER)
    with pytest.raises(SwarmError) as caught:
        await run_deploy(spec, approval_id=pending.approval_id, gate=gate, runner=FakeRunner(), smoke=FakeSmoke())
    assert caught.value.code is ErrorCode.approval_required

    # согласие на деплой — не согласие на откат (другой payload_hash)
    async with transaction(sessionmaker) as session:
        row = await approvals_svc.create_approval(session, owner_id=OWNER, target=target, approved=True)
    with pytest.raises(SwarmError) as caught:
        await run_rollback(spec, approval_id=row.approval_id, gate=gate, runner=FakeRunner(), smoke=FakeSmoke())
    assert caught.value.code is ErrorCode.approval_required
