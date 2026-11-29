import hashlib
import uuid

import pytest

from dontdo.guards import harness_workspace as guard
from dontdo.guards.base import GuardViolation

SHA = hashlib.sha256(b"x").hexdigest()
OWNER = str(uuid.UUID(int=1))
NODE = str(uuid.UUID(int=2))
STAGING = "stg-" + "a" * 32
FINGERPRINT = "SHA256:" + "A" * 43


def entry(path="src/a.py", size=1, mode=0o644):
    return {"path": path, "size": size, "sha256": SHA, "mode": mode}


def descriptor(**override):
    value = {
        "version": 1, "node_id": NODE, "host": "node-1.example.com", "user": "worker", "port": 2222,
        "fingerprint": FINGERPRINT, "staging_locator": f"{OWNER}/{NODE}/{STAGING}", "staging_id": STAGING,
        "credential_resolver": "roy-node-ssh-v1",
    }
    value.update(override)
    return value


def test_clean_manifest_is_accepted_and_totals_are_returned():
    assert guard.check_manifest_entries([entry(size=3), entry("b.txt", size=4)]) == (2, 7)


@pytest.mark.parametrize(
    "path",
    ["../x", "/abs", "a//b", ".env", "src/.git/config", "config/secrets.json", "id_rsa", "deploy/server.pem",
     "a/api_token.txt", "node_modules/x.js", "sessions/s.json", "app.log", "my.key", "x.env.local"],
)
def test_unsafe_or_secret_looking_names_reject_the_whole_manifest(path):
    with pytest.raises(GuardViolation):
        guard.check_manifest_entries([entry(), entry(path)])


@pytest.mark.parametrize("bad", [dict(size=-1), dict(size=True), dict(size=guard.MAX_FILE_BYTES + 1),
                                 dict(mode=0o4755), dict(mode=0o2755), dict(mode=0o1000), dict(mode=-1),
                                 dict(mode=True)])
def test_size_and_mode_limits(bad):
    with pytest.raises(GuardViolation):
        guard.check_manifest_entries([entry(**bad)])


def test_count_and_total_limits_reject_instead_of_truncating():
    with pytest.raises(GuardViolation):
        guard.check_manifest_entries([entry(f"f{i}") for i in range(guard.MAX_FILES + 1)])
    big = guard.MAX_TOTAL_BYTES // 2 + 1
    with pytest.raises(GuardViolation):
        guard.check_manifest_entries([entry("a", size=min(big, guard.MAX_FILE_BYTES)),
                                      entry("b", size=min(big, guard.MAX_FILE_BYTES))] * 20)


def test_declared_totals_and_digest_must_match():
    entries = [entry(size=3), entry("b.txt", size=4)]
    guard.check_manifest_totals(entries, files_count=2, total_bytes=7, manifest_sha256=SHA, computed_sha256=SHA)
    for kwargs in (dict(files_count=3), dict(total_bytes=8), dict(manifest_sha256="0" * 64),
                   dict(manifest_sha256=SHA.upper(), computed_sha256=SHA.upper())):
        args = dict(files_count=2, total_bytes=7, manifest_sha256=SHA, computed_sha256=SHA) | kwargs
        with pytest.raises(GuardViolation):
            guard.check_manifest_totals(entries, **args)


def test_staging_identifier_and_locator_shape():
    assert guard.check_staging_id(STAGING) == STAGING
    for bad in ("stg-short", "STG-" + "a" * 32, "stg-" + "g" * 32, "../" + STAGING, None):
        with pytest.raises(GuardViolation):
            guard.check_staging_id(bad)  # type: ignore[arg-type]
    good = f"{OWNER}/{NODE}/{STAGING}"
    assert guard.check_staging_locator(good, staging_id=STAGING) == good
    for bad in (f"{NODE}/{STAGING}", f"{OWNER}/{NODE}/{STAGING}/x", f"{OWNER}/../{STAGING}",
                f"{OWNER}/{NODE}/stg-" + "b" * 32, f"owner/{NODE}/{STAGING}", f"/{OWNER}/{NODE}/{STAGING}"):
        with pytest.raises(GuardViolation):
            guard.check_staging_locator(bad, staging_id=STAGING)


