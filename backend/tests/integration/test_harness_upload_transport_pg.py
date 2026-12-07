"""C1 transport on real PostgreSQL: the production owner client drives the production app end to end.

Real here: `HttpSwarmdeckClient` (cookie jar, CSRF, no POST retry), the FastAPI app (auth, C0 receipts, routes),
PostgreSQL under the runtime role, `WorkspaceStore` (verify reads real bytes, activate publishes), `rsync`
(real binary; local destination because ssh is covered by the harness loopback test) and the `harness.upload_client`
orchestration. The only seam is the last socket hop of the HTTPS client, which is bridged to the ASGI app in
process; a "lost response" is injected there AFTER the server committed (named in each test).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import os
import subprocess
import urllib.error
import urllib.request
import uuid
from email.message import Message
from pathlib import Path
from urllib.response import addinfourl

import httpx
import pytest
from sqwidix.config import Config, SessionConfig, WorkspaceConfig
from sqwidix.owner_client import HttpSwarmdeckClient
from sqwidix.profile import ServerProfile
from sqwidix.upload_client import UploadError, run_upload
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.harness_workspace import HarnessUploadOperation, HarnessWorkspaceRevision
from swarmdeck.core.models.roy_control import RoyNode
from swarmdeck.services.harness_workspace_store import WorkspaceStore
from swarmdeck.services.owner_sessions import OwnerSessions

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=8501)
PASSWORD = "synthetic" + "-c1-transport-" + "phrase"
HOST_BLOB = b"synthetic-c1-host-key-blob"
HOST_LINE = "203.0.113.10 ssh-ed25519 " + base64.b64encode(HOST_BLOB).decode()
HOST_FP = "SHA256:" + base64.b64encode(hashlib.sha256(HOST_BLOB).digest()).decode().rstrip("=")
FILES = {"src/main.py": (b"print('c1')\n", 0o644), "run.sh": (b"#!/bin/sh\n", 0o755), "docs/readme": (b"hi", 0o600)}


class Bridge(urllib.request.BaseHandler):
    """Last hop of the production HTTPS client -> the real ASGI app. Optionally drops a response after commit."""

    handler_order = 100

    def __init__(self, app_client: httpx.AsyncClient, loop: asyncio.AbstractEventLoop) -> None:
        self.app_client, self.loop = app_client, loop
        self.drop_after: dict[str, int] = {}  # path suffix -> responses to lose after the server answered
        self.seen: list[tuple[str, str]] = []

    def https_open(self, request):
        path = request.selector
        headers = {k: v for k, v in request.header_items()}
        future = asyncio.run_coroutine_threadsafe(
            self.app_client.request(request.get_method(), path, content=request.data, headers=headers), self.loop)
        response = future.result(60)
        self.seen.append((request.get_method(), path))
        for suffix, left in list(self.drop_after.items()):
            if path.endswith(suffix) and request.get_method() == "POST" and left > 0:
                self.drop_after[suffix] = left - 1
                raise urllib.error.URLError("synthetic: response lost after the server committed")
        message = Message()
        for key, value in response.headers.multi_items():
            message.add_header(key, value)
        out = addinfourl(io.BytesIO(response.content), message, request.full_url, response.status_code)
        out.msg = "bridge"
        return out


@pytest.fixture
async def owner_sessions(sessionmaker):
    sessions = OwnerSessions(sessionmaker, owner_id=OWNER, csrf_key=b"c" * 32)
    async with transaction(sessionmaker) as session:
        await sessions.set_password(session, PASSWORD)
    return sessions


@pytest.fixture
def store(tmp_path):
    return WorkspaceStore(tmp_path / "ws")


@pytest.fixture
async def app_client(sessionmaker, owner_sessions, store):
    app = create_app(sessionmaker, CookieSessionAuthenticator(owner_sessions), owner_sessions=owner_sessions,
                     feed_signing_key=b"f" * 32)
    app.state.harness_workspace_store = store
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("203.0.113.84", 1)),
                                 base_url="https://owner.invalid") as client:
        yield client


@pytest.fixture
async def node_id(owner_sessionmaker):
    node = uuid.uuid4()
    async with transaction(owner_sessionmaker) as session:
        session.add(RoyNode(node_id=node, name="c1-own", owner_id=OWNER, host="203.0.113.10",
                            api_base="http://127.0.0.1:8000", roles=["swarmdeck"], max_agents=2,
                            token_hash="synthetic-node-hash", ssh_port=2222, ssh_user="worker",
                            ssh_fingerprint=HOST_FP, enabled=True))
    return node


@pytest.fixture
async def owner(app_client):
    loop = asyncio.get_running_loop()
    client = HttpSwarmdeckClient("https://owner.invalid")
    bridge = Bridge(app_client, loop)
    client._opener.add_handler(bridge)
    await asyncio.to_thread(client.login, PASSWORD)
    return client, bridge


def make_cfg(tmp_path: Path, store: WorkspaceStore, node, *, fingerprint=HOST_FP, name="work"):
    work = tmp_path / name
    work.mkdir(exist_ok=True)
    for rel, (data, mode) in FILES.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.chmod(path, mode)
    profile = ServerProfile(owner_id="owner-c1", server_id="local-label", host="203.0.113.10", user="worker",
                            workspace=str(store.root), fingerprint=fingerprint, key_ref="c1-key",
                            port=2222).with_node_id(str(node))
    key = tmp_path / "id_synthetic"
    key.write_text("synthetic\n")
    os.chmod(key, 0o600)
    return Config(server=profile, workspace=WorkspaceConfig(str(work)),
                  session=SessionConfig(str(tmp_path / "sessions"))), work, key


def local_rsync(partial: set[str] | None = None, log: list | None = None):
    """Real rsync to the server staging directory; ssh is replaced by a local path (loopback test covers ssh)."""

    def run(argv, **kw):
        argv = [a for a in argv if not a.startswith("--rsh=")]
        dest = argv[-1].split(":", 1)[1]
        argv[-1] = dest
        if log is not None:
            log.append(dest)
        if partial is not None and not partial:
            partial.add("done")
            # exit code 0 with an INCOMPLETE tree: exactly what rsync exit 0 cannot rule out
            src = argv[-2]
            os.makedirs(dest, exist_ok=True)
            first = sorted(p for p in Path(src).rglob("*") if p.is_file())[0]
            target = Path(dest) / first.relative_to(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(first.read_bytes())
            os.chmod(target, first.stat().st_mode & 0o777)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)

    return run


async def upload(owner_pair, cfg, key, runner, **kw):
    client, _ = owner_pair
    return await asyncio.to_thread(
        run_upload, cfg, client, owner_id="owner-c1", staging_label="lbl", key_resolver=lambda ref: key,
        known_hosts_lines=[HOST_LINE], runner=runner, sleep=lambda s: None, **kw)


async def all_rows(sessionmaker, model):
    async with transaction(sessionmaker) as session:
        return (await session.scalars(select(model))).all()


async def test_end_to_end_register_rsync_verify_activate_on_real_registry(owner, node_id, store, sessionmaker, tmp_path):
    cfg, work, key = make_cfg(tmp_path, store, node_id)
    dests: list = []
    out = await upload(owner, cfg, key, local_rsync(log=dests))
    assert out.active and out.state == "active" and out.workspace_revision.startswith("rev-")
    row = (await all_rows(sessionmaker, HarnessUploadOperation))[0]
    assert str(row.upload_id) == out.upload_id and row.state == "active" and row.node_id == node_id
    assert row.verified_manifest_sha256 == row.manifest_sha256 == out.manifest_sha256  # server-computed
    assert dests == [str(store.root / "staging" / str(OWNER) / str(node_id) / row.staging_id) + "/"]
    published = store.published_path(out.workspace_revision)
    for rel, (data, _mode) in FILES.items():
        assert (published / rel).read_bytes() == data
    revisions = await all_rows(sessionmaker, HarnessWorkspaceRevision)
    assert [r.revision_ref for r in revisions] == [out.workspace_revision]


async def test_exit_zero_with_partial_tree_is_not_verified_then_repeat_heals(owner, node_id, store, sessionmaker, tmp_path):
    cfg, work, key = make_cfg(tmp_path, store, node_id)
    seen_states: list = []
    client, bridge = owner
    original = client.verify_upload

    def spy(upload_id, command_id, expected):
        status = original(upload_id, command_id, expected)
        seen_states.append((status.state, status.error_code))
        return status

    client.verify_upload = spy
    out = await upload(owner, cfg, key, local_rsync(partial=set()))
    assert seen_states[0] == ("staging", "verify_missing_file")  # rsync said 0; the SERVER said missing
    assert seen_states[1][0] == "verified"
    assert out.active and len(await all_rows(sessionmaker, HarnessUploadOperation)) == 1


async def test_lost_register_response_after_commit_replays_same_command_one_row(owner, node_id, store, sessionmaker, tmp_path):
    cfg, work, key = make_cfg(tmp_path, store, node_id)
    client, bridge = owner
    bridge.drop_after["/api/harness/uploads"] = 1  # server committed; the client never saw the answer
    out = await upload(owner, cfg, key, local_rsync())
    assert out.active
    assert len(await all_rows(sessionmaker, HarnessUploadOperation)) == 1
    posts = [p for m, p in bridge.seen if m == "POST" and p == "/api/harness/uploads"]
    assert len(posts) == 2


async def test_lost_verify_and_activate_responses_are_resolved_by_status(owner, node_id, store, sessionmaker, tmp_path):
    cfg, work, key = make_cfg(tmp_path, store, node_id)
    client, bridge = owner
    bridge.drop_after["/verify"] = 1
    bridge.drop_after["/activate"] = 1
    out = await upload(owner, cfg, key, local_rsync())
    assert out.active
    assert sum(1 for m, p in bridge.seen if p.endswith("/verify")) == 1
    assert sum(1 for m, p in bridge.seen if p.endswith("/activate")) == 1
    assert len(await all_rows(sessionmaker, HarnessWorkspaceRevision)) == 1


async def test_staging_mutated_after_verify_cannot_change_published_bytes(owner, node_id, store, sessionmaker, tmp_path):
    cfg, work, key = make_cfg(tmp_path, store, node_id)
    client, _ = owner
    original = client.activate_upload

    def tamper_then_activate(upload_id, command_id, expected):
        row = next(iter(store.root.glob("staging/*/*/*")))
        os.chmod(row / "src" / "main.py", 0o644)
        (row / "src" / "main.py").write_bytes(b"print('TAMPERED')\n")
        return original(upload_id, command_id, expected)

    client.activate_upload = tamper_then_activate
    out = await upload(owner, cfg, key, local_rsync())
    assert out.active
    assert (store.published_path(out.workspace_revision) / "src" / "main.py").read_bytes() == FILES["src/main.py"][0]


async def test_node_fingerprint_not_matching_owner_profile_is_refused_before_any_byte_moves(owner, node_id, store, tmp_path):
    other = "SHA256:" + base64.b64encode(hashlib.sha256(b"other").digest()).decode().rstrip("=")
    cfg, work, key = make_cfg(tmp_path, store, node_id, fingerprint=other)
    dests: list = []
    with pytest.raises(UploadError, match="does not match"):
        await upload(owner, cfg, key, local_rsync(log=dests))
    assert dests == []
    assert not (store.root / "staging").exists() or not any((store.root / "staging").rglob("*"))


async def test_two_concurrent_uploads_get_distinct_servers_stagings(owner, node_id, store, sessionmaker, tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    cfg_a, _, key_a = make_cfg(tmp_path / "a", store, node_id)
    cfg_b, work_b, key_b = make_cfg(tmp_path / "b", store, node_id)
    (work_b / "extra.txt").write_bytes(b"only in b")
    first, second = await asyncio.gather(upload(owner, cfg_a, key_a, local_rsync()),
                                         upload(owner, cfg_b, key_b, local_rsync()))
    assert first.active and second.active and first.staging_id != second.staging_id
    assert first.upload_id != second.upload_id and first.manifest_sha256 != second.manifest_sha256
    assert (store.published_path(second.workspace_revision) / "extra.txt").read_bytes() == b"only in b"
    assert not (store.published_path(first.workspace_revision) / "extra.txt").exists()
    assert (await all_rows(sessionmaker, HarnessUploadOperation)).__len__() == 2
