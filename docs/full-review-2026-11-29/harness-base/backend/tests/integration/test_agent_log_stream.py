"""SSE-лог агента (a14-paths): границы хвоста, редактирование секретов, скорость первого кадра."""

from __future__ import annotations

import time

import pytest

from swarmdeck.api.routes import agent_registry_log_stream
from swarmdeck.services.agent_log_stream import read_snapshot, safe_log_path, stream_log
from swarmdeck.wire.errors import SwarmError


def test_log_stream_route_is_registered():
    paths = {getattr(route, "path", None) for route in agent_registry_log_stream.router.routes}
    assert "/api/agent-registry/{agent_id}/log/stream" in paths


async def test_log_stream_sends_snapshot_and_new_lines_within_two_seconds(tmp_path):
    log = tmp_path / "agent.log"
    log.write_text("старая строка\n", encoding="utf-8")
    started = time.monotonic()
    stream = stream_log(log, agent_id="a", poll_seconds=0.05)
    try:
        snapshot = await anext(stream)
        assert snapshot.startswith("event: snapshot\n")
        assert "старая строка" in snapshot
        assert time.monotonic() - started < 1.0

        with log.open("a", encoding="utf-8") as fh:
            fh.write("новая строка\n")
        update = await anext(stream)
        assert update.startswith("event: log\n")
        assert "новая строка" in update
        assert time.monotonic() - started < 2.0
    finally:
        await stream.aclose()


async def test_log_stream_tail_is_bounded_and_never_dumps_the_whole_file(tmp_path):
    log = tmp_path / "agent.log"
    with log.open("w", encoding="utf-8") as fh:
        for index in range(3000):
            fh.write(f"строка журнала номер {index:05d} с длинным хвостом\n")
    snapshot = read_snapshot(log, max_lines=50)
    assert snapshot["truncated"] is True
    assert len(snapshot["lines"]) == 50
    assert snapshot["lines"][-1].startswith("строка журнала номер 02999")


async def test_log_stream_redacts_secrets(tmp_path):
    log = tmp_path / "agent.log"
    secret = "sk-" + "z" * 30
    log.write_text(f"до {secret} после\n", encoding="utf-8")
    stream = stream_log(log, agent_id="a", poll_seconds=0.05)
    try:
        frame = await anext(stream)
    finally:
        await stream.aclose()
    assert secret not in frame
    assert "redacted" in frame


async def test_log_stream_missing_file_is_explicit(tmp_path):
    stream = stream_log(tmp_path / "nope.log", agent_id="a", poll_seconds=0.05)
    try:
        frame = await anext(stream)
    finally:
        await stream.aclose()
    assert frame.startswith("event: snapshot\n")
    assert '"missing": true' in frame

def test_safe_log_path_rejects_symlink_escape_from_allowed_root(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    secret = tmp_path / "outside.env"
    secret.write_text("SECRET=1\n", encoding="utf-8")
    link = root / "agent.log"
    link.symlink_to(secret)
    with pytest.raises(SwarmError) as caught:
        safe_log_path(link, roots=(str(root) + "/",))
    assert caught.value.code is not None


def test_safe_log_path_rejects_protected_file_inside_root(tmp_path):
    root = tmp_path / "work"
    protected = root / "dontdo"
    protected.mkdir(parents=True)
    log = protected / "agent.log"
    log.write_text("x\n", encoding="utf-8")
    with pytest.raises(SwarmError):
        safe_log_path(log, roots=(str(root) + "/",))


def test_safe_log_path_accepts_regular_log_inside_root(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    log = root / "agent.log"
    log.write_text("ok\n", encoding="utf-8")
    assert safe_log_path(log, roots=(str(root) + "/",)) == str(log)
