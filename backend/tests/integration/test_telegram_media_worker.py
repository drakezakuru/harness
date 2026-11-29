"""MediaWorker: путь задания от queued до ready/unknown с подставным провайдером и admission."""

import asyncio
import io
import uuid
from decimal import Decimal

import pytest
from PIL import Image

from swarmdeck.core.db import transaction
from swarmdeck.core.models.telegram import TelegramMediaJob
from swarmdeck.services import telegram as svc
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.telegram_media import MediaResult, MediaWorker
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import ErrorCode, SwarmError
from tests.integration.test_telegram_assignments import running_task
from tests.integration.test_telegram_integration import OWNER, fixture_route

pytestmark = pytest.mark.pg


def png(width=30, height=20):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "blue").save(buf, format="PNG")
    return buf.getvalue()


class Provider:
    def __init__(self, result=None, price=Decimal("0"), error=None):
        self.result, self.price, self.error = result, price, error
        self.generated = 0

    async def quote(self, kind, prompt):
        return self.price

    async def generate(self, kind, prompt):
        self.generated += 1
        if self.error:
            raise self.error
        return self.result


class Admission:
    def __init__(self):
        self.calls = []

    async def reserve(self, job_id, task_id, bound):
        self.calls.append("reserve")
        return uuid.uuid4()

    async def dispatched(self, reservation_id):
        self.calls.append("dispatched")

    async def settle(self, reservation_id, *, unknown):
        self.calls.append(f"settle:{unknown}")

    async def abandon(self, reservation_id):
        self.calls.append("abandon")


async def make_job(sessionmaker, kind="image", provider="synthetic"):
    bot, target = await fixture_route(sessionmaker)
    task_id, _ = await running_task(sessionmaker)
    async with transaction(sessionmaker) as s:
        await svc.assign(
            s, OWNER, dto.AssignmentInput(task_id=task_id, bot_id=bot.id, targets=[target.id], actions=["media"])
        )
        job = await svc.add_media_job(
            s,
            OWNER,
            dto.MediaInput(
                bot_id=bot.id, target_id=target.id, task_id=task_id, kind=kind, prompt="Синтетика", provider=provider
            ),
        )
    return job.id


async def state(sessionmaker, job_id):
    async with transaction(sessionmaker) as s:
        return (await s.get(TelegramMediaJob, job_id)).state


@pytest.mark.parametrize("kind", ["image", "emoji", "avatar"])
async def test_worker_success_marks_ready_for_each_image_kind(sessionmaker, tmp_path, kind):
    storage = ArtifactStorage(tmp_path / "store")
    job_id = await make_job(sessionmaker, kind)
    admission = Admission()
    worker = MediaWorker(sessionmaker, {"synthetic": Provider(MediaResult(png(), "image/png"))}, admission, storage)
    artifact = await worker.run_job(OWNER, job_id)
    assert admission.calls == ["reserve", "dispatched", "settle:False"]
    assert await state(sessionmaker, job_id) == "ready"
    async with transaction(sessionmaker) as s:
        assert (await s.get(TelegramMediaJob, job_id)).artifact_id == uuid.UUID(artifact.artifact_id)
    assert not worker.active


@pytest.mark.parametrize(
    "result",
    [MediaResult(b"", "image/png"), MediaResult(b"x", "text/html"), MediaResult("не байты", "image/png")],
)
async def test_worker_bad_provider_output_settles_unknown(sessionmaker, tmp_path, result):
    job_id = await make_job(sessionmaker)
    admission = Admission()
    worker = MediaWorker(sessionmaker, {"synthetic": Provider(result)}, admission, ArtifactStorage(tmp_path / "s"))
    with pytest.raises(SwarmError):
        await worker.run_job(OWNER, job_id)
    assert admission.calls == ["reserve", "dispatched", "settle:True"]
    assert await state(sessionmaker, job_id) == "unknown"


async def test_worker_provider_error_after_dispatch_is_unknown(sessionmaker, tmp_path):
    job_id = await make_job(sessionmaker)
    admission = Admission()
    provider = Provider(error=SwarmError(ErrorCode.dependency_unavailable))
    worker = MediaWorker(sessionmaker, {"synthetic": provider}, admission, ArtifactStorage(tmp_path / "s"))
    with pytest.raises(SwarmError):
        await worker.run_job(OWNER, job_id)
    assert provider.generated == 1
    assert admission.calls[-1] == "settle:True"
    assert await state(sessionmaker, job_id) == "unknown"


async def test_worker_unregistered_provider_rejected_before_reservation(sessionmaker):
    job_id = await make_job(sessionmaker)
    admission = Admission()
    worker = MediaWorker(sessionmaker, {}, admission, storage=None)
    with pytest.raises(SwarmError) as info:
        await worker.run_job(OWNER, job_id)
    assert info.value.code == ErrorCode.dependency_unavailable
    assert admission.calls == []
    assert await state(sessionmaker, job_id) == "queued"


@pytest.mark.parametrize("price", [None, Decimal("-1"), Decimal("NaN"), "0.5"])
async def test_worker_unknown_or_invalid_price_never_reserves(sessionmaker, price):
    job_id = await make_job(sessionmaker)
    admission = Admission()
    provider = Provider(MediaResult(png(), "image/png"), price=price)
    worker = MediaWorker(sessionmaker, {"synthetic": provider}, admission, storage=None)
    with pytest.raises(SwarmError):
        await worker.run_job(OWNER, job_id)
    assert admission.calls == [] and provider.generated == 0
    assert await state(sessionmaker, job_id) == "queued"


async def test_worker_second_run_of_same_job_is_state_conflict(sessionmaker, tmp_path):
    job_id = await make_job(sessionmaker)
    worker = MediaWorker(
        sessionmaker, {"synthetic": Provider(MediaResult(png(), "image/png"))}, Admission(), ArtifactStorage(tmp_path / "s")
    )
    await worker.run_job(OWNER, job_id)
    with pytest.raises(SwarmError) as info:
        await worker.run_job(OWNER, job_id)
    assert info.value.code == ErrorCode.state_conflict


async def test_worker_aclose_cancels_active_jobs(sessionmaker):
    job_id = await make_job(sessionmaker)
    gate = asyncio.Event()

    class Slow(Provider):
        async def quote(self, kind, prompt):
            gate.set()
            await asyncio.sleep(30)

    worker = MediaWorker(sessionmaker, {"synthetic": Slow()}, Admission(), storage=None)
    task = asyncio.create_task(worker.run_job(OWNER, job_id))
    await asyncio.wait_for(gate.wait(), 5)
    await worker.aclose()
    assert task.cancelled() and not worker.active
