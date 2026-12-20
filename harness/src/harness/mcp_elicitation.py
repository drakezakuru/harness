"""MCP 2026 Elicitation (Form/URL routed via `confirm.request`) and stateless `resources/subscribe`.

Pure Python standard library only.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ElicitationRequest:
    mode: str  # "form" | "url"
    prompt: str
    schema: dict[str, Any]
    target_url: str | None = None

    def to_confirm_payload(self) -> dict[str, Any]:
        """Map elicitation into the existing fail-closed `confirm.request` contract."""
        return {
            "kind": "mcp_elicitation",
            "mode": self.mode,
            "prompt": self.prompt,
            "schema": dict(self.schema),
            **({"target_url": self.target_url} if self.target_url else {}),
        }


def validate_elicitation(raw: Mapping[str, Any]) -> ElicitationRequest:
    mode = str(raw.get("mode", "")).lower()
    if mode not in ("form", "url"):
        raise ValueError(f"unsupported elicitation mode: {mode!r}")
    prompt = str(raw.get("prompt", "")).strip()
    if not prompt:
        raise ValueError("elicitation prompt must be non-empty")
    schema = raw.get("schema")
    if not isinstance(schema, Mapping):
        raise ValueError("elicitation schema must be a mapping")
    target_url = raw.get("target_url")
    if mode == "url":
        if not isinstance(target_url, str) or not target_url.startswith(("https://", "http://")):
            raise ValueError("url elicitation requires an http(s) target_url")
    return ElicitationRequest(
        mode=mode,
        prompt=prompt,
        schema=dict(schema),
        target_url=str(target_url) if target_url is not None else None,
    )


class StatelessResourceSubscriptions:
    """Tracks URI subscriptions without retaining server-side secret state."""

    def __init__(self) -> None:
        self._subs: set[str] = set()

    def subscribe(self, uri: str) -> None:
        if not uri or "://" not in uri:
            raise ValueError(f"invalid resource URI: {uri!r}")
        self._subs.add(uri)

    def unsubscribe(self, uri: str) -> None:
        self._subs.discard(uri)

    def list_uris(self) -> list[str]:
        return sorted(self._subs)


__all__ = ["ElicitationRequest", "StatelessResourceSubscriptions", "validate_elicitation"]
