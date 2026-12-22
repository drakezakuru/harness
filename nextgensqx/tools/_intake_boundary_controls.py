"""Real-Git and filesystem boundary controls for the Phase 0 checker."""
from __future__ import annotations

import copy
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from check_intake import ValidationError, canonical_diff, sha, sources
from verification_port import (
    EvidenceStore, MAX_EVIDENCE_BYTES, SourceAuthority, VerificationError,
    diff_inventory, parse_raw_inventory, relative_path,
)


def _reject(counter, name, call, fragment):
    try:
        call()
    except (ValidationError, VerificationError) as error:
        if fragment not in str(error):
            raise ValidationError(f"boundary {name}: unexpected error: {error}") from error
        counter["negative_controls_rejected"] += 1
        return
    raise ValidationError(f"boundary {name}: invalid case was accepted")


def _git(root, *args):
    run = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=20, check=False)
    if run.returncode:
        raise ValidationError(f"boundary Git setup failed: {args}: {run.stderr.decode(errors='replace')}")
    return run.stdout


def _init(root, repository):
    _git(root, "init", "-q")
    _git(root, "config", "--local", "user.name", "NextGen boundary test")
    _git(root, "config", "--local", "user.email", "nextgen-boundary@localhost")
    _git(root, "remote", "add", "origin", repository)


def full_tree_controls(counter, candidate_root, examples, base, child_candidate):
    """Protected, other-owned, prefix, deletion and rename paths cannot disappear."""
    root = candidate_root
    for name, relative, content in [
        ("protected addition", ".github/workflows/hidden-provenance.yml", "name: forbidden\n"),
        ("second authorization zone", "docs/README.md", "hidden second-owned change\n"),
        ("prefix collision", "nextgensqx-evil/hidden.txt", b"outside prefix\x00binary\n"),
        ("frozen future record", "nextgensqx/post_phase4/hidden.txt", "not an intake authorization\n"),
        ("cross-boundary rename", "other-zone/renamed-target.txt", "moved out of zone\n"),
    ]:
        branch = "impl/boundary-" + name.replace(" ", "-")
        _git(root, "checkout", "-q", "trunk-contract")
        _git(root, "checkout", "-q", "-b", branch)
        if name == "cross-boundary rename":
            _git(root, "mv", "nextgensqx/rename-source.txt", relative)
        else:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content)
            (root / "nextgensqx" / "binary-control.bin").write_bytes(b"binary payload\x00with NUL\xff\n")
            _git(root, "add", "--", relative, "nextgensqx/binary-control.bin", "nextgensqx/candidate.txt")
        _git(root, "commit", "-q", "-m", "unauthorized " + name)
        commit = _git(root, "rev-parse", "HEAD").decode().strip()
        bad = copy.deepcopy(examples["attempt-root"])
        bad.update(branch=branch)
        bad["candidate"].update(ref="refs/heads/" + branch, sha=commit, expected_sha=commit)
        _reject(counter, name, lambda bad=bad: canonical_diff(root, bad), "unauthorized path")

    _git(root, "checkout", "-q", "trunk-contract")
    _git(root, "checkout", "-q", "-b", "impl/boundary-outside-deletion")
    _git(root, "rm", "-q", "other-zone/remove.txt")
    _git(root, "commit", "-q", "-m", "unauthorized outside deletion")
    commit = _git(root, "rev-parse", "HEAD").decode().strip()
    bad = copy.deepcopy(examples["attempt-root"])
    bad.update(branch="impl/boundary-outside-deletion")
    bad["candidate"].update(ref="refs/heads/impl/boundary-outside-deletion", sha=commit, expected_sha=commit)
    _reject(counter, "outside deletion", lambda: canonical_diff(root, bad), "unauthorized path")

    for paths in (["**"], ["nextgensqx/**", "../**"], ["nextgensqx/**", "nextgensqx/**"]):
        bad = copy.deepcopy(examples["attempt-root"])
        bad["owned_paths"] = paths
        _reject(counter, "invalid authorization " + repr(paths), lambda bad=bad: canonical_diff(root, bad), "authorization set")

    raw = _git(root, "diff-tree", "--root", "-r", "--raw", "-z", "--full-index", "--abbrev=40",
               "--no-renames", "--no-commit-id", base, child_candidate, "--")
    inventory = diff_inventory(root, base, child_candidate)[0]
    assert {item["status"] for item in inventory} == {"A", "D", "M", "T"}
    assert any(item["new_mode"] == "120000" for item in inventory)
    assert any(item["old_mode"] == "100644" and item["new_mode"] == "100755" for item in inventory)
    parsed = parse_raw_inventory(raw)
    if [item["path"] for item in parsed] != [item["path"] for item in inventory]:
        raise ValidationError("raw machine inventory differs from canonical candidate observation")
    counter["full_tree_mode_binary_controls"] = 1
    tokens = raw.split(b"\x00")[:-1]
    pairs = [tokens[index:index + 2] for index in range(0, len(tokens), 2)]
    reordered = b"".join(item + b"\x00" for pair in reversed(pairs) for item in pair)
    duplicate = raw + pairs[0][0] + b"\x00" + pairs[0][1] + b"\x00"
    for name, payload, error in [
        ("reordered raw records", reordered, "deterministically ordered"),
        ("duplicate raw records", duplicate, "deterministically ordered"),
        ("unterminated raw record", raw[:-1], "unterminated"),
    ]:
        _reject(counter, name, lambda payload=payload: parse_raw_inventory(payload), error)
    for path in ["nextgensqx/../outside", "/absolute/path", "nextgensqx-evil/../outside"]:
        _reject(counter, "unsafe path " + path, lambda path=path: relative_path(path), "unsafe relative path")


