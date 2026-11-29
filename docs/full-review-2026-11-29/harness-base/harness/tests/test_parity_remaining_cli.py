"""Remaining actions through the real CLI/client; the wire probe is synthetic, PG proves effects."""
import json

import pytest

from harness.parity_client import BY_ID, ParityError, build_request
from test_parity_core_cli import ParityServer, run
from test_cli_server_wiring import write_cfg

POST = "00000000-0000-0000-0000-000000000901"
CASES = [
    ("system.get", {}),
    ("system.stop", {}),
    ("system.resume", {"barrier_id": POST}),
    ("system.restore_resume", {"restore_id": POST}),
    ("features.get", {}),
    ("features.set", {"disabled": ["browser"]}),
    ("posts.list", {"status": "draft"}),
    ("posts.get", {"post_id": POST}),
    ("posts.validate", {"html": "<b>text</b>", "caption": True}),
    ("posts.create", {"html": "<b>text</b>"}),
    ("posts.edit", {"post_id": POST, "html": "<i>edited</i>"}),
    ("posts.approve", {"post_id": POST}),
    ("posts.reject", {"post_id": POST, "reason": "review"}),
    ("notifications.get", {}),
    ("notifications.set", {"quiet_start_utc_minute": None, "quiet_end_utc_minute": None,
                           "owner_utc_offset_minutes": -60, "digest_enabled": False}),
]


@pytest.mark.parametrize("action,params", CASES)
def test_remaining_actions_use_exact_wire_and_guards(tmp_path, action, params):
    cfg, _, _ = write_cfg(tmp_path)
    srv = ParityServer()
    srv.wire_probe = True
    row = BY_ID[action]
    argv = ["run", action, "--params-json", json.dumps(params), "--json"]
    if row.rev == "required":
        assert run((cfg, srv), [*argv, "--yes"])[0] == 2
        argv += ["--revision", "5"]
    if row.confirm:
        assert run((cfg, srv), argv)[0] == 2
        assert not [c for c in srv.calls if not c[1].startswith("/api/auth")]
        argv += ["--yes"]
    if row.style == "command":
        argv += ["--command-id", POST]
    code, out, err = run((cfg, srv), argv)
    assert code == 0, err
    req = build_request(action, params, revision="5" if row.rev == "required" else None, confirmed=True,
                        command_id=POST if row.style == "command" else None)
    assert [c for c in srv.calls if not c[1].startswith("/api/auth")] == [(req.method, req.path, req.body or {})]
    result = json.loads(out)
    assert result["action"] == action
    assert ("command_id" in result) == (row.style == "command")
    if row.style == "plain_revision":
        assert req.body["expected_revision"] == 5
        assert type(req.body["expected_revision"]) is int


@pytest.mark.parametrize("action,key,path", [
    ("system.resume", "barrier_id", "/api/system/resume"),
    ("system.restore_resume", "restore_id", "/api/system/restore/resume"),
])
def test_resume_actions_have_distinct_exact_wire_and_uuid_guards(tmp_path, action, key, path):
    req = build_request(action, {key: POST}, revision="5", confirmed=True, command_id=POST)
    assert (req.method, req.path) == ("POST", path)
    assert req.body == {"schema_version": "0.2", "command_id": POST, "expected_revision": "5", "payload": {key: POST}}
    cfg, _, _ = write_cfg(tmp_path)
    srv = ParityServer()
    for params in ({}, {key: "not-a-uuid"}, {key: None}, {key: POST, "participant": "forged"},
                   {"restore_id" if key == "barrier_id" else "barrier_id": POST}):
        code, _, _ = run((cfg, srv), ["run", action, "--params-json", json.dumps(params), "--revision", "5", "--yes", "--json"])
        assert code == 2
    assert not [c for c in srv.calls if not c[1].startswith("/api/auth")]


def test_features_set_sends_the_disabled_list_in_the_wire_envelope():
    req = build_request("features.set", {"disabled": ["browser", "search"]}, revision="3", confirmed=True, command_id=POST)
    assert (req.method, req.path) == ("PATCH", "/api/settings/features")
    assert req.body == {"schema_version": "0.2", "command_id": POST, "expected_revision": "3",
                        "payload": {"disabled": ["browser", "search"]}}
    for bad in ({"disabled": "browser"}, {"disabled": 5}, {}, {"unknown": 1}):
        with pytest.raises(ParityError):
            build_request("features.set", bad, revision="3", confirmed=True)


@pytest.mark.parametrize("revision", ["0", "-1", "1.5", "x"])
def test_post_cas_requires_positive_integer_revision(revision):
    with pytest.raises(ParityError, match="revision"):
        build_request("posts.approve", {"post_id": POST}, revision=revision, confirmed=True)


def test_plain_posts_cannot_claim_command_replay():
    for action, params in CASES:
        if BY_ID[action].style == "command":
            continue
        with pytest.raises(ParityError, match="command_id"):
            build_request(action, params, revision="1" if BY_ID[action].rev == "required" else None,
                          confirmed=True, command_id=POST)


@pytest.mark.parametrize("params", [
    {"quiet_start_utc_minute": None, "quiet_end_utc_minute": 30},
    {"quiet_start_utc_minute": 1440, "quiet_end_utc_minute": 30},
    {"owner_utc_offset_minutes": -721}, {"digest_enabled": "yes"},
])
def test_notifications_invalid_values_are_rejected_before_transport(params):
    given = dict(CASES[-1][1], **params)
    with pytest.raises(ParityError):
        build_request("notifications.set", given, revision="1", confirmed=True)


@pytest.mark.parametrize("action", ["posts.create", "posts.edit"])
def test_post_title_can_be_empty_without_relaxing_other_text(action):
    params = {"html": "<b>draft</b>", "title": ""}
    revision = "1" if action == "posts.edit" else None
    if revision:
        params["post_id"] = POST
    req = build_request(action, params, revision=revision, confirmed=True)
    assert req.body["title"] == ""
    assert next(p for p in BY_ID[action].describe()["params"] if p["name"] == "title")["allow_empty"] is True
    for html in ("", "   ", "bad\0text"):
        with pytest.raises(ParityError, match="html"):
            build_request(action, {**params, "html": html}, revision=revision, confirmed=True)
    for title in ("x" * 201, "bad\0title"):
        with pytest.raises(ParityError, match="title"):
            build_request(action, {**params, "title": title}, revision=revision, confirmed=True)
    with pytest.raises(ParityError, match="text"):
        build_request("chat.send", {"session_id": POST, "text": ""})
