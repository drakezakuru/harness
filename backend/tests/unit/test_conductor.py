"""DAG плана: `depends_on`, проверка существования зависимостей и циклов (a14-plan-dag)."""

from __future__ import annotations

import json
import uuid
from copy import deepcopy

import pytest
from sqlalchemy import select

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.royal import SwarmPlan
from swarmdeck.services import conductor
from swarmdeck.wire.errors import SwarmError

STEP_PLAN = {
    "title": "DAG-план",
    "goal": "Сначала собрать, потом проверить",
    "steps": [
        {
            "zone": "swarmdeck",
            "prompt": "Собери данные",
            "role": "coder",
            "budget": 1.0,
        },
        {
            "zone": "swarmdeck",
            "prompt": "Проверь результат первого шага",
            "role": "coder",
            "budget": 0.5,
            "depends_on": [1],
        },
    ],
}


def _copy() -> dict:
    return json.loads(json.dumps(STEP_PLAN))


def test_plan_without_depends_on_stays_legacy_compatible():
    plan = conductor.validate_roy_plan(_copy())
    assert [step["depends_on"] for step in plan["steps"]] == [[], [1]]

    legacy = _copy()
    legacy["steps"][1].pop("depends_on")
    plan = conductor.validate_roy_plan(legacy)
    assert plan["steps"][0]["depends_on"] == []
    assert plan["steps"][1]["depends_on"] == []
    assert conductor.estimate_plan(plan)["agents"] == 2


def test_plan_depends_on_is_normalised_and_deduplicated():
    plan = _copy()
    plan["steps"][1]["depends_on"] = [1, 1]
    clean = conductor.validate_roy_plan(plan)
    assert clean["steps"][1]["depends_on"] == [1]


def test_plan_goal_mentions_dependencies():
    goal = conductor.plan_goal(conductor.validate_roy_plan(_copy()))
    assert "после шагов 1" in goal


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["steps"][1].update(depends_on=[3]),
        lambda p: p["steps"][1].update(depends_on=[0]),
        lambda p: p["steps"][1].update(depends_on=["1"]),
        lambda p: p["steps"][1].update(depends_on=[True]),
        lambda p: p["steps"][1].update(depends_on=1),
        lambda p: p["steps"][0].update(depends_on=[2]) or p["steps"][1].update(depends_on=[1]),
        lambda p: p["steps"][0].update(depends_on=[1]),
        lambda p: p["steps"][0].update(depends_on=[2]),
    ],
)
def test_plan_rejects_bad_or_cyclic_dependencies(mutate):
    plan = _copy()
    mutate(plan)
    with pytest.raises(SwarmError) as error:
        conductor.validate_roy_plan(plan)
    assert error.value.field_errors


def test_plan_allows_forward_reference_without_cycle():
    plan = _copy()
    plan["steps"][0]["depends_on"] = [2]
    plan["steps"][1]["depends_on"] = []
    clean = conductor.validate_roy_plan(deepcopy(plan))
    assert clean["steps"][0]["depends_on"] == [2]

@pytest.mark.pg
async def test_launch_plan_wires_dash_dependencies_to_task_ids(sessionmaker):
    owner = uuid.UUID(int=303)
    plan_id = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        session.add(
            SwarmPlan(
                id=plan_id,
                session_id=None,
                created_by=owner,
                status="proposed",
                plan=_copy(),
                estimated_agents=2,
                estimated_cost_usd=1.5,
                estimated_minutes=1,
            )
        )
    async with transaction(sessionmaker) as session:
        launched = await conductor.launch_plan(session, owner, plan_id)
    async with transaction(sessionmaker) as session:
        rows = (
            await session.scalars(
                select(Task)
                .where(Task.params["swarm_plan_id"].astext == str(plan_id))
                .order_by(Task.created_at)
            )
        ).all()
    assert launched["task_ids"] == [str(task.id) for task in rows]
    assert rows[1].params["roy_depends_on"] == [str(rows[0].id)]
    # старый план/шаг без depends_on не получает искусственных зависимостей
    assert "roy_depends_on" not in rows[0].params