def evidence_controls(counter, root):
    directory = root / "nextgensqx" / "observations" / "boundary"
    directory.mkdir(parents=True, exist_ok=True)
    reference = "nextgensqx/observations/boundary/evidence.bin"
    path = directory / "evidence.bin"
    path.write_bytes(b"stable actual file\x00\xff")
    store = EvidenceStore()
    assert store.read(root, reference, "boundary positive") == path.read_bytes()
    store.finalize()
    counter["bounded_evidence_positive_controls"] = 1
    _reject(counter, "excluded future live evidence", lambda: store.read(root, "nextgensqx/post_phase4/evidence.json", "future exclusion"), "excluded future")
    _reject(counter, "excluded runtime future evidence", lambda: store.read(root, ".runtime/nextgensqx/post_phase4/evidence.json", "future exclusion"), "excluded future")

    original = directory / "hardlink-original.bin"
    original.write_bytes(b"hardlink")
    alias = directory / "hardlink-alias.bin"
    os.link(original, alias)
    _reject(counter, "real hardlink", lambda: store.read(root, "nextgensqx/observations/boundary/hardlink-alias.bin", "hardlink"), "single-link")
    oversize = directory / "oversize.bin"
    with oversize.open("wb") as stream:
        stream.truncate(MAX_EVIDENCE_BYTES + 1)
    _reject(counter, "oversize pre-open cap", lambda: store.read(root, "nextgensqx/observations/boundary/oversize.bin", "oversize"), "pre-open byte cap")

    def raced_read(path, action):
        actual = os.read
        first = [True]
        def read(fd, length):
            if first[0]:
                first[0] = False
                action()
            return actual(fd, length)
        return mock.patch("verification_port.os.read", side_effect=read)

    path.write_bytes(b"x" * 128)
    with raced_read(path, lambda: path.write_bytes(b"tiny")):
        _reject(counter, "actual truncation/early EOF", lambda: store.read(root, reference, "truncated"), "early EOF")
    path.write_bytes(b"aaaa")
    with raced_read(path, lambda: path.write_bytes(b"bbbb")):
        _reject(counter, "same-size concurrent replacement bytes", lambda: store.read(root, reference, "rewritten"), "post-open")
    path.write_bytes(b"aaaa")
    with raced_read(path, lambda: path.write_bytes(b"append")):
        _reject(counter, "concurrent appended bytes", lambda: store.read(root, reference, "appended", max_bytes=4), "byte cap")
    with mock.patch("verification_port.os.read", side_effect=OSError("injected real descriptor read failure")):
        _reject(counter, "actual descriptor read failure", lambda: store.read(root, reference, "read failure"), "read failures are rejected")

    path.write_bytes(b"before replacement")
    replacement = directory / "replacement.bin"
    replacement.write_bytes(b"after replacement!!")
    actual_stat = os.stat
    replaced = [False]
    def replace_after_stat(name, *args, **kwargs):
        result = actual_stat(name, *args, **kwargs)
        if not replaced[0] and str(name) == path.name:
            replaced[0] = True
            path.unlink()
            replacement.replace(path)
        return result
    with mock.patch("verification_port.os.stat", side_effect=replace_after_stat):
        _reject(counter, "real pre-open rename race", lambda: store.read(root, reference, "pre-open race"), "pre-open/descriptor")

    path.write_bytes(b"final-race-before")
    fresh = EvidenceStore()
    assert fresh.read(root, reference, "finalization control") == b"final-race-before"
    path.write_bytes(b"final-race-after!")
    _reject(counter, "final path/descriptor readback race", fresh.finalize, "final live evidence")


