"""Роли судьи и аудитора решений зарегистрированы во всех местах перечисления ролей.

Новая роль, забытая в одном из списков, — это роль, которую нельзя ни поставить в план,
ни назначить модель, ни создать задачей: тест держит списки синхронными.
"""

from pathlib import Path

import pytest

from swarmdeck.agents.actions import ActionError, Spawn, parse_action
from swarmdeck.services import capabilities
from swarmdeck.services.agent_model_settings import ROLES, env_default_models
from swarmdeck.wire import c02_commands
from swarmdeck.wire.enums import Role

NEW_ROLES = ("action-judge", "decision-auditor")
PROMPTS = Path(__file__).parents[2] / "swarmdeck" / "agents" / "prompts"


def test_the_wire_enum_knows_the_new_roles():
    values = {member.value for member in Role}
    for role in NEW_ROLES:
        assert role in values, role


def test_capabilities_and_subroles_cover_the_new_roles():
    for role in NEW_ROLES:
        assert role in capabilities.ROLE_CAPABILITIES, role
        assert role in capabilities.SUBROLES, role
        assert capabilities.grant_for(role), role  # роль выдаётся, а не падает forbidden


def test_the_judge_gets_no_network_no_sandbox_and_no_spawn():
    """Судья не должен стать способом обойти гейт, который сам же и проверяет."""
    granted = set(capabilities.grant_for("action-judge"))
    assert not {cap for cap in granted if cap.startswith(("tools.", "browser.", "feeds.", "sandbox.", "patch."))}
    assert "children.spawn" not in granted and "llm.paid" not in granted


def test_the_decision_auditor_writes_only_its_own_report():
    granted = set(capabilities.grant_for("decision-auditor"))
    assert "artifact.write" in granted and "artifact.read" in granted and "journal.read" in granted
    assert "children.spawn" not in granted
    assert not {cap for cap in granted if cap.startswith(("tools.", "browser.", "sandbox.", "patch."))}


def test_the_conductor_knows_the_new_roles():
    from swarmdeck.services import conductor

    for role in NEW_ROLES:
        assert role in conductor.PLAN_ROLES, role
        assert role in conductor.ROLE_ESTIMATE, role
        assert role in conductor.ROLE_TOKEN_ESTIMATE, role


def test_the_wire_commands_accept_the_new_roles():
    for payload in (c02_commands.CreateTaskPayload, c02_commands.SpawnPayload):
        role_field = payload.model_fields["role"].annotation
        allowed = set(role_field.__args__)
        for role in NEW_ROLES:
            assert role in allowed, (payload.__name__, role)


def test_the_model_matrix_has_the_new_roles_with_defaults():
    for role in NEW_ROLES:
        assert role in ROLES, role
    defaults = env_default_models("base", "strong")
    for role in NEW_ROLES:
        assert defaults[role]["normal"] and defaults[role]["important"], role


def test_the_agent_models_route_literal_lists_the_new_roles():
    from swarmdeck.api.routes import agent_models

    allowed = set(agent_models.ModelSelection.model_fields["role"].annotation.__args__)
    for role in NEW_ROLES:
        assert role in allowed, role


def test_every_new_role_has_a_seed_prompt_that_mentions_jev_ask():
    for role in NEW_ROLES:
        seed = PROMPTS / f"role__{role}.md"
        assert seed.is_file(), seed
        text = seed.read_text("utf-8")
        assert "jev.ask" in text, role
        assert len(text) > 500, role  # сид-заглушка не описывает роль


def test_spawn_still_refuses_the_new_roles():
    """Роли судьи и аудитора — служебные: подзадачей их не породить (граница spawn не тронута)."""
    for role in NEW_ROLES:
        with pytest.raises(ActionError):
            parse_action(f'{{"action":"spawn","role":"{role}","goal":"разобрать решение"}}')
    assert isinstance(parse_action('{"action":"spawn","role":"researcher","goal":"g"}'), Spawn)


def test_the_new_roles_cannot_be_spawned_at_all():
    """Служебные роли не порождаются подзадачей: граница spawn (`dontdo.guards.spawn`) их не знает,
    поэтому потолок родителя им не выдают — запрос падает forbidden, а не сужается молча."""
    from swarmdeck.wire.errors import ErrorCode, SwarmError

    parent = {"task.control", "artifact.read", "journal.read"}
    for role in NEW_ROLES:
        with pytest.raises(SwarmError) as caught:
            capabilities.grant_for(role, parent_capabilities=parent)
        assert caught.value.code is ErrorCode.forbidden
