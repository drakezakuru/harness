"""L8-FENCING: версия аренды роя — воскресший воркер не пишет поверх нового владельца.

Каждый захват инкрементит `lease_epoch`; записи результата (complete/fail/heartbeat/report)
проверяют epoch под блокировкой строки задачи. Повтор отчёта идемпотентен (CAS-дедуп),
после терминального состояния новый отчёт не пишется.
"""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from sqlalchemy import select, text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation, Task
from swarmdeck.roy_control import nodes, queue
from swarmdeck.services import artifacts, operations
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.testing.factories import digest
from swarmdeck.wire.enums import OperationKind, OperationSafety
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=1102)

REPORT = "# REPORT — fencing\n\n## Что сделано\n- первое\n"
OTHER_REPORT = "# REPORT — fencing\n\n## Что сделано\n- чужой текст\n"


async def make_node(sessionmaker, *, name, max_agents=1):
    async with transaction(sessionmaker) as session:
        node, token = await nodes.register(
            session,
            name=name,
            host="127.0.0.1",
            api_base="http://127.0.0.1:8000",
            roles=["swarmdeck"],
            max_agents=max_agents,
            owner_id=OWNER,
        )
    return node, token


async def enqueue(sessionmaker, prompt="долгая задача"):
    async with transaction(sessionmaker) as session:
        return await queue.enqueue(session, prompt=prompt, owner_id=OWNER)


async def claim(sessionmaker, node):
    async with transaction(sessionmaker) as session:
        return await queue.claim(session, node_id=uuid.UUID(node["node_id"]), capacity={})


async def pause_worker(owner_sessionmaker, job_id):
    async with owner_sessionmaker() as session:
        await session.execute(
            text("UPDATE roy_job_specs SET last_heartbeat_at = now() - interval '16 minutes' WHERE task_id = :id"),
            {"id": job_id},
        )
        await session.commit()


async def expire_retry_delay(owner_sessionmaker, job_id):
    async with owner_sessionmaker() as session:
        await session.execute(
            text("UPDATE tasks SET run_now_at = now() - interval '1 second' WHERE id = :id"),
            {"id": job_id},
        )
        await session.commit()


async def reap(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await queue.reap_stale(session)


async def complete(sessionmaker, node, job_id, epoch, state, result):
    async with transaction(sessionmaker) as session:
        return await queue.complete(
            session,
            job_id=job_id,
            node_id=uuid.UUID(node["node_id"]),
            lease_epoch=epoch,
            state=state,
            result=result,
        )


async def task_row(sessionmaker, job_id):
    async with sessionmaker() as session:
        return await session.scalar(select(Task).where(Task.id == job_id))


async def expect(code, coro):
    with pytest.raises(SwarmError) as caught:
        await coro
    assert caught.value.code is code, caught.value


@pytest.fixture
async def client(sessionmaker, tmp_path):
    storage = ArtifactStorage(tmp_path / "artifact-store")
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), artifact_storage=storage)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as value:
        yield value


async def upload_report(client, token, job_id, epoch, content):
    return await client.post(
        f"/api/roy/jobs/{job_id}/report",
        json={"lease_epoch": epoch, "content": content},
        headers={"Authorization": f"Bearer {token}"},
    )


async def linked_artifacts(sessionmaker, job_id):
    async with sessionmaker() as session:
        return await artifacts.list_task_artifacts(session, owner_id=OWNER, task_id=job_id)


async def test_every_capture_increments_lease_epoch(sessionmaker, owner_sessionmaker):
    node1, _ = await make_node(sessionmaker, name="w1")
    node2, _ = await make_node(sessionmaker, name="w2")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])

    first = await claim(sessionmaker, node1)
    assert first.job["lease_epoch"] == 1
    await pause_worker(owner_sessionmaker, job_id)
    report = await reap(sessionmaker)
    assert report[0]["action"] == "requeued" and report[0]["stale_epoch"] == 1
    await expire_retry_delay(owner_sessionmaker, job_id)
    second = await claim(sessionmaker, node2)
    # requeue и захват — каждый инкрементит версию: 1 → (requeue) 2 → (claim) 3
    assert second.job["lease_epoch"] == 3
    assert second.job["claimed_by_node_id"] == node2["node_id"]

    await pause_worker(owner_sessionmaker, job_id)
    await reap(sessionmaker)
    await expire_retry_delay(owner_sessionmaker, job_id)
    third = await claim(sessionmaker, node1)
    assert third.job["lease_epoch"] == 5
    assert third.job["claimed_by_node_id"] == node1["node_id"]


