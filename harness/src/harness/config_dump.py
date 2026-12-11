"""Effective configuration dump with secret redaction (S138-11).

`sqwidix config dump` never touches the network: it serializes the already
parsed local profile (or the built-in defaults) and redacts values that can
carry credentials. The strict-config rule is unchanged — an unknown key is
still a startup error and is raised by `config.parse` before this module runs.
"""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Mapping
from typing import Any

from harness.config import Config
from harness.safety import redact

REDACTED = "[redacted]"

# Values under these keys are never printed. File *paths* (`key_file`,
# `password_file`) stay: they are pointers, not secrets, and they help the
# owner verify that the profile points at the 0600 file.
_SECRET_KEYS = frozenset({
    "secret", "secrets", "password", "passwd", "token", "tokens", "api_key", "apikey",
    "access_key", "private_key", "client_secret", "cookie", "authorization", "credentials",
})
_KEY_SPLIT = re.compile(r"[^a-z0-9]+")


def config_to_dict(cfg: Config) -> dict[str, Any]:
    """Config -> plain JSON-compatible mapping in the input schema.

    The dump is an effective *profile*: it must load back through `config.parse`.
    Internal top-level fields (fallback/mini routes, the wait window) are nested
    under `[model]`, optional None sections are omitted, and A20 keeps
    `[limits].tokens` out of the output (the loader rejects it on input).
    """
    data = _plain(dataclasses.asdict(cfg))
    model = data.get("model")
    if isinstance(model, dict):
        for internal, section in (("fallback_model", "fallback"), ("mini_model", "mini"),
                                  ("architect_model", "architect"), ("editor_model", "editor")):
            value = data.pop(internal, None)
            if value is not None:
                model[section] = value
        wait = data.pop("model_wait_window_s", None)
        if wait is not None:
            model["wait_window_s"] = wait
    limits = data.get("limits")
    if isinstance(limits, dict):
        limits.pop("tokens", None)
    # S134-04: the dataclass keeps profiles under `model_profiles`; the input
    # schema names the section `[profiles.<name>]`, so the dump round-trips it.
    profiles = data.pop("model_profiles", None)
    if isinstance(profiles, dict) and profiles:
        data["profiles"] = profiles
    for optional in ("notify", "server", "owner"):
        if data.get(optional) is None:
            data.pop(optional, None)
    return data


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _secret_key(key: str, value: Any = None) -> bool:
    lowered = key.lower()
    if lowered.endswith("_file"):
        # Paths to 0600 secret files are pointers, not secret values; the owner
        # needs them to verify which file the profile uses.
        return False
    parts = [part for part in _KEY_SPLIT.split(lowered) if part]
    if lowered in _SECRET_KEYS:
        return True
    # Numeric/off values under a plural "*_tokens" key are budgets
    # (max_output_tokens, context_budget_tokens), not credentials: redacting
    # them would make the dump unparseable by the strict loader.
    if parts and parts[-1] == "tokens" and (not isinstance(value, str) or value.strip() == "off"):
        return False
    if parts and parts[-1] in _SECRET_KEYS:
        return True
    return any(part in {"password", "passwd", "secret", "token", "cookie", "authorization"}
               for part in parts)


def redact_config(value: Any, *, key: str = "") -> Any:
    """Recursively redact secret-looking keys and credential patterns in strings."""
    if isinstance(value, Mapping):
        return {
            str(item_key): (REDACTED if _secret_key(str(item_key), item_value) and item_value not in (None, "")
                            else redact_config(item_value, key=str(item_key)))
            for item_key, item_value in value.items()
        }
    if isinstance(value, list):
        return [redact_config(item, key=key) for item in value]
    if isinstance(value, str):
        return redact(value)
    return value


def effective_config(cfg: Config | None = None) -> dict[str, Any]:
    """Redacted effective profile as a JSON-compatible mapping."""
    return redact_config(config_to_dict(cfg or Config()))


def dump_json(cfg: Config | None = None) -> str:
    return json.dumps(effective_config(cfg), ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def dump_toml(cfg: Config | None = None) -> str:
    """Deterministic TOML rendering of the redacted effective profile.

    `None` means "off/unset" in this configuration, so the key is omitted (that
    is how the loader reads an absent key) and a short comment records it.
    """
    data = effective_config(cfg)
    lines: list[str] = ["# sqwidix effective configuration (secrets redacted)", ""]
    _toml_section(lines, [], data)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + "\n"


def _toml_section(lines: list[str], path: list[str], data: Mapping[str, Any]) -> None:
    scalars = {key: value for key, value in data.items() if not isinstance(value, Mapping)}
    tables = {key: value for key, value in data.items() if isinstance(value, Mapping)}
    if path:
        lines.append(f"[{'.'.join(path)}]")
    for key, value in scalars.items():
        if value is None:
            lines.append(f"# {key} = off")
        elif isinstance(value, list):
            lines.append(f"{key} = [{', '.join(_toml_value(item) for item in value)}]")
        elif isinstance(value, dict):
            continue
        else:
            lines.append(f"{key} = {_toml_value(value)}")
    if scalars:
        lines.append("")
    for key, value in tables.items():
        if not value:
            lines.append(f"[{'.'.join([*path, key])}]")
            lines.append("# (empty)")
            lines.append("")
            continue
        if any(isinstance(item, Mapping) for item in value.values()):
            # Nested tables (e.g. [verification.allowlist]) are rendered as
            # sub-sections; plain dicts of arrays stay inline below.
            lines.append(f"[{'.'.join([*path, key])}]")
            for item_key, item_value in value.items():
                if isinstance(item_value, Mapping):
                    # Inline nested table (e.g. a profile route); absent None keys
                    # mean "unset" in the loader and are omitted.
                    item_value = {k: v for k, v in item_value.items() if v is not None}
                lines.append(f"{item_key} = {_toml_value(item_value)}")
            lines.append("")
            continue
        _toml_section(lines, [*path, key], value)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{key} = {_toml_value(item)}" for key, item in value.items()) + "}"
    text = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{text}"'


__all__ = [
    "REDACTED",
    "config_to_dict",
    "dump_json",
    "dump_toml",
    "effective_config",
    "redact_config",
]
