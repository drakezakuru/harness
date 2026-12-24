"""Focused regression controls for bounded NextGen receipt URI scanning.

All credential-like values are synthetic. Assertions and diagnostics expose
only typed dispositions, lengths, timings and owned-process metadata.
"""

import os
import signal
import subprocess
import sys
import time

import pytest


SYNTHETIC_URI_SECRET = b"https://fixture-user:fixture-hidden-value@localhost"


def _capture_disposition(module, value):
    from sqwidix.nextgen_review_models import ReviewError

    try:
        module._assert_reviewable_receipt_bytes(value)
    except ReviewError as exc:
        return exc.code, type(exc.__cause__).__name__ if exc.__cause__ else None
    return "reviewable", None


def _assert_owned_group_empty(process):
    assert process.poll() is not None, "owned scanner leader was not reaped"
    with pytest.raises(ProcessLookupError):
        os.killpg(process.pid, 0)


def test_uri_secret_fast_path_survives_bounded_cpu_contention(monkeypatch):
    """A tiny URI payload must not pay Python child startup merely for padding."""
    import sqwidix.review_pipeline as module

    expected_module = os.environ.get("NEXTGEN_EXPECTED_REVIEW_PIPELINE")
    if expected_module:
        assert os.path.samefile(module.__file__, expected_module)
    assert len(SYNTHETIC_URI_SECRET) == 51
    assert module._RECEIPT_SCAN_TIMEOUT_SECONDS == 0.5
    if not hasattr(os, "sched_setaffinity"):
        pytest.skip("explicit one-core contention requires affinity support")

    cases = (
        ("inline_uri_secret_51", SYNTHETIC_URI_SECRET,
         "secret_content_unreviewable", 2),
        ("padded_uri_secret", b"x" * 5000 + b"\n" + SYNTHETIC_URI_SECRET,
         "secret_content_unreviewable", 4),
        ("padded_non_uri_safe", b"ordinary synthetic evidence\n" * 250,
         "reviewable", 2),
    )
    old_affinity = os.sched_getaffinity(0)
    available_cpus = sorted(old_affinity)
    cpu = available_cpus[0]
    contenders = []
    observations = []
    real_spawn = module.subprocess.Popen
    aggregate_started = time.monotonic()
    try:
        os.sched_setaffinity(0, {cpu})
        for index in range(4):
            # The workload has an internal 5.5-second bound as well as the exact
            # owned-group cleanup below. Four contenders use fixed affinity,
            # distributed across every available CPU; the scanner stays on cpu.
            contender_cpu = available_cpus[index % len(available_cpus)]
            contender = real_spawn(
                [sys.executable, "-I", "-S", "-c",
                 "import os,time; os.sched_setaffinity(0,{" + str(contender_cpu) + "}); "
                 "os.write(1,b'R'); end=time.monotonic()+5.5\n"
                 "while time.monotonic()<end: pass"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, start_new_session=True,
                close_fds=True)
            contenders.append(contender)
        # Prove that both competitors are running before any measured call.
        import select
        for contender in contenders:
            assert contender.stdout is not None
            assert select.select([contender.stdout], [], [], 3)[0], \
                "CPU contender readiness timed out"
            assert os.read(contender.stdout.fileno(), 1) == b"R"
            contender.stdout.close()

        for name, value, expected, repetitions in cases:
            for repetition in range(repetitions):
                children = []

                def recording_spawn(*args, **kwargs):
                    child = real_spawn(*args, **kwargs)
                    children.append(child)
                    return child

                monkeypatch.setattr(module.subprocess, "Popen", recording_spawn)
                started = time.perf_counter()
                code, cause = _capture_disposition(module, value)
                elapsed = time.perf_counter() - started
                monkeypatch.setattr(module.subprocess, "Popen", real_spawn)
                observations.append({
                    "name": name, "bytes": len(value), "repetition": repetition,
                    "code": code, "cause": cause, "expected": expected,
                    "elapsed": elapsed, "children": children,
                })

        assert [(item["name"], item["code"], item["cause"])
                for item in observations] == [
                    (name, expected, None)
                    for name, _value, expected, repetitions in cases
                    for _ in range(repetitions)
                ]
        # Isolated calls keep the strict 0.5-second performance budget; this is
        # deliberately separate from the existing four-second lifecycle gate.
        for item in observations:
            assert item["elapsed"] < 0.5, {
                "case": item["name"], "bytes": item["bytes"],
                "elapsed": item["elapsed"], "code": item["code"],
            }
        assert time.monotonic() - aggregate_started < 4
        # Each canonical case is resolved without a redundant detector child.
        assert all(not item["children"] for item in observations)
    finally:
        monkeypatch.setattr(module.subprocess, "Popen", real_spawn)
        os.sched_setaffinity(0, old_affinity)
        for contender in contenders:
            if contender.poll() is None:
                os.killpg(contender.pid, signal.SIGKILL)
            contender.wait(timeout=1)
            if contender.stdout is not None and not contender.stdout.closed:
                contender.stdout.close()
            _assert_owned_group_empty(contender)
        for item in observations:
            for child in item["children"]:
                # The production validator owns and cleans this exact group even
                # on its reproduced TimeoutExpired path.
                _assert_owned_group_empty(child)
        # Safe machine evidence: never emit raw input, matched text, or exception
        # strings. Every canonical URI repetition has an isolated measurement.
        import json
        print(json.dumps({
            "report": "bounded_uri_scanner_contention",
            "cpu_count": len(available_cpus),
            "contender_count": len(contenders),
            "individual_budget_seconds": module._RECEIPT_SCAN_TIMEOUT_SECONDS,
            "aggregate_seconds": time.monotonic() - aggregate_started,
            "aggregate_budget_seconds": 4,
            "cases": [{"name": item["name"], "bytes": item["bytes"],
                       "repetition": item["repetition"], "code": item["code"],
                       "cause": item["cause"], "children": len(item["children"]),
                       "elapsed_seconds": item["elapsed"]}
                      for item in observations],
            "owned_groups_empty": True,
        }, sort_keys=True))


def test_uri_candidate_search_matches_canonical_rule_differentially():
    import random
    import sqwidix.review_pipeline as module
    from sqwidix.safety import _SECRET_PATTERNS

    pattern = next(pattern for pattern, replacement in _SECRET_PATTERNS
                   if replacement == r"\1[секрет вырезан]@")
    assert pattern.pattern == module._RECEIPT_URI_USERINFO_PATTERN
    rng = random.Random(630630)
    alphabet = "aAzZ09+.-:/@ _\t\n" + "λ" + "\x00"
    fixed = (
        "1https://user:pass@host", "+https://u:p@h", "éhttps://u:p@h",
        "a" * 100 + ":x ://@", "a://u:p@h b://not-secret",
        "a://u:p@h", "a://u/p@h", "a://u:p@h ://", "://u:p@h",
    )
    generated = ["".join(rng.choice(alphabet) for _ in range(rng.randrange(180)))
                 for _ in range(10000)]
    for index, text in enumerate((*fixed, *generated)):
        expected = pattern.search(text) is not None
        actual = module._receipt_uri_userinfo_secret(text)
        assert actual == expected, {"index": index, "length": len(text),
                                    "expected": expected, "actual": actual}

    # Global ``search`` would retry this failing scheme at every leading A.
    # Candidate discovery recognizes that the only delimiter has no scheme.
    pathological = "A" * 1000000 + ":x ://@"
    started = time.perf_counter()
    assert module._receipt_uri_userinfo_secret(pathological) is False
    assert time.perf_counter() - started < 0.5
    # A positive whole-input match remains canonical at a much larger boundary.
    large_positive = "A" * 100000 + "://fixture-user:fixture-hidden-value@localhost"
    assert pattern.search(large_positive) is not None
    assert module._receipt_uri_userinfo_secret(large_positive) is True


def test_uri_fast_path_matches_direct_and_isolated_canonical_results(monkeypatch):
    from sqwidix.nextgen_review_artifact import assert_reviewable_bytes
    from sqwidix.nextgen_review_models import ReviewError
    import sqwidix.review_pipeline as module

    real_spawn = module.subprocess.Popen
    real_fast_path = module._receipt_uri_userinfo_secret
    secret = b"x" * 5000 + b"\n" + SYNTHETIC_URI_SECRET
    with pytest.raises(ReviewError, match="secret_content_unreviewable"):
        assert_reviewable_bytes(secret)
    monkeypatch.setattr(module.subprocess, "Popen",
                        lambda *args, **kwargs: (_ for _ in ()).throw(
                            AssertionError("known URI secret spawned a child")))
    assert _capture_disposition(module, secret) == ("secret_content_unreviewable", None)
    for size in (4096, 4097):
        at_boundary = b"x" * (size - len(SYNTHETIC_URI_SECRET)) + SYNTHETIC_URI_SECRET
        assert len(at_boundary) == size
        assert _capture_disposition(module, at_boundary) == (
            "secret_content_unreviewable", None)

    # Force the private-child route for the identical known-positive input and
    # prove the isolated result is the same direct expected secret disposition.
    children = []

    def recording_spawn(*args, **kwargs):
        child = real_spawn(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(module.subprocess, "Popen", recording_spawn)
    monkeypatch.setattr(module, "_receipt_uri_userinfo_secret", lambda _text: False)
    assert _capture_disposition(module, secret) == ("secret_content_unreviewable", None)
    assert len(children) == 1
    _assert_owned_group_empty(children[0])

    # A safe URI-looking value with both ASCII literals still uses the original
    # isolated scanner. It is not promoted to a safe result by the fast filter.
    monkeypatch.setattr(module, "_receipt_uri_userinfo_secret", real_fast_path)
    safe_uri = b"ordinary https://fixture.invalid/path @ evidence " * 140
    assert b"://" in safe_uri and b"@" in safe_uri
    assert_reviewable_bytes(safe_uri)
    assert _capture_disposition(module, safe_uri) == ("reviewable", None)
    assert len(children) == 2
    _assert_owned_group_empty(children[1])

    # Non-URI controls retain the existing parent canonical path and never
    # double-classify through the child.
    monkeypatch.setattr(module.subprocess, "Popen",
                        lambda *args, **kwargs: (_ for _ in ()).throw(
                            AssertionError("non-URI control spawned a child")))
    non_uri_secret = b"x" * 5000 + b"\n" + b"sk-" + b"Aa0" * 10
    assert _capture_disposition(module, non_uri_secret) == (
        "secret_content_unreviewable", None)
    assert _capture_disposition(module, b"ordinary synthetic evidence\n" * 250) == (
        "reviewable", None)

    # Unicode controls take precedence over a positive URI match. Printable
    # non-ASCII text is neither uppercased nor normalized before canonical scan.
    control = b"x" * 5000 + b"\x01" + SYNTHETIC_URI_SECRET
    with pytest.raises(ReviewError, match="unicode_control_unreviewable"):
        assert_reviewable_bytes(control)
    assert _capture_disposition(module, control) == ("unicode_control_unreviewable", None)
    unicode_secret = ("λ" * 5000).encode() + SYNTHETIC_URI_SECRET
    with pytest.raises(ReviewError, match="secret_content_unreviewable"):
        assert_reviewable_bytes(unicode_secret)
    assert _capture_disposition(module, unicode_secret) == (
        "secret_content_unreviewable", None)

    # The existing inline/child encoding distinction remains intentional.
    assert _capture_disposition(module, b"\xff" + SYNTHETIC_URI_SECRET)[0] == (
        "artifact_encoding_unreviewable")
    assert _capture_disposition(module, b"x" * 5000 + b"\xff" + SYNTHETIC_URI_SECRET) == (
        "secret_detection_failed", None)


def test_uri_fast_path_caps_precede_classification(monkeypatch):
    import sqwidix.review_pipeline as module

    def forbidden_call(*_args, **_kwargs):
        raise AssertionError("over-cap bytes reached a detector or child")

    monkeypatch.setattr(module, "_receipt_uri_userinfo_secret", forbidden_call)
    monkeypatch.setattr(module.subprocess, "Popen", forbidden_call)
    over_text_cap = b"x" * (16 * 1024 * 1024) + b"\n" + SYNTHETIC_URI_SECRET
    assert _capture_disposition(module, over_text_cap) == ("artifact_text_unreviewable", None)
    over_export_cap = b"x" * (module.MAX_REVIEW_EVIDENCE_BYTES + 1) + SYNTHETIC_URI_SECRET
    assert _capture_disposition(module, over_export_cap) == ("artifact_text_unreviewable", None)


def test_unrecognized_uri_preserves_start_timeout_and_group_cleanup(monkeypatch):
    import sqwidix.review_pipeline as module

    safe_uri = b"ordinary https://fixture.invalid/path @ evidence " * 140
    real_spawn = module.subprocess.Popen

    def failed_start(*_args, **_kwargs):
        raise OSError("synthetic scanner start failure")

    monkeypatch.setattr(module.subprocess, "Popen", failed_start)
    assert _capture_disposition(module, safe_uri) == ("secret_detection_failed", "OSError")

    children = []
    timeouts = []

    def expiring_spawn(*args, **kwargs):
        child = real_spawn(*args, **kwargs)
        children.append(child)

        def expired(input=None, timeout=None):
            assert input == safe_uri
            timeouts.append(timeout)
            raise subprocess.TimeoutExpired(args[0], timeout)

        child.communicate = expired
        return child

    monkeypatch.setattr(module.subprocess, "Popen", expiring_spawn)
    assert _capture_disposition(module, safe_uri) == (
        "secret_detection_failed", "TimeoutExpired")
    assert timeouts == [0.5]
    assert len(children) == 1
    _assert_owned_group_empty(children[0])