def test_descriptor_v1_accepts_a_pinned_target():
    guard.check_transport_descriptor(descriptor())
    guard.check_transport_descriptor(descriptor(host="203.0.113.10"))


@pytest.mark.parametrize(
    "override",
    [dict(version=2), dict(node_id="x"), dict(host=""), dict(host="a b"), dict(host="-bad.example"),
     dict(user="Root"), dict(user="a;b"), dict(port=0), dict(port=70000), dict(port="22"),
     dict(fingerprint=""), dict(fingerprint="SHA256:short"), dict(fingerprint=None),
     dict(staging_locator="../x"), dict(staging_id="stg-1"), dict(credential_resolver="/etc/key"),
     dict(credential_resolver="-----BEGIN " + "PRIVATE KEY-----"), dict(password="x"), dict(private_key="x")],
)
def test_descriptor_rejects_unpinned_unsafe_or_secret_carrying_values(override):
    with pytest.raises(GuardViolation):
        guard.check_transport_descriptor(descriptor(**override))


def test_missing_fingerprint_is_a_state_conflict_not_a_validation_error():
    with pytest.raises(GuardViolation) as raised:
        guard.check_transport_descriptor(descriptor(fingerprint=""))
    assert raised.value.code == "state_conflict"


def test_server_denylist_is_not_narrower_than_the_client_filter():
    from harness.sync_preview import EXCLUDES

    assert set(EXCLUDES) <= set(guard.DENIED_COMPONENT_PATTERNS)


# --- stage03: ссылки реестра и условия активации ---------------------------------------------

UPLOAD = uuid.UUID(int=7)


def test_registry_ref_roundtrip_and_local_receipts_are_not_refs():
    ref = guard.registry_ref(UPLOAD, 3)
    assert ref == f"rev-{UPLOAD.hex}-g3" and len(ref) <= 128
    assert guard.parse_registry_ref(ref) == (UPLOAD, 3)
    for other in ("rev-test", "rev-local-receipt-is-not-registry", f"rev-{UPLOAD.hex}", f"rev-{UPLOAD.hex}-g0",
                  f"rev-{uuid.UUID(int=255).hex.upper()}-g1", f"x-{ref}", f"{ref}/", None, 5, ""):
        assert guard.parse_registry_ref(other) is None


def evidence(**override):
    value = dict(manifest_sha256=SHA, verified_sha256=SHA, generation=2, frozen_generation=2, verified_generation=2)
    value.update(override)
    return value


def test_activation_requires_verified_digest_on_current_generation():
    guard.check_activation_evidence(**evidence())
    guard.check_activation_evidence(**evidence(), published_digest=SHA)


@pytest.mark.parametrize("bad", [
    dict(verified_sha256=None), dict(verified_sha256="0" * 64), dict(frozen_generation=None),
    dict(verified_generation=None), dict(verified_generation=1), dict(generation=3), dict(frozen_generation=1),
    dict(published_digest="1" * 64),
])
def test_activation_refuses_missing_or_stale_evidence(bad):
    with pytest.raises(GuardViolation) as caught:
        guard.check_activation_evidence(**evidence(**bad))
    assert caught.value.code == "state_conflict"


# --- C1 transport: команда передачи -------------------------------------------------------------

LOCATOR = f"{OWNER}/{NODE}/{STAGING}"
DEST = f"worker@node-1.example.com:/srv/ws/staging/{LOCATOR}/"
RSH = "--rsh=ssh -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null"


def argv(*extra, mirror=True):
    return ["rsync", "--itemize-changes", "--recursive", "--checksum", "--perms", RSH,
            *(["--delete"] if mirror else []), *extra, "--", "/tmp/snap/", DEST]


