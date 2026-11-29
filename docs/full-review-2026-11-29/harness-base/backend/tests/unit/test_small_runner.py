"""L10-SMALL-POOL: цикл агента стартует через пул малых агентов (подставной порт, без БД и сети)."""

import asyncio
import json

from swarmdeck.agents.contracts import parse_bootstrap
from swarmdeck.agents.loop import LoopResult
from swarmdeck.agents.small_runner import run_roy_agent, run_small_agent
from swarmdeck.services.small_pool import HostSample, PoolConfig, SmallAgentPool

ID1, ID2, ID3 = "6f0b8d3e-0000-4000-8000-000000000001", "6f0b8d3e-0000-4000-8000-000000000002", "6f0b8d3e-0000-4000-8000-000000000003"
DIGEST = "sha256:" + "a" * 64


def bootstrap():
    return parse_bootstrap({
        "schema_version": "0.2", "task_id": ID1, "run_id": ID2, "run_epoch": "1", "task_revision": "1", "role": "researcher",
        "subrole": None, "goal": "найти тарифы", "workspace_ref": ID3,
        "prompt_bundle": {"bundle_id": ID3, "revision": "1", "common_version_id": ID3, "role_version_id": ID3,
                          "subrole_version_id": None, "content_digest": DIGEST, "policy_revision": "1"},
        "adapter_ref": {"name": "loop", "version": "1", "image_digest": DIGEST},
        "capabilities": ["task.control", "tools.fetch", "tools.search", "children.spawn", "llm.free"], "checkpoint_artifact_id": None,
    })


class Port:
    def __init__(self):
        self.finished = None

    async def heartbeat(self):
        pass

    async def chat(self, messages):
        return json.dumps({"action": "finish", "outcome": "completed", "summary": "готово", "limitations": []})

    async def finish(self, outcome, summary, limitations, artifact_ids):
        self.finished = (outcome, summary)


def probe():
    return HostSample(ram_available_bytes=8 * 1024**3, ram_total_bytes=16 * 1024**3, load1=0.1, cpu_count=4, process_rss_bytes=100 * 1024**2)


async def test_small_agent_runs_through_pool_and_finishes():
    pool = SmallAgentPool(PoolConfig(small_max=2), probe=probe)
    port = Port()
    result = await run_small_agent(pool, bootstrap(), "правила", port)
    assert isinstance(result, LoopResult) and result.status == "finished" and result.steps == 1
    assert port.finished == ("completed", "готово")
    m = pool.metrics()
    assert m["finished"] == 1 and m["running"] == 0
    await pool.aclose()


async def test_roy_agent_uses_reserve_while_small_fill_their_cap():
    pool = SmallAgentPool(PoolConfig(small_max=1, roy_reserve=1), probe=probe)
    gate = asyncio.Event()

    class BusyPort(Port):
        async def chat(self, messages):
            await gate.wait()
            return await super().chat(messages)

    small = asyncio.create_task(run_small_agent(pool, bootstrap(), "правила", BusyPort()))
    await asyncio.sleep(0)
    assert pool.metrics()["running_small"] == 1
    roy = asyncio.create_task(run_roy_agent(pool, bootstrap(), "правила", BusyPort()))
    await asyncio.sleep(0.05)
    assert pool.metrics()["running_roy"] == 1
    gate.set()
    small_result, roy_result = await asyncio.gather(small, roy)
    assert small_result.status == "finished" and roy_result.status == "finished"
    await pool.aclose()
