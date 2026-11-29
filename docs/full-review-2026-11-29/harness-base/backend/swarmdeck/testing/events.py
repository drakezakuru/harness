"""Плагин pytest: фикстура `recorded_events` подменяет `events.emit` записывающей заглушкой."""

from __future__ import annotations

import uuid

import pytest

from swarmdeck.services import events


@pytest.fixture
def recorded_events(monkeypatch: pytest.MonkeyPatch) -> list[events.DomainEvent]:
    captured: list[events.DomainEvent] = []

    async def _record(_session, event: events.DomainEvent) -> uuid.UUID:
        captured.append(event)
        return uuid.uuid4()

    monkeypatch.setattr(events, "emit", _record)
    return captured
