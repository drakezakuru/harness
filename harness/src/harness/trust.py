"""S137-31: workspace trust gate для автономных режимов (goal/auto/spawn).

Автономный запуск (``--goal``, ``--auto-mode``, ``--unsafe-auto``) меняет файлы без
владельца в цикле. Поэтому он допускается только в рабочей папке, которую владелец
явно пометил доверенной.

Механизм минимальный и безопасный:

* хранилище — ``~/.sqwidix/trusted.toml`` (переопределяется ``SQWIDIX_TRUST_STORE``
  для тестов), формат ``version = 1`` + ``trusted = ["/abs/path", ...]``;
* файл обязан быть обычным файлом с правами **0600** (каталог — 0700); symlink,
  чужие права и повреждённый TOML считаются недоверием (fail-closed);
* доверие наследуется вложенными папками: доверенная ``/p`` покрывает ``/p/sub``;
* пометка — только явная: команда ``sqwidix trust allow <dir>`` или подтверждение
  владельца в интерактивном запуске; в non-interactive — ``permission_required`` и
  остановка до первого вызова модели.

Модуль — часть ядра: только стандартная библиотека, без продуктовых импортов.
"""

from __future__ import annotations

import json
import os
import stat
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from harness.atomic_write import atomic_write_text

TRUST_STORE_ENV = "SQWIDIX_TRUST_STORE"
TRUST_VERSION = 1
TRUST_STORE_NAME = "trusted.toml"
TRUST_DIR_NAME = ".sqwidix"
TRUST_FILE_MODE = 0o600
TRUST_DIR_MODE = 0o700
PERMISSION_REQUIRED = "permission_required"


class TrustStoreError(RuntimeError):
    """Хранилище доверия нельзя безопасно прочитать или записать."""