async def test_second_worker_owns_result_after_first_paused(sessionmaker, owner_sessionmaker):
    node1, _ = await make_node(sessionmaker, name="w1")
    node2, _ = await make_node(sessionmaker, name="w2")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])

    taken1 = await claim(sessionmaker, node1)
    epoch1 = taken1.job["lease_epoch"]
    async with transaction(sessionmaker) as session:
        await queue.heartbeat(session, job_id=job_id, node_id=uuid.UUID(node1["node_id"]), lease_epoch=epoch1)

    await pause_worker(owner_sessionmaker, job_id)
    await reap(sessionmaker)
    await expire_retry_delay(owner_sessionmaker, job_id)
    taken2 = await claim(sessionmaker, node2)
    epoch2 = taken2.job["lease_epoch"]
    assert epoch2 > epoch1

    await expect(
        ErrorCode.stale_run,
        complete(sessionmaker, node1, job_id, epoch1, "done", {"worker": 1}),
    )
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as beat:
            await queue.heartbeat(session, job_id=job_id, node_id=uuid.UUID(node1["node_id"]), lease_epoch=epoch1)
    assert beat.value.code is ErrorCode.forbidden

    done = await complete(sessionmaker, node2, job_id, epoch2, "done", {"worker": 2})
    assert done["state"] == "done" and done["result"] == {"worker": 2}

    await expect(
        ErrorCode.stale_run,
        complete(sessionmaker, node1, job_id, epoch1, "done", {"worker": 1}),
    )
    await expect(
        ErrorCode.stale_run,
        complete(sessionmaker, node1, job_id, epoch1, "failed", {"worker": 1}),
    )
    task = await task_row(sessionmaker, job_id)
    assert task.state == "done" and task.result == {"worker": 2} and task.result_outcome == "completed"


async def test_concurrent_completes_after_reclaim_keep_second_worker_result(sessionmaker, owner_sessionmaker):
    node1, _ = await make_node(sessionmaker, name="w1")
    node2, _ = await make_node(sessionmaker, name="w2")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])
    taken1 = await claim(sessionmaker, node1)
    await pause_worker(owner_sessionmaker, job_id)
    await reap(sessionmaker)
    await expire_retry_delay(owner_sessionmaker, job_id)
    taken2 = await claim(sessionmaker, node2)

    outcomes = await asyncio.gather(
        complete(sessionmaker, node1, job_id, taken1.job["lease_epoch"], "done", {"worker": 1}),
        complete(sessionmaker, node2, job_id, taken2.job["lease_epoch"], "done", {"worker": 2}),
        return_exceptions=True,
    )
    stale = [item for item in outcomes if isinstance(item, SwarmError)]
    assert len(stale) == 1 and stale[0].code is ErrorCode.stale_run
    task = await task_row(sessionmaker, job_id)
    assert task.state == "done" and task.result == {"worker": 2}


async def test_same_node_reclaim_fences_old_epoch(sessionmaker, owner_sessionmaker):
    node, _ = await make_node(sessionmaker, name="w1")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])
    taken1 = await claim(sessionmaker, node)
    epoch1 = taken1.job["lease_epoch"]
    await pause_worker(owner_sessionmaker, job_id)
    await reap(sessionmaker)
    await expire_retry_delay(owner_sessionmaker, job_id)
    taken2 = await claim(sessionmaker, node)
    epoch2 = taken2.job["lease_epoch"]
    assert epoch2 > epoch1 and taken2.job["claimed_by_node_id"] == node["node_id"]

    await expect(
        ErrorCode.stale_run,
        complete(sessionmaker, node, job_id, epoch1, "done", {"attempt": "old"}),
    )
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as beat:
            await queue.heartbeat(session, job_id=job_id, node_id=uuid.UUID(node["node_id"]), lease_epoch=epoch1)
    assert beat.value.code is ErrorCode.stale_run
    done = await complete(sessionmaker, node, job_id, epoch2, "done", {"attempt": "new"})
    assert done["result"] == {"attempt": "new"}


