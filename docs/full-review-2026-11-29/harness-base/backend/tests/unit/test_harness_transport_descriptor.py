"""C1: the server-issued transport descriptor, the client's comparison with the owner profile, and wire parity.

No database: the descriptor is built by the production `workspace_revisions._descriptor` from a node row and checked
by the production client resolver (`harness.sync_transport.resolve_transport_descriptor`).
"""

from __future__ import annotations

import base64
import hashlib
import uuid
from types import SimpleNamespace

import pytest
from harness.owner_client import OwnerClientError, _upload_status
from harness.profile import ProfileError, ServerProfile
from harness.sync_preview import EXCLUDES, OfflinePreview
from harness.sync_transport import (
    TransportError,
    build_rsync_upload_argv,
    resolve_transport_descriptor,
)

from dontdo.guards import harness_workspace as guard
from dontdo.guards.base import GuardViolation
from swarmdeck.services import workspace_revisions
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.harness_workspace import TransportDescriptor, UploadStatus

OWNER = uuid.UUID(int=8601)
NODE = uuid.UUID(int=8602)
STAGING = "stg-" + "c" * 32
FP = "SHA256:" + base64.b64encode(hashlib.sha256(b"c1-node").digest()).decode().rstrip("=")


def node_row(**override):
    row = dict(node_id=NODE, host="node-1.example.com", ssh_user="worker", ssh_port=2222, ssh_fingerprint=FP)
    row.update(override)
    return SimpleNamespace(**row)


def issued(**node_override) -> dict:
    locator = f"{OWNER}/{NODE}/{STAGING}"
    return workspace_revisions._descriptor(
        node_row(**node_override), owner_id=OWNER, staging_id=STAGING, locator=locator).model_dump(mode="json")


def profile(**override) -> ServerProfile:
    values = dict(owner_id="owner-1", server_id="label-1", host="node-1.example.com", user="worker",
                  workspace="/srv/ws", fingerprint=FP, key_ref="k", port=2222)
    node_id = override.pop("node_id", str(NODE))
    values.update(override)
    base = ServerProfile(**values)
    return base if node_id is None else base.with_node_id(node_id)


def test_client_accepts_exactly_what_the_server_issues():
    descriptor = issued()
    assert set(descriptor) == set(TransportDescriptor.model_fields)
    target = resolve_transport_descriptor(profile(), descriptor)
    assert target.destination == f"worker@node-1.example.com:/srv/ws/staging/{OWNER}/{NODE}/{STAGING}/"
    assert target.staging_id == STAGING and target.credential_resolver == "roy-node-ssh-v1"
    guard.check_transport_descriptor(descriptor)  # the server-side guard agrees with what the client accepts


@pytest.mark.parametrize("override", [
    dict(host="node-2.example.com"), dict(port=2223), dict(user="other"), dict(fingerprint="SHA256:" + "Z" * 43),
    dict(node_id=str(uuid.UUID(int=1))), dict(version=2),
    dict(staging_locator=f"{OWNER}/{uuid.UUID(int=1)}/{STAGING}"),
    dict(staging_locator=f"{OWNER}/{NODE}/stg-" + "d" * 32), dict(staging_id="stg-" + "d" * 32),
    dict(credential_resolver="/etc/ssh/key"),
])
def test_any_drift_from_the_owner_profile_is_refused(override):
    descriptor = {**issued(), **override}
    with pytest.raises(TransportError):
        resolve_transport_descriptor(profile(), descriptor)


def test_profile_node_mapping_is_explicit_and_validated():
    assert profile().require_node_id() == str(NODE)
    with pytest.raises(ProfileError):
        profile(node_id=None).require_node_id()
    for bad in (str(NODE).upper(), "label-1", NODE.hex, "x" * 36, 5):
        with pytest.raises(ProfileError):
            profile(node_id=bad)
    with pytest.raises(TransportError):
        resolve_transport_descriptor(profile(node_id=None), issued())
    # the local label is never silently used as the node id
    assert profile().server_id != profile().node_id


@pytest.mark.parametrize("node", [dict(ssh_fingerprint=None), dict(ssh_fingerprint=""), dict(host=""), dict(host=None),
                                  dict(ssh_user=None)])
def test_server_refuses_to_issue_a_descriptor_for_an_unpinned_node(node):
    with pytest.raises(SwarmError) as caught:
        issued(**node)
    assert caught.value.code is ErrorCode.state_conflict


def test_descriptor_never_carries_secret_material():
    descriptor = issued()
    assert not any(token in " ".join(map(str, descriptor.values())).lower() for token in ("private", "begin", "password"))
    assert descriptor["credential_resolver"] == "roy-node-ssh-v1"
    with pytest.raises(GuardViolation):
        guard.check_transport_descriptor({**descriptor, "private_key": "x"})


def test_upload_argv_never_skips_existing_files_and_mirrors_only_the_own_staging():
    preview = OfflinePreview("/tmp/snap", "worker@h:/srv/ws/staging/a/b/c/", ("a",), 0, (), ())
    for dry in (True, False):
        for mirror in (True, False):
            argv = build_rsync_upload_argv(preview, ("ssh",), dry_run=dry, mirror=mirror)
            assert "--ignore-existing" not in argv and "--checksum" in argv and "--perms" in argv
            assert ("--delete" in argv) is mirror and ("--files-from=-" in argv) is not mirror
            assert argv[-1] == preview.destination and argv[-2] == "/tmp/snap/"
    assert not any(a.startswith(("--remove-source", "--copy-links", "--delete-excluded")) for a in argv)


def test_client_exclusions_are_not_wider_than_the_server_denylist():
    assert set(EXCLUDES) <= set(guard.DENIED_COMPONENT_PATTERNS)


def test_client_status_parser_matches_the_server_status_dto():
    status = UploadStatus(
        upload_id=str(uuid.UUID(int=9)), revision="3", server_id=str(NODE), state="active", staging_id=STAGING,
        manifest_sha256="a" * 64, verified_manifest_sha256="a" * 64, files_count=2, total_bytes=5,
        workspace_revision="rev-x", error_code=None)
    parsed = _upload_status(status.model_dump(mode="json"))
    assert parsed.state == "active" and parsed.revision == "3" and parsed.workspace_revision == "rev-x"
    broken = status.model_dump(mode="json")
    for key, value in (("state", "done"), ("revision", "x"), ("files_count", True), ("upload_id", "n/a"),
                       ("workspace_revision", 5)):
        with pytest.raises(OwnerClientError):
            _upload_status({**broken, key: value})
    with pytest.raises(OwnerClientError):
        _upload_status({k: v for k, v in broken.items() if k != "error_code"})
