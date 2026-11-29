import uuid

import pytest
from pydantic import ValidationError

from swarmdeck.wire.c17_artifacts import (
    Artifact,
    ArtifactClassification,
    ArtifactState,
    FileMetadata,
    PinKind,
    RetentionPin,
)


def fixture_values():
    return {
        "artifact_id": str(uuid.UUID(int=1)),
        "revision": "1",
        "owner_id": str(uuid.UUID(int=2)),
        "task_id": None,
        "content_digest": "sha256:" + "0" * 64,
        "bytes": 0,
        "mime_type": "text/plain",
        "classification": "owner_private",
        "state": "available",
        "derived_from": None,
        "retention_pins": [{"kind": "favorite", "ref_id": str(uuid.UUID(int=3))}],
        "created_at": "2026-10-09T00:00:00.000000Z",
    }


def test_artifact_wire_fields_are_strict_and_omit_storage_key():
    dto = Artifact.model_validate(fixture_values())
    assert dto.classification is ArtifactClassification.owner_private
    assert dto.state is ArtifactState.available
    assert dto.retention_pins == [
        RetentionPin(kind=PinKind.favorite, ref_id=str(uuid.UUID(int=3)))
    ]
    with pytest.raises(ValidationError):
        Artifact.model_validate({**fixture_values(), "storage_key": "internal"})


@pytest.mark.parametrize(
    "changes",
    [
        {"classification": "unlisted"},
        {"state": "published"},
        {"content_digest": "sha256:not-a-digest"},
        {"bytes": "0"},
        {"retention_pins": [{"kind": "unknown", "ref_id": str(uuid.UUID(int=3))}]},
    ],
)
def test_invalid_artifact_values_are_rejected(changes):
    with pytest.raises(ValidationError):
        Artifact.model_validate({**fixture_values(), **changes})


def test_file_metadata_is_strict():
    values = {
        "file_id": str(uuid.UUID(int=1)),
        "root_id": str(uuid.UUID(int=4)),
        "revision": "1",
        "relative_name": "docs/readme.md",
        "content_digest": "sha256:" + "0" * 64,
        "bytes": 0,
        "classification": "model_safe",
        "allowed_actions": ["read", "write"],
    }
    assert FileMetadata.model_validate(values).allowed_actions == ["read", "write"]
    with pytest.raises(ValidationError):
        FileMetadata.model_validate({**values, "storage_key": "hidden"})