def test_real_client_argv_satisfies_the_transfer_guard():
    from harness.sync_preview import OfflinePreview
    from harness.sync_transport import build_rsync_upload_argv

    preview = OfflinePreview("/tmp/snap", DEST, ("a",), 0, (), ())
    ssh = ("ssh", "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=/dev/null")
    for dry in (True, False):
        for mirror in (True, False):
            built = build_rsync_upload_argv(preview, ssh, dry_run=dry, mirror=mirror)
            guard.check_rsync_upload_argv(built, destination=DEST, expected_staging_locator=LOCATOR)


def test_transfer_guard_accepts_the_minimal_pinned_checksum_command():
    guard.check_rsync_upload_argv(argv(), destination=DEST, expected_staging_locator=LOCATOR)
    guard.check_rsync_upload_argv(argv(mirror=False), destination=DEST, expected_staging_locator=LOCATOR)


@pytest.mark.parametrize("extra", ["--ignore-existing", "--existing", "--remove-source-files", "--copy-links",
                                   "--delete-excluded", "--update", "--size-only", "--append", "-e",
                                   "--rsync-path=/bin/sh"])
def test_transfer_guard_rejects_options_that_hide_leftovers_or_widen_access(extra):
    with pytest.raises(GuardViolation):
        guard.check_rsync_upload_argv(argv(extra), destination=DEST, expected_staging_locator=LOCATOR)


def test_transfer_guard_requires_checksum_pinned_host_key_and_rsync_binary():
    bare = [a for a in argv() if a != "--checksum"]
    with pytest.raises(GuardViolation):
        guard.check_rsync_upload_argv(bare, destination=DEST, expected_staging_locator=LOCATOR)
    for bad_rsh in ("--rsh=ssh", "--rsh=ssh -o StrictHostKeyChecking=no -o GlobalKnownHostsFile=/dev/null"):
        loose = [bad_rsh if a.startswith("--rsh=") else a for a in argv()]
        with pytest.raises(GuardViolation):
            guard.check_rsync_upload_argv(loose, destination=DEST, expected_staging_locator=LOCATOR)
    with pytest.raises(GuardViolation):
        guard.check_rsync_upload_argv(["scp", *argv()[1:]], destination=DEST, expected_staging_locator=LOCATOR)
    with pytest.raises(GuardViolation):
        guard.check_rsync_upload_argv([a for a in argv() if a != "--"], destination=DEST,
                                      expected_staging_locator=LOCATOR)


@pytest.mark.parametrize("deleting", ["--delete", "--delete-after", "--delete-before", "--delete-during", "--del",
                                      "--max-delete=5", "--remove-source-files", "--prune-empty-dirs"])
def test_every_deleting_option_is_confined_to_the_own_staging(deleting):
    parent = "worker@node-1.example.com:/srv/ws/staging/"
    base = [a for a in argv() if not a.startswith("--delete")]
    wide = base[:-1] + [parent]
    with pytest.raises(GuardViolation):
        guard.check_rsync_upload_argv(wide[:1] + [deleting] + wide[1:], destination=parent,
                                      expected_staging_locator=LOCATOR)


@pytest.mark.parametrize("short", ["-u", "-ru", "-aL", "-rK", "-rue"])
def test_combined_short_options_cannot_bypass_the_bans(short):
    with pytest.raises(GuardViolation):
        guard.check_rsync_upload_argv(argv(short), destination=DEST, expected_staging_locator=LOCATOR)


def test_delete_is_confined_to_the_uploads_own_staging():
    other = f"{OWNER}/{NODE}/stg-" + "b" * 32
    with pytest.raises(GuardViolation):
        guard.check_rsync_upload_argv(argv(), destination=DEST, expected_staging_locator=other)
    parent = f"worker@node-1.example.com:/srv/ws/staging/{OWNER}/{NODE}/"
    wide = argv()[:-1] + [parent]
    with pytest.raises(GuardViolation):
        guard.check_rsync_upload_argv(wide, destination=parent, expected_staging_locator=LOCATOR)
    with pytest.raises(GuardViolation):  # destination differs from what the guard was told about
        guard.check_rsync_upload_argv(argv(), destination=DEST.replace("node-1", "node-2"),
                                      expected_staging_locator=LOCATOR)


