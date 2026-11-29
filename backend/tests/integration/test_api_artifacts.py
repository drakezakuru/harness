"""Минимальные C17 HTTP-маршруты: metadata, safe download и отдельный file body limit."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.services.artifacts import ArtifactStorage, put_artifact
from swarmdeck.services.files import register_file
from swarmdeck.wire.errors import ErrorCode

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=801)
ROOT_ID = uuid.UUID(int=802)


@pytest.fixture
async def client(sessionmaker, tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "notes.md").write_text("first\n", encoding="utf-8")
    storage = ArtifactStorage(tmp_path / "artifact-store")
    app = create_app(
        sessionmaker,
        FixedOwnerAuthenticator(OWNER),
        artifact_storage=storage,
        protected_roots={ROOT_ID: root},
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http, storage, root, app


async def test_artifact_metadata_and_content_are_scoped_and_safely_downloaded(
    sessionmaker, client, recorded_events
):
    http, _storage, _root, app = client
    async with sessionmaker() as session:
        artifact = await put_artifact(
            session,
            app.state.artifact_storage,
            owner_id=OWNER,
            created_by=OWNER,
            content=b"report",
            mime_type="text/html",
            classification="owner_private",
        )
        await session.commit()

    metadata = await http.get(f"/api/artifacts/{artifact.artifact_id}")
    assert metadata.status_code == 200
    assert metadata.json()["schema_version"] == "0.2"
    assert metadata.json()["data"]["content_digest"] == artifact.content_digest
    assert "storage_key" not in metadata.json()["data"]

    content = await http.get(f"/api/artifacts/{artifact.artifact_id}/content")
    assert content.status_code == 200
    assert content.content == b"report"
    assert content.headers["content-disposition"].startswith("attachment;")
    assert content.headers["x-content-type-options"] == "nosniff"
    assert content.headers["content-type"] == "text/plain; charset=utf-8"
    assert content.headers["cache-control"] == "no-store"

    foreign = create_app(
        sessionmaker,
        FixedOwnerAuthenticator(uuid.UUID(int=803)),
        artifact_storage=app.state.artifact_storage,
        protected_roots=app.state.protected_roots,
    )
    other = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=foreign), base_url="http://test"
    )
    try:
        response = await other.get(f"/api/artifacts/{artifact.artifact_id}")
        missing = await other.get(f"/api/artifacts/{uuid.UUID(int=804)}")
    finally:
        await other.aclose()
    assert response.status_code == missing.status_code == 404
    assert response.json()["error"]["code"] == missing.json()["error"]["code"] == ErrorCode.not_found


async def test_task_files_list_shows_only_this_owners_non_secret_files_of_that_task(sessionmaker, client, recorded_events):
    http, _storage, _root, app = client
    task_id = uuid.uuid4()
    made = {}
    for name, classification, task in (
        ("mine", "owner_private", task_id), ("second", "owner_private", task_id), ("secret", "secret", task_id), ("other-task", "owner_private", uuid.uuid4()),
    ):
        async with sessionmaker() as session:
            made[name] = await put_artifact(
                session, app.state.artifact_storage, owner_id=OWNER, created_by=OWNER, content=name.encode(), mime_type="text/plain",
                classification=classification, task_id=task,
            )
            await session.commit()
    listing = (await http.get(f"/api/tasks/{task_id}/artifacts")).json()["items"]
    assert {i["artifact_id"] for i in listing} == {made["mine"].artifact_id, made["second"].artifact_id}
    assert all("storage_key" not in i for i in listing)

    foreign = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.UUID(int=805)), artifact_storage=app.state.artifact_storage)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=foreign), base_url="http://test") as other:
        assert (await other.get(f"/api/tasks/{task_id}/artifacts")).json()["items"] == []


async def test_file_put_uses_separate_body_limit_and_cas_headers(
    sessionmaker, client, recorded_events
):
    http, storage, root, app = client
    async with sessionmaker() as session:
        metadata = await register_file(
            session,
            storage,
            app.state.protected_roots,
            owner_id=OWNER,
            root_id=ROOT_ID,
            relative_name="notes.md",
        )
        await session.commit()

    read = await http.get(f"/api/files/{metadata.file_id}")
    assert read.status_code == 200
    assert read.json()["data"]["revision"] == "1"

    headers = {
        "content-type": "text/plain; charset=utf-8",
        "x-expected-revision": "1",
        "if-match": metadata.content_digest,
    }
    saved = await http.put(f"/api/files/{metadata.file_id}", headers=headers, content="second\n")
    assert saved.status_code == 200
    assert saved.json()["data"]["revision"] == "2"
    assert (root / "notes.md").read_text(encoding="utf-8") == "second\n"

    downloaded = await http.get(f"/api/files/{metadata.file_id}/content")
    assert downloaded.content == b"second\n"
    assert downloaded.headers["content-disposition"].startswith("attachment;")
    assert downloaded.headers["x-content-type-options"] == "nosniff"

    stale = await http.put(f"/api/files/{metadata.file_id}", headers=headers, content="lost\n")
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == ErrorCode.stale_revision

    too_large = await http.put(
        f"/api/files/{metadata.file_id}",
        headers={**headers, "x-expected-revision": "2"},
        content=b"x" * (3 * 1024 * 1024 + 1),
    )
    assert too_large.status_code == 413
    assert (root / "notes.md").read_text(encoding="utf-8") == "second\n"


async def test_owner_file_list_is_paged_newest_first_scoped_and_hides_secrets(sessionmaker, client):
    http, _storage, _root, app = client
    created = []
    async with sessionmaker() as session:
        for index in range(5):
            created.append(
                await put_artifact(
                    session, app.state.artifact_storage, owner_id=OWNER, created_by=OWNER,
                    content=f"file {index}".encode(), mime_type="text/plain", classification="owner_private",
                )
            )
            await session.commit()
        await put_artifact(
            session, app.state.artifact_storage, owner_id=OWNER, created_by=OWNER, content=b"hidden",
            mime_type="text/plain", classification="secret",
        )
        await session.commit()
        await put_artifact(
            session, app.state.artifact_storage, owner_id=uuid.UUID(int=809), created_by=OWNER, content=b"foreign",
            mime_type="text/plain", classification="owner_private",
        )
        await session.commit()

    first = (await http.get("/api/artifacts", params={"limit": 2})).json()
    second = (await http.get("/api/artifacts", params={"limit": 2, "before": first["next_cursor"]})).json()
    third = (await http.get("/api/artifacts", params={"limit": 2, "before": second["next_cursor"]})).json()
    seen = [item["artifact_id"] for page in (first, second, third) for item in page["items"]]
    assert seen == [item.artifact_id for item in reversed(created)]
    assert third["next_cursor"] is None and first["next_cursor"] and "task_id" in first["items"][0]
    assert len(set(seen)) == 5


async def test_owner_file_list_rejects_bad_cursors_and_limits(client):
    http, _storage, _root, _app = client
    for params in ({"before": "!!!"}, {"before": "bm9wZQ"}, {"limit": 0}, {"limit": 101}):
        response = await http.get("/api/artifacts", params=params)
        assert response.status_code == 422, params
    assert (await http.get("/api/artifacts")).json()["items"] == []