async def test_stale_report_rejected_after_reclaim_by_other_node(client, sessionmaker, owner_sessionmaker):
    node1, token1 = await make_node(sessionmaker, name="w1")
    node2, _ = await make_node(sessionmaker, name="w2")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])
    taken1 = await claim(sessionmaker, node1)
    first = await upload_report(client, token1, job_id, taken1.job["lease_epoch"], REPORT)
    assert first.status_code == 200, first.text
    artifact_id = first.json()["artifact_id"]

    await pause_worker(owner_sessionmaker, job_id)
    await reap(sessionmaker)
    await expire_retry_delay(owner_sessionmaker, job_id)
    taken2 = await claim(sessionmaker, node2)

    stale = await upload_report(client, token1, job_id, taken1.job["lease_epoch"], OTHER_REPORT)
    assert stale.status_code == 403 and stale.json()["error"]["code"] == "forbidden"
    forged = await upload_report(client, token1, job_id, taken2.job["lease_epoch"], OTHER_REPORT)
    assert forged.status_code == 403 and forged.json()["error"]["code"] == "forbidden"
    linked = await linked_artifacts(sessionmaker, job_id)
    assert [str(item.artifact_id) for item in linked] == [artifact_id]


async def test_stale_report_rejected_after_same_node_reclaim(client, sessionmaker, owner_sessionmaker):
    node, token = await make_node(sessionmaker, name="w1")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])
    taken1 = await claim(sessionmaker, node)
    first = await upload_report(client, token, job_id, taken1.job["lease_epoch"], REPORT)
    assert first.status_code == 200, first.text
    artifact_id = first.json()["artifact_id"]

    await pause_worker(owner_sessionmaker, job_id)
    await reap(sessionmaker)
    await expire_retry_delay(owner_sessionmaker, job_id)
    taken2 = await claim(sessionmaker, node)

    stale = await upload_report(client, token, job_id, taken1.job["lease_epoch"], OTHER_REPORT)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_run"
    linked = await linked_artifacts(sessionmaker, job_id)
    assert [str(item.artifact_id) for item in linked] == [artifact_id]

    fresh = await upload_report(client, token, job_id, taken2.job["lease_epoch"], OTHER_REPORT)
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["artifact_id"] != artifact_id


async def test_report_after_cancel_is_rejected(client, sessionmaker):
    node, token = await make_node(sessionmaker, name="w1")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])
    taken = await claim(sessionmaker, node)
    async with transaction(sessionmaker) as session:
        await queue.cancel(session, job_id=job_id)
    rejected = await upload_report(client, token, job_id, taken.job["lease_epoch"], REPORT)
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "stale_run"
    assert await linked_artifacts(sessionmaker, job_id) == []


async def test_report_retry_is_idempotent_and_complete_replay_keeps_artifact(client, sessionmaker):
    node, token = await make_node(sessionmaker, name="w1")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])
    taken = await claim(sessionmaker, node)
    epoch = taken.job["lease_epoch"]
    headers = {"Authorization": f"Bearer {token}"}

    first = await upload_report(client, token, job_id, epoch, REPORT)
    assert first.status_code == 200, first.text
    retry = await upload_report(client, token, job_id, epoch, REPORT)
    assert retry.status_code == 200 and retry.json()["artifact_id"] == first.json()["artifact_id"]
    linked = await linked_artifacts(sessionmaker, job_id)
    assert [str(item.artifact_id) for item in linked] == [first.json()["artifact_id"]]

    body = {
        "state": "done",
        "lease_epoch": epoch,
        "result": {"outcome": "completed", "report_markdown": REPORT},
    }
    done = await client.post(f"/api/roy/jobs/{job_id}/complete", json=body, headers=headers)
    assert done.status_code == 200, done.text
    saved = done.json()["job"]["result"]
    assert saved["artifact_id"] == first.json()["artifact_id"] and "report_markdown" not in saved

    replay = await client.post(f"/api/roy/jobs/{job_id}/complete", json=body, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json()["job"]["result"] == saved
    linked = await linked_artifacts(sessionmaker, job_id)
    assert [str(item.artifact_id) for item in linked] == [first.json()["artifact_id"]]


async def test_report_with_new_content_after_done_is_rejected(client, sessionmaker):
    node, token = await make_node(sessionmaker, name="w1")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])
    taken = await claim(sessionmaker, node)
    epoch = taken.job["lease_epoch"]
    first = await upload_report(client, token, job_id, epoch, REPORT)
    assert first.status_code == 200, first.text
    done = await complete(sessionmaker, node, job_id, epoch, "done", {"ok": True})
    assert done["state"] == "done"

    rejected = await upload_report(client, token, job_id, epoch, OTHER_REPORT)
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "stale_run"
    replay = await upload_report(client, token, job_id, epoch, REPORT)
    assert replay.status_code == 200 and replay.json()["artifact_id"] == first.json()["artifact_id"]
    linked = await linked_artifacts(sessionmaker, job_id)
    assert [str(item.artifact_id) for item in linked] == [first.json()["artifact_id"]]