def default_trust_path(environ: dict[str, str] | None = None) -> Path:
    """Путь хранилища: env-override (тесты/изоляция), иначе ``~/.sqwidix/trusted.toml``."""
    env = os.environ if environ is None else environ
    override = env.get(TRUST_STORE_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / TRUST_DIR_NAME / TRUST_STORE_NAME


def canonical_workspace(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


@dataclass(frozen=True)
class TrustStatus:
    trusted: bool
    store: Path
    reason: str = ""


@dataclass(frozen=True)
class TrustDecision:
    allowed: bool
    trusted: bool
    reason: str = ""
    newly_trusted: bool = False


class TrustStore:
    """Минимальный TOML-реестр доверенных папок с проверкой прав 0600."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path).expanduser() if path is not None else default_trust_path()

    # --- чтение ---
    def _read(self) -> tuple[list[Path], str]:
        """Доверенные пути и причина недоверия (пустая строка — файл корректен)."""
        try:
            info = os.lstat(self.path)
        except FileNotFoundError:
            return [], f"хранилище доверия {self.path} не создано"
        except OSError as exc:
            return [], f"хранилище доверия {self.path} недоступно: {type(exc).__name__}"
        if not stat.S_ISREG(info.st_mode):
            return [], f"хранилище доверия {self.path} не обычный файл"
        if info.st_mode & 0o077:
            return [], f"права хранилища доверия {self.path} шире 0600"
        try:
            data = tomllib.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return [], f"хранилище доверия {self.path} не читается"
        except tomllib.TOMLDecodeError:
            return [], f"хранилище доверия {self.path} повреждено"
        if not isinstance(data, dict) or data.get("version") != TRUST_VERSION:
            return [], f"хранилище доверия {self.path} имеет неизвестный формат"
        entries = data.get("trusted")
        if not isinstance(entries, list) or any(not isinstance(item, str) or not item for item in entries):
            return [], f"хранилище доверия {self.path} содержит некорректный список доверенных папок"
        cleaned: list[Path] = []
        for item in entries:
            try:
                cleaned.append(canonical_workspace(item))
            except (OSError, RuntimeError):
                return [], f"хранилище доверия {self.path} содержит неразрешимый путь"
        return cleaned, ""

    def workspaces(self) -> tuple[Path, ...]:
        entries, _reason = self._read()
        return tuple(entries)

    def status(self, workspace: str | Path) -> TrustStatus:
        target = canonical_workspace(workspace)
        entries, reason = self._read()
        if any(target == entry or entry in target.parents for entry in entries):
            return TrustStatus(True, self.path)
        if not reason:
            reason = f"папка {target} отсутствует в {self.path}"
        return TrustStatus(False, self.path, reason)

    def is_trusted(self, workspace: str | Path) -> bool:
        return self.status(workspace).trusted

    # --- запись ---
    def trust(self, workspace: str | Path) -> Path:
        """Явно пометить папку доверенной; запись атомарная, файл 0600, каталог 0700."""
        target = canonical_workspace(workspace)
        entries, _reason = self._read()
        merged = {entry for entry in entries}
        merged.add(target)
        self._write(sorted(merged))
        return target

    def untrust(self, workspace: str | Path) -> bool:
        target = canonical_workspace(workspace)
        entries, _reason = self._read()
        kept = [entry for entry in entries if entry != target]
        if len(kept) == len(entries):
            return False
        self._write(kept)
        return True

    def _write(self, entries: Iterable[Path]) -> None:
        from harness.atomic_write import atomic_write_text

        parent = self.path.parent
        try:
            existed = parent.exists()
            parent.mkdir(parents=True, exist_ok=True, mode=TRUST_DIR_MODE)
            if parent.is_symlink() or not parent.is_dir():
                raise TrustStoreError(f"каталог доверия {parent} не является обычным каталогом")
            if not existed:
                # Только созданный нами каталог: чужой (например, /tmp при env-override)
                # не переставляем, иначе можно сломать соседние файлы.
                os.chmod(parent, TRUST_DIR_MODE)
        except OSError as exc:
            raise TrustStoreError(f"не удалось подготовить каталог доверия {parent}: {type(exc).__name__}") from None
        body = ["version = " + str(TRUST_VERSION), "trusted = ["]
        body.extend(f"  {json.dumps(str(entry), ensure_ascii=False)}," for entry in entries)
        body.append("]")
        try:
            atomic_write_text(self.path, "\n".join(body) + "\n", mode=TRUST_FILE_MODE, create_parents=True)
        except OSError as exc:
            raise TrustStoreError(f"не удалось записать хранилище доверия {self.path}: {type(exc).__name__}") from None


def evaluate_workspace_trust(
    workspace: str | Path,
    *,
    interactive: bool,
    confirm: Callable[[str], bool] | None,
    store: TrustStore | None = None,
) -> TrustDecision:
    """Решение gate: доверенная папка проходит; иначе — подтверждение или отказ.

    ``permission_required`` возвращается и в non-interactive, и при отказе владельца:
    автономный запуск не начинается, модель не вызывается.
    """
    store = store or TrustStore()
    status = store.status(workspace)
    if status.trusted:
        return TrustDecision(True, True)
    if not interactive or confirm is None:
        return TrustDecision(False, False,
                             f"{PERMISSION_REQUIRED}: рабочая папка {canonical_workspace(workspace)} не помечена "
                             f"доверенной ({status.reason}); автономный режим остановлен. "
                             f"Пометьте: sqwidix trust allow {canonical_workspace(workspace)}")
    question = (
        f"Рабочая папка {canonical_workspace(workspace)} не помечена доверенной ({status.reason}). "
        "Автономный режим будет менять файлы без подтверждения каждого действия. "
        "Доверить и запомнить? [y/N] "
    )
    try:
        approved = bool(confirm(question))
    except (EOFError, OSError):
        approved = False
    if not approved:
        return TrustDecision(False, False,
                             f"{PERMISSION_REQUIRED}: владелец не подтвердил доверие рабочей папке "
                             f"{canonical_workspace(workspace)}; автономный режим остановлен")
    try:
        store.trust(workspace)
    except TrustStoreError as exc:
        return TrustDecision(False, False, f"{PERMISSION_REQUIRED}: {exc}; автономный режим остановлен")
    return TrustDecision(True, True, newly_trusted=True)
