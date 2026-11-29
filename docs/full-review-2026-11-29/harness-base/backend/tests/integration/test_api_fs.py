"""HTTP: просмотр папок VPS — только владелец, только чтение, секреты скрыты (PostgreSQL)."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator
from swarmdeck.services.fsview import FsRoot

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=101)


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a.txt").write_text("hello")
    (tmp_path / ".env").write_text("A=1")
    (tmp_path / "bin").write_bytes(b"\x00\x01")
    return tmp_path


def make_client(sessionmaker, tree, authenticator):
    app = create_app(sessionmaker, authenticator)
    app.state.fs_roots = [FsRoot("t", "Тест", str(tree)), FsRoot("gone", "Нет", str(tree / "missing"))]
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def client(sessionmaker, tree):
    async with make_client(sessionmaker, tree, FixedOwnerAuthenticator(OWNER)) as c:
        yield c


async def test_roots_list_and_read_flow(client):
    roots = (await client.get("/api/fs/roots")).json()["data"]["roots"]
    assert roots == [{"id": "t", "label": "Тест", "available": True}, {"id": "gone", "label": "Нет", "available": False}]
    listed = (await client.get("/api/fs/list", params={"root": "t"})).json()["data"]
    assert [(e["kind"], e["name"]) for e in listed["entries"]] == [("dir", "d"), ("file", "bin")]
    assert (await client.get("/api/fs/list", params={"root": "t", "path": "d"})).json()["data"]["entries"][0]["name"] == "a.txt"
    read = (await client.get("/api/fs/read", params={"root": "t", "path": "d/a.txt"})).json()["data"]
    assert read["text"] == "hello" and read["binary"] is False
    assert (await client.get("/api/fs/read", params={"root": "t", "path": "bin"})).json()["data"]["binary"] is True


async def test_download_headers(client):
    resp = await client.get("/api/fs/download", params={"root": "t", "path": "d/a.txt"})
    assert resp.status_code == 200 and resp.content == b"hello"
    assert resp.headers["content-type"] == "application/octet-stream"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-disposition"].startswith("attachment;")


async def test_refusals(client):
    for path in ("../x", "/etc/passwd", ".env"):
        for route in ("list", "read", "download"):
            resp = await client.get(f"/api/fs/{route}", params={"root": "t", "path": path})
            assert resp.status_code in (403, 422), (route, path, resp.status_code)
    assert (await client.get("/api/fs/list", params={"root": "nope"})).status_code == 404
    assert (await client.get("/api/fs/read", params={"root": "t", "path": "zzz"})).status_code == 404
    assert (await client.get("/api/fs/list", params={"root": "gone"})).status_code == 503
    assert (await client.post("/api/fs/list", params={"root": "t"})).status_code in (405, 422)


async def test_owner_only(sessionmaker, tree):
    async with make_client(sessionmaker, tree, DenyAllAuthenticator()) as c:
        for route in ("roots", "list?root=t", "read?root=t&path=d/a.txt", "download?root=t&path=d/a.txt"):
            assert (await c.get(f"/api/fs/{route}")).status_code in (401, 403)