def _source_registry(original, base):
    registry = copy.deepcopy(original)
    registry["baseline"].update(commit=base)
    registry["sources"] = [{"source_id": "current-cli-control", "kind": "repository_file", "temporal_scope": "current",
                            "status": "accepted", "path": "harness/src/harness/control.py", "content_sha256": sha(b"class CLIControl:\n    pass\n"),
                            "observations": [{"line_start": 1, "line_end": 1, "contains": ["class CLIControl:"]}],
                            "no_readings": False, "note": "Real Git source-object control; configuration here is not a provider invocation."}]
    registry["claims"] = [{"claim_id": "current-cli-control", "temporal_scope": "current", "status": "accepted",
                           "statement": "A real immutable Git blob is bound to the selected non-default source reference.",
                           "source_entry_ids": ["current-cli-control"], "acceptance_ids": ["accept-future-review"]}]
    return registry


def _source_head_registry(registry, source):
    configured = copy.deepcopy(registry)
    configured["baseline"].update(ref="refs/heads/impl/source-control", branch="impl/source-control",
                                  observed_head_sha=_git(source, "rev-parse", "refs/heads/impl/source-control").decode().strip())
    return configured


def source_controls(counter, original_registry):
    """Two real source repositories; no monkeypatched Git identity or refusal."""
    with tempfile.TemporaryDirectory(prefix="nextgensqx-source-a-") as first, tempfile.TemporaryDirectory(prefix="nextgensqx-source-b-") as second:
        source, other = Path(first), Path(second) / "independent-source"
        _init(source, original_registry["baseline"]["repository"])
        _git(source, "checkout", "-q", "-b", "trunk-source")
        tracked = source / "harness" / "src" / "harness" / "control.py"
        tracked.parent.mkdir(parents=True)
        tracked.write_bytes(b"class CLIControl:\n    pass\n")
        _git(source, "add", "--", "harness/src/harness/control.py")
        _git(source, "commit", "-q", "-m", "trusted source base")
        base = _git(source, "rev-parse", "HEAD").decode().strip()
        _git(source, "update-ref", "refs/remotes/origin/trunk-source", base)
        _git(source, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk-source")
        _git(source, "checkout", "-q", "-b", "impl/source-control")
        (source / "observations.txt").write_text("selected source head\n")
        _git(source, "add", "--", "observations.txt")
        _git(source, "commit", "-q", "-m", "selected source observations")
        head = _git(source, "rev-parse", "HEAD").decode().strip()
        registry = _source_head_registry(_source_registry(original_registry, base), source)
        authority = SourceAuthority(source, "refs/heads/impl/source-control", base, head)
        sources(registry, authority)
        counter["trusted_source_positive_controls"] = 1

        _reject(counter, "unknown source ref", lambda: SourceAuthority(source, "refs/heads/ref-does-not-exist", base, head), "Git observation")
        _reject(counter, "missing immutable source base", lambda: SourceAuthority(source, "refs/heads/impl/source-control", "1" * 40, head), "Git observation")
        _reject(counter, "stale expected source head", lambda: SourceAuthority(source, "refs/heads/impl/source-control", base, base), "trusted source base/HEAD")
        _reject(counter, "default source ref", lambda: SourceAuthority(source, "refs/heads/trunk-source", base, base), "must not resolve")
        _reject(counter, "noncanonical source ref", lambda: SourceAuthority(source, "main", base, head), "canonical")
        for field, value in [("ref", "refs/heads/ref-does-not-exist"), ("observed_head_sha", base), ("branch", "free-text-branch")]:
            bad = copy.deepcopy(registry)
            bad["baseline"][field] = value
            _reject(counter, "free text source " + field, lambda bad=bad: sources(bad, authority), "source registry")

        # Real Git ref movement after the immutable snapshot must fail at final verification.
        moved = SourceAuthority(source, "refs/heads/impl/source-control", base, head)
        _git(source, "checkout", "-q", "trunk-source")
        (source / "replacement.txt").write_text("replacement\n")
        _git(source, "add", "--", "replacement.txt")
        _git(source, "commit", "-q", "-m", "source default advances")
        advanced = _git(source, "rev-parse", "HEAD").decode().strip()
        _git(source, "update-ref", "refs/heads/impl/source-control", advanced)
        _reject(counter, "replaced source ref at final binding", lambda: sources(registry, moved), "final trusted source")
        _git(source, "update-ref", "refs/heads/impl/source-control", head)

        # Advancing the real default to another descendant does not invalidate selected HEAD.
        _git(source, "update-ref", "refs/remotes/origin/trunk-source", advanced)
        advanced_authority = SourceAuthority(source, "refs/heads/impl/source-control", base, head)
        sources(registry, advanced_authority)
        counter["trusted_source_positive_controls"] += 1

        shutil.copytree(source, other)
        _git(other, "checkout", "-q", "impl/source-control")
        tracked_other = other / "harness" / "src" / "harness" / "control.py"
        tracked_other.write_bytes(b"class DifferentCLIControl:\n    pass\n")
        _git(other, "add", "--", "harness/src/harness/control.py")
        _git(other, "commit", "-q", "-m", "different CLI source root bytes")
        other_head = _git(other, "rev-parse", "HEAD").decode().strip()
        _reject(counter, "candidate/source root confusion", lambda: SourceAuthority(other, "refs/heads/impl/source-control", base, head), "differs from the pinned identity")
        other_registry = copy.deepcopy(registry)
        other_registry["baseline"]["observed_head_sha"] = other_head
        other_authority = SourceAuthority(other, "refs/heads/impl/source-control", base, other_head)
        _reject(counter, "different source root cannot reuse bytes", lambda sources_value=other_registry, auth=other_authority: sources(sources_value, auth), "source-HEAD object digest mismatch")
        _reject(counter, "source origin identity", lambda: _bad_origin(copy.deepcopy(registry), source, original_registry), "original source repository")


def _bad_origin(registry, source, original):
    registry["baseline"]["repository"] = "https://example.invalid/not-the-original.git"
    authority = SourceAuthority(source, "refs/heads/impl/source-control", registry["baseline"]["commit"], registry["baseline"]["observed_head_sha"])
    return sources(registry, authority)


def run(counter, root, registry, examples, base, child_candidate):
    full_tree_controls(counter, root, examples, base, child_candidate)
    evidence_controls(counter, root)
    source_controls(counter, registry)