# --- destination confinement does not depend on which options happen to be present --------------

HOST = "worker@node-1.example.com"


@pytest.mark.parametrize("wide", [
    f"{HOST}:/etc/", f"{HOST}:/srv/ws/staging/", f"{HOST}:/srv/ws/staging/{OWNER}/{NODE}/",
    f"{HOST}:/etc/{LOCATOR}/", f"{HOST}:/srv/ws/{LOCATOR}/", f"{HOST}:srv/ws/staging/{LOCATOR}/",
    f"{HOST}:/srv/ws/staging/../etc/{LOCATOR}/", f"{HOST}:/srv//ws/staging/{LOCATOR}/",
    f"{HOST}:/srv/ws/staging/{LOCATOR}",
])
@pytest.mark.parametrize("mirror", [True, False])
def test_wide_or_malformed_destination_is_refused_even_without_a_deleting_option(wide, mirror):
    command = argv(mirror=mirror)[:-1] + [wide]
    with pytest.raises(GuardViolation):
        guard.check_rsync_upload_argv(command, destination=wide, expected_staging_locator=LOCATOR)


@pytest.mark.parametrize("mirror", [True, False])
def test_last_argument_must_equal_the_declared_destination(mirror):
    command = argv(mirror=mirror)[:-1] + [f"{HOST}:/etc/"]
    with pytest.raises(GuardViolation):
        guard.check_rsync_upload_argv(command, destination=DEST, expected_staging_locator=LOCATOR)


def test_delete_with_a_foreign_prefix_that_only_ends_in_the_locator_is_refused():
    for prefix in ("/etc", "/srv/ws"):
        dest = f"{HOST}:{prefix}/{LOCATOR}/"
        with pytest.raises(GuardViolation):
            guard.check_rsync_upload_argv(argv()[:-1] + [dest], destination=dest, expected_staging_locator=LOCATOR)


def test_local_absolute_staging_destination_is_accepted():
    local = f"/srv/ws/staging/{LOCATOR}/"
    guard.check_rsync_upload_argv(argv()[:-1] + [local], destination=local, expected_staging_locator=LOCATOR)


@pytest.mark.parametrize("dest", [
    f"w@[::1]:/srv/ws/staging/{LOCATOR}/",
    f"w@[2001:db8::7]:/srv/ws/staging/{LOCATOR}/",
    f"[::1]:/srv/ws/staging/{LOCATOR}/",
    f"w@node-1.example.com:/srv/ws:v2/staging/{LOCATOR}/",
    f"w@[::1]:/srv/ws:v2/staging/{LOCATOR}/",
    f"/srv/ws:v2/staging/{LOCATOR}/",
])
def test_ipv6_bracketed_and_colon_in_path_destinations_are_accepted(dest):
    guard.check_rsync_upload_argv(argv()[:-1] + [dest], destination=dest, expected_staging_locator=LOCATOR)


@pytest.mark.parametrize("dest", [
    "w@[::1:/etc/",
    f"w@[::1:/srv/ws/staging/{LOCATOR}/",
    f"w@[::1]/srv/ws/staging/{LOCATOR}/",
    f"w@[::1]:srv/ws/staging/{LOCATOR}/",
    f"w@[::g]:/srv/ws/staging/{LOCATOR}/",
    f"w@[::1]:/etc/{LOCATOR}/",
    f"w@[::1]:/srv/ws/staging/{OWNER}/{NODE}/",
    f"w@[]:/srv/ws/staging/{LOCATOR}/",
])
def test_malformed_or_wide_ipv6_destinations_are_refused(dest):
    with pytest.raises(GuardViolation):
        guard.check_rsync_upload_argv(argv()[:-1] + [dest], destination=dest, expected_staging_locator=LOCATOR)