async def test_complete_replay_does_not_overwrite_terminal_result(sessionmaker):
    node, _ = await make_node(sessionmaker, name="w1")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])
    taken = await claim(sessionmaker, node)
    epoch = taken.job["lease_epoch"]
    done = await complete(sessionmaker, node, job_id, epoch, "done", {"worker": 1})
    replay = await complete(sessionmaker, node, job_id, epoch, "done", {"worker": "ignored"})
    assert replay["result"] == done["result"] == {"worker": 1}
    await expect(ErrorCode.stale_run, complete(sessionmaker, node, job_id, epoch, "failed", {"worker": 1}))
    task = await task_row(sessionmaker, job_id)
    assert task.state == "done" and task.result == {"worker": 1}


async def test_inline_report_only_written_after_stop_epoch_check(client, sessionmaker, tmp_path):
    node, token = await make_node(sessionmaker, name="w1")
    job_id = uuid.UUID((await enqueue(sessionmaker))["job_id"])
    taken = (await claim(sessionmaker, node)).job
    url = f"/api/roy/jobs/{job_id}/complete"
    headers = {"Authorization": f"Bearer {token}"}
    body = {
        "lease_epoch": taken["lease_epoch"],
        "stop_epoch": taken["stop_epoch"] + 1,
        "result": {"report_markdown": OTHER_REPORT},
    }

    rejected = await client.post(url, json=body, headers=headers)
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "stale_run"
    assert await linked_artifacts(sessionmaker, job_id) == []
    assert not any(path.is_file() for path in (tmp_path / "artifact-store").rglob("*"))
    assert (await task_row(sessionmaker, job_id)).state == "starting"

    body["stop_epoch"] = taken["stop_epoch"]
    accepted = await client.post(url, json=body, headers=headers)
    assert accepted.status_code == 200, accepted.text
    saved = accepted.json()["job"]["result"]
    assert [item.artifact_id for item in await linked_artifacts(sessionmaker, job_id)] == [
        saved["artifact_id"]
    ]


