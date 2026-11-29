"""Owner-granted unlimited attempts: never exhausted, never refill, model stays the configured fallback."""
from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


authority = load('autopilot_execution_policy', ROOT / 'backend/swarmdeck/services/autopilot_execution_policy.py')
runtime = load('execution_runtime_unlimited_tests', ROOT / 'deploy/dev-swarm/execution_runtime.py')


def policy():
    return {'schema_version': '0.2', 'revision': '1', 'updated_at': None,
            'settings': copy.deepcopy(authority.DEFAULT_SETTINGS)}


def registry():
    return {'default': 'zb/sonnet-5.5', 'providers': {'zb': {
        'baseURL': runtime.BRIDGE_URL, 'npm': '@ai-sdk/openai-compatible', 'apiKey': 'synthetic-test-only',
        'models': {'sonnet-5.5': {'name': 'claude-sonnet-5.5'}, 'gpt-6.1-sol': {'name': 'gpt-6.1-sol'},
                   'gpt-6-astra': {'name': 'gpt-6-astra'}}}}}


def bind(state, attempt):
    state['attempt'] = attempt
    return runtime.bind_attempt(state, 'stage1', 'panel', policy(), registry())


def test_default_budget_is_still_five_plus_two():
    state = {}
    for attempt in range(7):
        bind(state, attempt)
    assert runtime.retry_exhausted(state) is True
    with pytest.raises(runtime.RuntimePolicyError, match='exhausted'):
        bind(state, 7)


def test_owner_unlimited_never_exhausts_and_keeps_the_fallback_model():
    state = {'owner_unlimited_attempts': True}
    for attempt in range(40):
        binding = bind(state, attempt)
        assert runtime.retry_exhausted(state) is False
        assert binding['slot'] == attempt
    assert binding['role'] == 'fallback' and binding['reason'] == 'owner-unlimited-attempts'
    assert binding['model'] == policy()['settings']['autopilots']['panel']['fallback_models'][0]
    budget = runtime.current_budget(state)
    assert budget['unlimited_attempts'] is True and budget['exhausted'] is False


def test_primary_slots_are_unchanged_by_the_flag():
    state = {'owner_unlimited_attempts': True}
    first = bind(state, 0)
    assert first['role'] == 'primary' and first['reason'] == 'primary-attempt-budget'


def test_only_the_exact_boolean_true_enables_it():
    for bogus in (1, 'true', {'x': 1}, [True]):
        state = {'owner_unlimited_attempts': bogus}
        for attempt in range(7):
            bind(state, attempt)
        assert runtime.retry_exhausted(state) is True


def test_empty_agent_streak_backs_off_only_in_unlimited_mode_and_resets():
    empty = 'builder: the agent exited without a valid report.json'
    plain = {}
    assert runtime.agent_failure_streak(plain, empty) == 0 and 'empty_agent_streak' not in plain
    state = {'owner_unlimited_attempts': True}
    waits = [runtime.backoff_seconds(runtime.agent_failure_streak(state, empty)) for _ in range(8)]
    assert waits == [0, 0, 60, 120, 240, 480, 900, 900]
    assert runtime.agent_failure_streak(state, 'review changes required: {...}') == 0
    assert 'empty_agent_streak' not in state
    runtime.agent_failure_streak(state, 'reviewer: the agent exited without a valid review.json')
    assert state['empty_agent_streak'] == 1
    state['model_unavailable'] = {'since': 1}
    runtime.clear_agent_failures(state)
    assert 'empty_agent_streak' not in state and 'model_unavailable' not in state


def test_blocked_builder_report_is_retried_a_bounded_number_of_times():
    assert runtime.blocked_report_is_retryable({}) is False
    state = {'owner_unlimited_attempts': True}
    assert [runtime.blocked_report_is_retryable(state) for _ in range(4)] == [True, True, False, False]
    runtime.clear_blocked_reports(state)
    assert runtime.blocked_report_is_retryable(state) is True
