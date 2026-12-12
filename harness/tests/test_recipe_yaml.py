"""S134-09: deterministic subset, bounded JSON and value-free diagnostics."""

import json
import random

import pytest

from harness.recipe_yaml import MAX_BYTES, MAX_DEPTH, MAX_KEY, RecipeYamlError, loads


def test_mapping_comments_quotes_list_and_literal():
    data = loads("""# comment
version: 1
title: 'It''s #1'  # ignored
description: "one \\"# two" # ignored
parameters:
  - name: module
    required: true
    metadata:
      number: -1.25
  - name: suite
    required: false
extensions: ["skill:unit", "mcp:formatter"] # note
prompt: |
  Start # literal

    - {{ module }}
  End.
deeplink: false
""".replace("\n", "\r\n").encode())
    assert data == {
        "version": 1, "title": "It's #1", "description": 'one "# two',
        "parameters": [
            {"name": "module", "required": True, "metadata": {"number": -1.25}},
            {"name": "suite", "required": False},
        ],
        "extensions": ["skill:unit", "mcp:formatter"],
        "prompt": "Start # literal\n\n  - {{ module }}\nEnd.\n",
        "deeplink": False,
    }


def test_quoted_key_folded_blocks_and_nested_sequences():
    assert loads("""'key':
 - >
   first
   second

   paragraph
 - null
 - - yes
   - "true"
 - # nested
   name: Я
   other: ~
""") == {"key": ["first second\nparagraph\n", None, ["yes", "true"], {"name": "Я", "other": None}]}


def test_json_is_an_entire_document_not_yaml_flow_mapping():
    data = {"key": [{"value": "тест # : [ {", "number": -2.75}, {"value": None}], "flags": [True, False]}
    assert loads(json.dumps(data, indent=2).encode()) == data
    assert loads("value: [1, false, null, [\"x\"]]") == {"value": [1, False, None, ["x"]]}


@pytest.mark.parametrize(("source", "line"), [
    ("", 1), ("# only\n", 1), (" key: 1", 1), ("a: 1\n  b: 2", 2),
    ("a:\n    b: 1\n   c: 2", 3), ("a: 1\n\tb: 2", 2), ("a:\n  b: 1\n  - x", 3),
    ("a: 1\n---\nb: 2", 2), ("a: 1\n...", 2), ("%YAML 1.2\na: 1", 1),
    ("a: &node value", 1), ("a: *alias", 1), ("a: !tag x", 1), ("a: !!binary aQ==", 1),
    ("a:\n  <<: *merge", 2), ("a: {v: 1}", 1), ('a: {"v":1}', 1), ('a: [{"v":1}]', 1),
    ("a: 1\n'a': 2", 2), ("a:\n - name: one\n   name: two", 3),
    ('{\n"a": 1,\n"\\u0061": 2}', 3), ('{\n"x": {\n"x": 1,\n"x": 2}}', 4),
    ('a: 1\nb: "unfinished', 2), ("a: 'bad' end", 1), ("a: |-\n  a", 1),
    ("a: >\n   a\n  b", 3), ("x: [*alias]", 1), ("x: 123: 45", 1),
    ("k: plain\nx: \x00", 2), (b"k: x\nx: \xff", 2), ('x: "\\u0000"', 1),
    ('{"k": "\\udc00"}', 1), ('{"x": 1e999}', 1), ('{"x": NaN}', 1),
    ('{"a": 1,\ninvalid}', 2), ("a: " + "1" * 10000, 1),
])
def test_unsupported_is_line_numbered_and_never_echoes_input(source, line):
    with pytest.raises(RecipeYamlError) as error:
        loads(source)
    assert error.value.line == line
    assert error.value.code == "recipe_yaml_unsupported"
    assert str(error.value) == f"recipe_yaml_unsupported: строка {line}"


def test_limits_apply_by_encoded_size_and_nested_container_count():
    text = "a:  " + "я" * ((MAX_BYTES - 4) // 2)
    assert len(text.encode()) == MAX_BYTES
    assert loads(text) == {"a": text[4:]}
    assert loads("a" * MAX_KEY + ": 1") == {"a" * MAX_KEY: 1}
    nested = "".join("  " * i + "a:\n" for i in range(MAX_DEPTH))
    assert loads(nested)
    array = "[" * MAX_DEPTH + "1" + "]" * MAX_DEPTH
    assert loads(array)
    for source in (text + "a", text.encode() + b"\n", "a" * (MAX_KEY + 1) + ": 1",
                   json.dumps({"x" * (MAX_KEY + 1): 2}), nested + "  " * MAX_DEPTH + "b: 2",
                   "[" + array + "]", "a: " + array, "[" * 10000 + "]" * 10000):
        with pytest.raises(RecipeYamlError):
            loads(source)


def test_small_mutations_produce_data_or_controlled_errors():
    rng = random.Random(13409)
    seed = 'name: "local"\nvalues:\n  - name: units\n    ok: true\nprompt: |\n  {{ value }}\n'
    for _ in range(300):
        offset = rng.randrange(len(seed))
        sample = seed[:offset] + rng.choice(' \t\n!#|*"{}[]&:?%-.\x00') + seed[offset + 1:]
        try:
            value = loads(sample)
        except RecipeYamlError as exc:
            assert exc.line > 0
        else:
            assert json.loads(json.dumps(value, allow_nan=False)) == value