async def test_http_reclaimed_job_only_commits_second_workers_inline_report(
    client, sessionmaker, owner_sessionmaker, tmp_path,
):
    _, token1 = await make_node(sessionmaker, name="w1")
    _, token2 = await make_node(sessionmaker, name="w2")
    job_id = uuid.UUID((await enqueue(sessionmaker))["job_id"])

    async def capture(token):
        response = await client.post("/api/roy/claim", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200, response.text
        job = response.json()["job"]
        assert job["job_id"] == str(job_id)
        return job["lease_epoch"]

    async def finish(token, epoch, worker, report):
        return await client.post(
            f"/api/roy/jobs/{job_id}/complete",
            headers={"Authorization": f"Bearer {token}"},
            json={"lease_epoch": epoch, "result": {"worker": worker, "report_markdown": report}},
        )

    first_epoch = await capture(token1)
    await pause_worker(owner_sessionmaker, job_id)
    assert (await reap(sessionmaker))[0]["action"] == "requeued"
    await expire_retry_delay(owner_sessionmaker, job_id)
    second_epoch = await capture(token2)
    assert second_epoch > first_epoch
    stale, fresh = await asyncio.gather(
        finish(token1, first_epoch, 1, OTHER_REPORT), finish(token2, second_epoch, 2, REPORT),
    )
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_run"
    assert "stale_lease" in stale.json()["error"]["message"]
    assert fresh.status_code == 200, fresh.text
    task = await task_row(sessionmaker, job_id)
    assert task.state == "done" and task.result == fresh.json()["job"]["result"]
    assert task.result["worker"] == 2
    assert [item.artifact_id for item in await linked_artifacts(sessionmaker, job_id)] == [
        task.result["artifact_id"]
    ]
    files = [path for path in (tmp_path / "artifact-store").rglob("*") if path.is_file()]
    assert [path.read_bytes() for path in files] == [REPORT.encode()]
    replay = await finish(token2, second_epoch, 2, REPORT)
    assert replay.status_code == 200 and replay.json()["job"]["result"] == task.result


async def test_report_operation_id_persists_one_receipt_and_rejects_changed_content(
    client, sessionmaker, tmp_path,
):
    node, token = await make_node(sessionmaker, name="w1")
    job_id = uuid.UUID((await enqueue(sessionmaker))["job_id"])
    epoch = (await claim(sessionmaker, node)).job["lease_epoch"]
    operation_id = uuid.uuid4()

    async def report(content, key=operation_id):
        return await client.post(
            f"/api/roy/jobs/{job_id}/report",
            json={"lease_epoch": epoch, "content": content, "operation_id": str(key)},
            headers={"Authorization": f"Bearer {token}"},
        )

    first, replay = await asyncio.gather(report(REPORT), report(REPORT))
    assert first.status_code == replay.status_code == 200, (first.text, replay.text)
    assert first.json() == replay.json()
    artifact_id = first.json()["artifact_id"]
    conflict = await report(OTHER_REPORT)
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "idempotency_conflict"
    await complete(sessionmaker, node, job_id, epoch, "done", {"artifact_id": artifact_id})
    terminal = await report(REPORT)
    assert terminal.status_code == 200 and terminal.json() == first.json()
    new_key = await report(REPORT, uuid.uuid4())
    assert new_key.status_code == 409 and new_key.json()["error"]["code"] == "stale_run"

    async with sessionmaker() as session:
        receipt, = (await session.scalars(select(ExternalOperation).where(
            ExternalOperation.task_id == job_id,
        ))).all()
        assert receipt.logical_action_key == f"roy.report:{operation_id}"
        assert receipt.state == "succeeded" and str(receipt.result_artifact_id) == artifact_id
    assert [item.artifact_id for item in await linked_artifacts(sessionmaker, job_id)] == [artifact_id]
    files = [path for path in (tmp_path / "artifact-store").rglob("*") if path.is_file()]
    assert [path.read_bytes() for path in files] == [REPORT.encode()]


async def test_exhausted_stale_lease_is_terminal_and_resurrected_worker_cannot_overwrite(
    sessionmaker, owner_sessionmaker
):
    """После двух requeue пульс не вернулся: результат stale_lease финален, старые epoch бессильны."""
    node, _ = await make_node(sessionmaker, name="w1")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])
    first = await claim(sessionmaker, node)
    stale_epochs = [first.job["lease_epoch"]]
    for _ in range(2):
        await pause_worker(owner_sessionmaker, job_id)
        report = await reap(sessionmaker)
        assert report[0]["action"] == "requeued"
        await expire_retry_delay(owner_sessionmaker, job_id)
        taken = await claim(sessionmaker, node)
        stale_epochs.append(taken.job["lease_epoch"])

    await pause_worker(owner_sessionmaker, job_id)
    report = await reap(sessionmaker)
    assert report[0]["action"] == "failed"
    task = await task_row(sessionmaker, job_id)
    assert task.state == "failed" and task.result == {
        "reason": "stale_lease",
        "lease_epoch": report[0]["stale_epoch"],
    }

    for epoch in stale_epochs:
        await expect(
            ErrorCode.stale_run,
            complete(sessionmaker, node, job_id, epoch, "done", {"worker": "resurrected"}),
        )
        await expect(
            ErrorCode.stale_run,
            complete(sessionmaker, node, job_id, epoch, "failed", {"worker": "resurrected"}),
        )
    task = await task_row(sessionmaker, job_id)
    assert task.state == "failed" and task.result["reason"] == "stale_lease"


async def test_operation_id_replay_does_not_create_a_second_side_effect(sessionmaker):
    """Повтор сайд-эффекта (PR/сообщение) держится на operation_id: один ключ — одна отправка."""
    job = await enqueue(sessionmaker, "сайд-эффект")
    job_id = uuid.UUID(job["job_id"])

    async def prepare():
        async with transaction(sessionmaker) as session:
            return await operations.prepare(
                session,
                kind=OperationKind.patch_accept,
                safety=OperationSafety.remote_idempotent,
                logical_action_key=f"fencing-side-effect:{job_id}",
                arguments_hash=digest("отчёт"),
                task_id=job_id,
            )

    first, again = await prepare(), await prepare()
    assert first.created and not again.created
    assert again.operation.operation_id == first.operation.operation_id

    sent: list[tuple[str, str]] = []

    async def send_once(_session, op, attempt):
        sent.append((str(op.operation_id), str(attempt.attempt_id)))

    async def dispatch(expected_revision):
        async with transaction(sessionmaker) as session:
            return await operations.dispatch(
                session,
                first.attempt.attempt_id,
                expected_revision=expected_revision,
                on_dispatch=send_once,
            )

    await dispatch(first.operation.revision)
    async with transaction(sessionmaker) as session:
        current = await operations.get_operation(session, first.operation.operation_id)
    with pytest.raises(SwarmError) as rejected:
        await dispatch(int(current.revision))
    assert rejected.value.code is ErrorCode.state_conflict
    replay = await prepare()
    assert not replay.created and replay.operation.operation_id == first.operation.operation_id
    assert sent == [(str(first.operation.operation_id), str(first.attempt.attempt_id))]


