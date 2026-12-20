"""Isolated UI self-test subagent spec (`--workers=1`) and screenshot-diff helper with cached semantic targets.

Pure Python standard library only.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field


@dataclass(frozen=True)
class UiSelfTestConfig:
    spec_path: str
    workers: int = 1
    isolated: bool = True

    def __post_init__(self) -> None:
        if self.workers != 1:
            raise ValueError("UI self-test must run with workers=1 to protect 14 GiB RAM")

    def build_argv(self) -> list[str]:
        return ["npx", "playwright", "test", self.spec_path, "--workers=1"]


@dataclass
class SemanticTargetCache:
    """Caches selector/role semantic targets and detects screenshot byte-digest drift."""

    targets: dict[str, str] = field(default_factory=dict)
    digests: dict[str, str] = field(default_factory=dict)

    def remember_target(self, key: str, selector: str) -> None:
        self.targets[key] = selector

    def check_screenshot_diff(self, key: str, png_bytes: bytes) -> tuple[bool, str]:
        digest = hashlib.sha256(png_bytes).hexdigest()
        prev = self.digests.get(key)
        self.digests[key] = digest
        if prev is None:
            return False, digest
        return prev != digest, digest


__all__ = ["SemanticTargetCache", "UiSelfTestConfig"]
