import hashlib
import re
from pathlib import Path

import pytest

from swarmdeck.wire.canonical import canonical_json, command_hash, strict_json_loads

REPO = Path(__file__).resolve().parents[3]
# ПРИМЕРЫ-v0.2.md вошёл в свод планов частей (docs reorg 2026-10-14)
EXAMPLES = REPO / "docs" / "планы" / "ПЛАНЫ-ЧАСТЕЙ.md"


def test_keys_sorted_by_code_point_compact_utf8_raw_non_ascii():
    out = canonical_json({"b": 1, "a": [True, None, "Пауза"], "B": {"z": 0, "y": "é"}})
    assert out == '{"B":{"y":"é","z":0},"a":[true,null,"Пауза"],"b":1}'.encode()


def test_only_required_escapes():
    out = canonical_json({"k": 'a"b\\c\n\x01/\x7f'}).decode()
    assert out == '{"k":"a\\"b\\\\c\\n\\u0001/\x7f"}'


def test_floats_and_non_string_keys_are_rejected():
    for bad in [{"a": 1.5}, {1: "x"}, [float("nan")], {"a": {1, 2}}]:
        with pytest.raises(TypeError):
            canonical_json(bad)


def test_strict_loader_rejects_duplicates_and_nan():
    assert strict_json_loads('{"a":1}') == {"a": 1}
    for bad in ['{"a":1,"a":2}', '{"a":NaN}', '{"a":Infinity}']:
        with pytest.raises(ValueError):
            strict_json_loads(bad)


def test_command_hash_is_stable_and_transport_independent():
    kwargs = dict(
        command_kind="task.pause",
        target_id="123e4567-e89b-42d3-a456-426614174000",
        expected_revision="7",
        payload={"reason": "Пауза"},
    )
    assert command_hash(**kwargs) == command_hash(**kwargs)
    assert command_hash(**{**kwargs, "payload": {"reason": "Пауза "}}) != command_hash(**kwargs)
    assert command_hash(**kwargs).startswith("sha256:")


def test_h01_vector_in_docs_matches_the_algorithm():
    """Контрольный вектор из ПРИМЕРЫ-v0.2.md считается нашей реализацией байт-в-байт."""
    text = EXAMPLES.read_text(encoding="utf-8")
    section = text[text.index("### H01") :]
    block = re.search(r"```json\n(.*?)\n```", section, re.S).group(1)
    expected = re.search(r"Ожидаемый SHA-256: `([0-9a-f]{64})`", section).group(1)

    assert hashlib.sha256(block.encode()).hexdigest() == expected

    body = strict_json_loads(block)
    assert canonical_json(body).decode() == block
    assert (
        command_hash(
            command_kind=body["command_kind"],
            target_id=body["target_id"],
            expected_revision=body["expected_revision"],
            payload=body["payload"],
            wire_version=body["wire_version"],
        )
        == f"sha256:{expected}"
    )