async def test_digest_lookup_is_scoped_to_its_own_task(sessionmaker, tmp_path):
    """Идемпотентный повтор побочного эффекта не подхватывает чужой артефакт с тем же содержимым."""
    storage = ArtifactStorage(tmp_path / "artifact-store")
    job_a = await enqueue(sessionmaker, "A")
    job_b = await enqueue(sessionmaker, "B")
    id_a, id_b = uuid.UUID(job_a["job_id"]), uuid.UUID(job_b["job_id"])
    payload = b"# odin i tot zhe otchet\n"
    async with sessionmaker() as session:
        owned_by_b = await artifacts.put_artifact(
            session,
            storage,
            owner_id=OWNER,
            created_by=OWNER,
            content=payload,
            mime_type="text/markdown",
            task_id=id_b,
        )
        await session.commit()

    digest = owned_by_b.content_digest
    async with sessionmaker() as session:
        foreign = await artifacts.find_artifact_by_digest(
            session, owner_id=OWNER, content_digest=digest, task_id=id_a
        )
        own = await artifacts.find_artifact_by_digest(
            session, owner_id=OWNER, content_digest=digest, task_id=id_b
        )
    assert foreign is None
    assert own is not None and own.artifact_id == owned_by_b.artifact_id


async def test_terminal_report_replay_does_not_claim_another_tasks_artifact(client, sessionmaker):
    """Повтор отчёта после done ищет артефакт своей задачи, а не чужой с теми же байтами.

    `put_artifact` дедуплицирует blob глобально по владельцу и привязывает его к задачам через
    `artifact_tasks`. Если у задачи A своего отчёта нет, а такой же по байтам артефакт принадлежит
    только задаче B, повтор для A обязан получить stale_run, а не artifact_id задачи B.
    """
    node, token = await make_node(sessionmaker, name="w1")

    job_b = await enqueue(sessionmaker, "B")
    id_b = uuid.UUID(job_b["job_id"])
    taken_b = await claim(sessionmaker, node)
    report_b = await upload_report(client, token, id_b, taken_b.job["lease_epoch"], REPORT)
    assert report_b.status_code == 200, report_b.text
    assert (await complete(sessionmaker, node, id_b, taken_b.job["lease_epoch"], "done", {"ok": True}))["state"] == "done"

    # A завершается без своего отчёта: артефакта, привязанного к A, нет.
    job_a = await enqueue(sessionmaker, "A")
    id_a = uuid.UUID(job_a["job_id"])
    taken_a = await claim(sessionmaker, node)
    assert (await complete(sessionmaker, node, id_a, taken_a.job["lease_epoch"], "done", {"ok": True}))["state"] == "done"
    assert await linked_artifacts(sessionmaker, id_a) == []

    stolen = await upload_report(client, token, id_a, taken_a.job["lease_epoch"], REPORT)
    assert stolen.status_code == 409 and stolen.json()["error"]["code"] == "stale_run"
    assert await linked_artifacts(sessionmaker, id_a) == []
    assert [str(item.artifact_id) for item in await linked_artifacts(sessionmaker, id_b)] == [
        report_b.json()["artifact_id"]
    ]


async def test_terminal_stale_lease_blocks_report_from_every_resurrected_worker(
    client, sessionmaker, owner_sessionmaker
):
    """После финального stale_lease ни один старый epoch не может записать REPORT.md."""
    node, token = await make_node(sessionmaker, name="w1")
    job = await enqueue(sessionmaker)
    job_id = uuid.UUID(job["job_id"])
    epochs: list[int] = []
    while True:
        taken = await claim(sessionmaker, node)
        epochs.append(taken.job["lease_epoch"])
        await pause_worker(owner_sessionmaker, job_id)
        reaped = await reap(sessionmaker)
        if reaped[0]["action"] == "failed":
            break
        await expire_retry_delay(owner_sessionmaker, job_id)

    task = await task_row(sessionmaker, job_id)
    assert task.state == "failed" and task.result["reason"] == "stale_lease"
    for epoch in epochs:
        rejected = await upload_report(client, token, job_id, epoch, REPORT)
        assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "stale_run"
    assert await linked_artifacts(sessionmaker, job_id) == []
