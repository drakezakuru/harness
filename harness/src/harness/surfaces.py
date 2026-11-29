"""Harness-first surface contract: the product is the harness, not a dashboard.

CLI and TUI are the primary, in-tree surfaces (the Hermes/Claude Code/Codex model).
The optional web viewer is thin, secondary and never a default. The large
SwarmDeck fleet panel is an internal/private tool and is not part of the OSS tree.

The module is pure: standard library only, no backend imports, no I/O, no secrets.
Validation errors are short codes so untrusted input is never echoed back.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

PRODUCT = "harness"
MANIFEST_FORMAT = "harness-surfaces-v1"


class SurfaceError(ValueError):
    """Fail-closed contract rejection; ``args[0]`` is a short machine-readable code."""


class SurfaceKind(str, Enum):
    CLI = "cli"
    TUI = "tui"
    WEB = "web"
    PANEL = "panel"


class SurfaceTier(str, Enum):
    PRIMARY = "primary"
    OPTIONAL = "optional"
    INTERNAL = "internal"


CAPABILITIES: frozenset[str] = frozenset({
    "run", "chat", "resume", "steer", "status", "review", "sync", "doctor",
    "sessions", "parity", "server-control", "fleet-inventory", "keys", "finance",
})
PRIMARY_CAPABILITIES: frozenset[str] = frozenset({
    "run", "chat", "resume", "steer", "status", "review", "sync", "doctor",
    "sessions", "parity", "server-control",
})
WEB_CAPABILITIES: frozenset[str] = frozenset({"status", "review", "steer"})
PANEL_CAPABILITIES: frozenset[str] = frozenset({
    "status", "review", "sessions", "fleet-inventory", "keys", "finance", "server-control",
})
PRIVATE_PATH_COMPONENTS: frozenset[str] = frozenset({"panel", "swarmdeck-panel", "fleet-panel", "keyscan"})


@dataclass(frozen=True, slots=True)
class Surface:
    kind: SurfaceKind
    name: str
    tier: SurfaceTier
    entrypoint: str
    capabilities: frozenset[str]
    in_oss: bool
    origin: str = "core"

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "name": self.name,
            "tier": self.tier.value,
            "entrypoint": self.entrypoint,
            "capabilities": sorted(self.capabilities),
            "in_oss": self.in_oss,
            "origin": self.origin,
        }


CLI_SURFACE = Surface(
    kind=SurfaceKind.CLI,
    name="harness-cli",
    tier=SurfaceTier.PRIMARY,
    entrypoint="harness run",
    capabilities=PRIMARY_CAPABILITIES,
    in_oss=True,
)
TUI_SURFACE = Surface(
    kind=SurfaceKind.TUI,
    name="harness-tui",
    tier=SurfaceTier.PRIMARY,
    entrypoint="harness chat",
    capabilities=PRIMARY_CAPABILITIES,
    in_oss=True,
)
WEB_SURFACE = Surface(
    kind=SurfaceKind.WEB,
    name="harness-web",
    tier=SurfaceTier.OPTIONAL,
    entrypoint="optional://harness/web",
    capabilities=WEB_CAPABILITIES,
    in_oss=True,
)
PANEL_SURFACE = Surface(
    kind=SurfaceKind.PANEL,
    name="swarmdeck-panel",
    tier=SurfaceTier.INTERNAL,
    entrypoint="internal://swarmdeck/panel",
    capabilities=PANEL_CAPABILITIES,
    in_oss=False,
    origin="external",
)
SURFACES: tuple[Surface, ...] = (CLI_SURFACE, TUI_SURFACE, WEB_SURFACE, PANEL_SURFACE)
DEFAULT_SURFACE = TUI_SURFACE

_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


def _enum(value: object, enum_type: type[Enum], code: str) -> Any:
    if not isinstance(value, enum_type):
        raise SurfaceError(code)
    return value


def _text(value: object, code: str, limit: int = 128) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise SurfaceError(code)
    return value


def validate_surface(surface: Surface) -> None:
    """Enforce the tier of each kind and the OSS boundary; raise SurfaceError on drift."""
    if not isinstance(surface, Surface):
        raise SurfaceError("surface_type")
    kind = _enum(surface.kind, SurfaceKind, "kind")
    tier = _enum(surface.tier, SurfaceTier, "tier")
    name = _text(surface.name, "name", 64)
    if any(character not in _NAME_CHARS for character in name):
        raise SurfaceError("name_chars")
    _text(surface.entrypoint, "entrypoint")
    if not isinstance(surface.in_oss, bool):
        raise SurfaceError("in_oss_type")
    origin = _text(surface.origin, "origin", 64)
    if not isinstance(surface.capabilities, frozenset) or not surface.capabilities <= CAPABILITIES:
        raise SurfaceError("capabilities")
    if kind in (SurfaceKind.CLI, SurfaceKind.TUI):
        if tier is not SurfaceTier.PRIMARY or not surface.in_oss or origin != "core":
            raise SurfaceError("primary_contract")
        if surface.capabilities != PRIMARY_CAPABILITIES:
            raise SurfaceError("primary_capabilities")
    elif kind is SurfaceKind.WEB:
        if tier is not SurfaceTier.OPTIONAL or not surface.in_oss or origin != "core":
            raise SurfaceError("web_contract")
        if not surface.capabilities <= WEB_CAPABILITIES:
            raise SurfaceError("web_must_be_thin")
    elif tier is not SurfaceTier.INTERNAL or surface.in_oss or origin != "external":
        raise SurfaceError("panel_contract")


def parse_surface(value: Mapping[str, Any]) -> Surface:
    """Build a validated Surface from a JSON-like mapping, without leaking values."""
    if not isinstance(value, Mapping):
        raise SurfaceError("surface_type")
    try:
        surface = Surface(
            kind=SurfaceKind(str(value["kind"])),
            name=value["name"],
            tier=SurfaceTier(str(value["tier"])),
            entrypoint=value["entrypoint"],
            capabilities=frozenset(value["capabilities"]),
            in_oss=value["in_oss"],
            origin=value.get("origin", "core"),
        )
    except (KeyError, TypeError, ValueError):
        raise SurfaceError("surface_shape") from None
    validate_surface(surface)
    return surface


def assert_surface_mix(surfaces: Sequence[Surface]) -> None:
    """Check set-level invariants independently of per-kind validation."""
    by_kind = {surface.kind: surface for surface in surfaces}
    if len(by_kind) != len(surfaces) or set(by_kind) != set(SurfaceKind):
        raise SurfaceError("kind_set")
    primary = [surface for surface in surfaces if surface.tier is SurfaceTier.PRIMARY]
    if {surface.kind for surface in primary} != {SurfaceKind.CLI, SurfaceKind.TUI}:
        raise SurfaceError("primary_kinds")
    if by_kind[SurfaceKind.WEB].tier is not SurfaceTier.OPTIONAL:
        raise SurfaceError("web_not_secondary")
    if by_kind[SurfaceKind.PANEL].in_oss:
        raise SurfaceError("panel_in_oss")


def assert_harness_first(surfaces: Sequence[Surface] = SURFACES) -> None:
    """Require exactly one CLI/TUI primary pair, an optional thin web, and a private panel."""
    for surface in surfaces:
        validate_surface(surface)
    assert_surface_mix(surfaces)


def primary_surfaces(surfaces: Sequence[Surface] = SURFACES) -> tuple[Surface, ...]:
    return tuple(surface for surface in surfaces if surface.tier is SurfaceTier.PRIMARY)


def oss_surfaces(surfaces: Sequence[Surface] = SURFACES) -> tuple[Surface, ...]:
    return tuple(surface for surface in surfaces if surface.in_oss)


def primary_entrypoints(surfaces: Sequence[Surface] = SURFACES) -> tuple[str, ...]:
    return tuple(surface.entrypoint for surface in primary_surfaces(surfaces))


def default_entrypoint() -> str:
    return DEFAULT_SURFACE.entrypoint


def assert_cli_exposes(commands: Sequence[str]) -> None:
    """Check that the real CLI parser exposes both primary entry commands."""
    if not {"run", "chat"} <= set(commands):
        raise SurfaceError("cli_missing_primary")


def assert_no_panel_in_oss_paths(paths: Sequence[str]) -> None:
    """Reject private panel paths from an OSS tree; synthetic or relative POSIX paths."""
    for raw in paths:
        if not isinstance(raw, str) or not raw or "\\" in raw:
            raise SurfaceError("oss_path")
        components = [part for part in raw.split("/") if part and part != "."]
        if ".." in components or any(part in PRIVATE_PATH_COMPONENTS for part in components):
            raise SurfaceError("panel_in_oss_path")


def surface_manifest() -> dict[str, Any]:
    assert_harness_first()
    return {
        "format": MANIFEST_FORMAT,
        "product": PRODUCT,
        "default_entrypoint": default_entrypoint(),
        "surfaces": [surface.as_dict() for surface in SURFACES],
    }


def format_manifest(manifest: Mapping[str, Any] | None = None) -> str:
    """Compact human-readable table for the CLI; no network and no secrets."""
    doc = dict(manifest or surface_manifest())
    lines = [
        f"продукт: {doc['product']} — CLI/TUI ядро; web — опциональный тонкий просмотр; панель — приватный fleet view вне OSS.",
        f"формат: {doc['format']} | основной вход: {doc['default_entrypoint']}",
    ]
    for item in doc["surfaces"]:
        scope = "in OSS" if item["in_oss"] else "вне OSS"
        lines.append(
            f"{item['tier']:<8} {item['kind']:<5} {item['entrypoint']:<26} {scope} ({item['origin']})"
        )
    return "\n".join(lines)
