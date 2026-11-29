"""Offline artifact-import and interrupted-prepare regressions; no models/services."""

import hashlib
import importlib.util
import json
import os
import stat
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


m = load("leaf_artifacts", ROOT / "deploy/dev-swarm/leaf_artifacts.py")
adapter = load("leaf_inputs_tested", ROOT / "deploy/dev-swarm/leaf_inputs_template.py")


class Blocked(Exception):
    pass


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def safe_abs(path, trusted=False):
    path = Path(path)
    if (
        not path.is_absolute()
        or ".." in path.parts
        or any(p.is_symlink() for p in (path, *path.parents))
    ):
        raise Blocked("unsafe path")
    return path


def read_regular(path, limit=2 * 1024**2):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise Blocked("unsafe file")
        return stream.read(limit + 1)


def relpath(key):
    if (
        not isinstance(key, str)
        or not key
        or "\\" in key
        or PurePosixPath(key).is_absolute()
        or any(p in ("", ".", "..") for p in key.split("/"))
        or key in ("review.json", "report.json", "REPORT.md")
    ):
        raise Blocked("excluded source path")
    return key


def inventory(root, skip_git=False):
    result = {}
    root = safe_abs(root)
    for p in root.rglob("*"):
        safe_abs(p)
        key = p.relative_to(root).as_posix()
        relpath(key)
        if not p.is_dir():
            result[key] = dict(
                sha256=digest(read_regular(p, 32 * 1024**2)),
                executable=bool(p.stat().st_mode & 0o111),
            )
    return result


def atomic(path, value):
    Path(path).write_bytes(encoded(value))


def copy_manifest(source, dest, files):
    dest.mkdir(parents=True, exist_ok=False)
    for key, meta in files.items():
        relpath(key)
        raw = read_regular(source / key, 32 * 1024**2)
        assert digest(raw) == meta["sha256"]
        p = dest / key
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        p.chmod(0o755 if meta["executable"] else 0o644)


V = SimpleNamespace(
    Blocked=Blocked,
    digest=digest,
    encoded=encoded,
    safe_abs=safe_abs,
    read_regular=read_regular,
    relpath=relpath,
    inventory=inventory,
    load_json=lambda p: json.loads(read_regular(p)),
    atomic=atomic,
    copy_manifest=copy_manifest,
    ownership=lambda *a, **k: None,
)


def put(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


@pytest.fixture(params=["models", "money"])
def bundle(tmp_path, request):
    leaf = request.param
    root = tmp_path / "run"
    run = root / "control/sidecars/leaf-run"
    target = root / "control/sidecars/artifacts" / leaf
    base = root / "snapshots/01-01-open-icons-shell"
    put(base / "panel/src/api.ts", b"base api")
    base_manifest = inventory(base)
    index = ("models", "money").index(leaf)
    accepted = run / "snapshots" / (f"{index:02d}-aux-" + leaf)
    put(accepted / "panel/src/api.ts", b"base api")
    key = f"panel/src/workspaces/{leaf}/Leaf.tsx"
    put(accepted / key, b"leaf source")
    after = inventory(accepted)
    change = {key: dict(before=None, after=after[key])}
    output = run / "attempts" / f"{index:02d}-03" / ("run-" + "a" * 32) / "output"
    review = dict(verdict="pass", issues=[], summary="independently checked")
    origin = put(output / "review.json", encoded(review))
    receipt = dict(
        stage="aux-" + leaf,
        gate="G" + str(index + 1),
        attempt=3,
        accepted=str(accepted),
        after_sha256=digest(encoded(after)),
        files=change,
        operations=[
            dict(kind=k, exit_code=0) for k in ("builder", "pretest:0", "reviewer", "test:0")
        ],
    )
    receipt["operations"][2].update(output=str(output), review_sha256=digest(origin.read_bytes()))
    shell = dict(
        stage="01-open-icons-shell",
        gate="G2",
        accepted=str(base),
        after_sha256=digest(encoded(base_manifest)),
    )
    shell_path = root / "receipts/01-open-icons-shell.json"
    atomic(put(shell_path, b""), shell)
    receipt_path = run / "receipts" / ("aux-" + leaf + ".json")
    atomic(put(receipt_path, b""), receipt)
    atomic(
        run / "state.json",
        dict(receipts=[dict(path=str(receipt_path), sha256=digest(encoded(receipt)))]),
    )
    meta = dict(
        version=1,
        leaf=leaf,
        integrated=False,
        visual_verified=False,
        shell_receipt=str(shell_path),
        shell_receipt_sha256=digest(encoded(shell)),
        base_manifest_sha256=digest(encoded(base_manifest)),
        receipt_sha256=digest(encoded(receipt)),
        files=change,
        dependencies=base_manifest,
        review="review.json",
        patch_sha256=digest(b"diff"),
        rule="reference only",
    )
    for name, raw in [
        ("artifact.json", encoded(meta)),
        ("receipt.json", encoded(receipt)),
        ("review.json", encoded(review)),
        ("candidate.patch", b"diff"),
    ]:
        put(target / name, raw)
    put(target / "files" / key, b"leaf source")
    return SimpleNamespace(
        root=root,
        leaf=leaf,
        target=target,
        meta=meta,
        receipt=receipt,
        manifest=base_manifest,
        receipts=[dict(path=str(shell_path), sha256=digest(encoded(shell)))],
        key=key,
        origin=origin,
    )


def validate(b):
    return m.validate_bundle(V, b.target, b.leaf, b.root, b.manifest, b.receipts)


def test_legitimate_review_is_evidence_not_source(bundle, tmp_path):
    with pytest.raises(Blocked, match="excluded source path"):
        inventory(bundle.target)
    checked = validate(bundle)
    dest = tmp_path / "input/auxiliary"
    dest.parent.mkdir()
    m.copy_bundle(V, checked, dest)
    assert inventory(dest / "files") == checked["files"]
    assert json.loads((dest / "review.json").read_bytes())["verdict"] == "pass"
    assert checked["applicability"]["automatic_apply"] is False
    assert checked["applicability"]["applicable"] is True
    assert not (bundle.root / bundle.key).exists()


def test_stale_and_conflicting_are_inert_reference(bundle):
    bundle.manifest = {**bundle.manifest, bundle.key: dict(sha256="b" * 64, executable=False)}
    bundle.manifest["panel/src/api.ts"] = dict(sha256="c" * 64, executable=False)
    checked = validate(bundle)
    assert checked["applicability"]["applicable"] is False
    assert checked["applicability"]["conflicting_files"] == [bundle.key]
    assert checked["applicability"]["stale_dependencies"] == ["panel/src/api.ts"]


@pytest.mark.parametrize(
    "fault",
    [
        "unexpected",
        "empty-dir",
        "symlink",
        "hardlink",
        "oversized",
        "executable",
        "source-tamper",
        "patch-tamper",
        "receipt-tamper",
        "review-tamper",
        "origin-tamper",
        "anchor-tamper",
        "traversal",
        "review-pointer",
        "extra-meta",
        "duplicate-json",
        "missing-review",
        "scope",
        "dep-tamper",
    ],
)
def test_fail_closed_before_destination(bundle, tmp_path, fault):
    if fault == "unexpected":
        put(bundle.target / "run.py", b"code")
    elif fault == "empty-dir":
        (bundle.target / "files/extra").mkdir()
    elif fault == "symlink":
        (bundle.target / "review.json").unlink()
        (bundle.target / "review.json").symlink_to(bundle.origin)
    elif fault == "hardlink":
        (bundle.target / "review.json").unlink()
        os.link(bundle.origin, bundle.target / "review.json")
    elif fault == "oversized":
        (bundle.target / "review.json").write_bytes(b"x" * (m.MAX_EVIDENCE + 1))
    elif fault == "executable":
        (bundle.target / "candidate.patch").chmod(0o755)
    elif fault == "source-tamper":
        (bundle.target / "files" / bundle.key).write_bytes(b"changed")
    elif fault == "patch-tamper":
        (bundle.target / "candidate.patch").write_bytes(b"changed")
    elif fault == "receipt-tamper":
        atomic(bundle.target / "receipt.json", {})
    elif fault == "review-tamper":
        atomic(bundle.target / "review.json", dict(verdict="pass", issues=[], summary="forged"))
    elif fault == "origin-tamper":
        bundle.origin.write_bytes(b"changed")
    elif fault == "anchor-tamper":
        bundle.receipts[0]["sha256"] = "0" * 64
    elif fault == "missing-review":
        (bundle.target / "review.json").unlink()
    elif fault == "duplicate-json":
        (bundle.target / "artifact.json").write_bytes(b'{"version":1,"version":1}')
    else:
        if fault == "traversal":
            bundle.meta["files"]["panel/src/workspaces/" + bundle.leaf + "/../escape"] = (
                bundle.meta["files"][bundle.key]
            )
        elif fault == "scope":
            bundle.meta["files"]["panel/src/escape.ts"] = bundle.meta["files"][bundle.key]
        elif fault == "review-pointer":
            bundle.meta["review"] = "../review.json"
        elif fault == "extra-meta":
            bundle.meta["command"] = "execute this"
        elif fault == "dep-tamper":
            bundle.meta["dependencies"] = {}
        atomic(bundle.target / "artifact.json", bundle.meta)
    dest = tmp_path / "not-created"
    with pytest.raises((Blocked, OSError, ValueError)):
        m.copy_bundle(V, validate(bundle), dest)
    assert not dest.exists()


def test_prepared_marker_binds_complete_inputs_and_current_attempt(bundle, monkeypatch):
    monkeypatch.setitem(sys.modules, "verified_supervisor", V)
    attempt = bundle.root / "attempts/07-00"
    inputs = attempt / "input"
    inputs.mkdir(parents=True)
    stage = dict(id="07-autopilot-models", task_file=str(bundle.root / "task.txt"))
    put(Path(stage["task_file"]), b"task")
    state = dict(stage=7, attempt=0, accepted="accepted", manifest={}, attempt_dir=str(attempt))
    obj = SimpleNamespace(state=state, c=dict(root=str(bundle.root)), fingerprint="f" * 64)
    for name in (
        "task.txt",
        "previous.txt",
        "opencode.json",
        "capabilities.json",
        "prompt.txt",
        "auxiliary-unavailable.txt",
    ):
        put(inputs / name, b"input")
    (inputs / "helpers").mkdir()
    adapter.seal_prepared(obj, stage)
    adapter.assert_prepared(obj, stage)
    (inputs / "prompt.txt").write_bytes(b"changed")
    with pytest.raises(Blocked, match="changed"):
        adapter.assert_prepared(obj, stage)
    (inputs / "prompt.txt").unlink()
    with pytest.raises(Blocked, match="incomplete"):
        adapter.assert_prepared(obj, stage)


def test_incomplete_builder_phase_cannot_be_sealed(bundle, monkeypatch):
    monkeypatch.setitem(sys.modules, "verified_supervisor", V)
    attempt = bundle.root / "attempts/07-00"
    (attempt / "input").mkdir(parents=True)
    task = put(bundle.root / "task.txt", b"task")
    obj = SimpleNamespace(
        state=dict(stage=7, attempt=0, accepted="base", manifest={}, attempt_dir=str(attempt)),
        c=dict(root=str(bundle.root)),
        fingerprint="f" * 64,
    )
    with pytest.raises(Blocked, match="incomplete"):
        adapter.seal_prepared(obj, dict(id="07-autopilot-models", task_file=str(task)))
    assert not (attempt / "prepare-complete.json").exists()
