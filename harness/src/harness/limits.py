"""Лимиты и расход (контракт, раздел 8). `None` — выключено (по умолчанию все, кроме `max_depth`).

Мягкие (`steps`, `minutes`, `usd`): финальный ход и отчёт `partial`.
Жёсткий (`hard_usd`): остановка сразу, независимо от `usd` (T-33).

Бюджет до вызова (L8-BUDGET-PRE): `tokens`, `seconds`, `cycles` проверяются ДО каждого
вызова модели функцией `decide`. Превышение — отказ с кодом, а не пост-фактум запись.
Доллары (`usd`/`hard_usd`) остаются справочными: физический бюджет — токены, wall-clock
и циклы review→fix. Расход детей входит в общий бюджет дерева (`Budget` делится через
`Shared`), а лимит ребёнка не отбрасывается: `child_limits` берёт строгий минимум по
каждому измерению."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass


def finite_limit(value: object) -> bool:
    """Годен ли лимит к проверке: bool — не лимит, float обязан быть конечным.

    Целые Python произвольной точности: `math.isfinite` на них вызывает
    OverflowError (например, `10**400`), поэтому к int он не применяется.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def bad_limit(limits: Limits) -> str | None:
    """Имя первого негодного лимита: nan/inf/bool/нечисло не отключают бюджет молча."""
    for name in ("steps", "minutes", "usd", "hard_usd", "max_children", "tokens", "seconds", "cycles",
                 "protocol_errors", "repeated_actions", "repeated_actions_read_only",
                 "no_progress_steps", "no_progress_read_only_steps", "denied_in_row"):
        value = getattr(limits, name)
        if value is not None and not finite_limit(value):
            return name
    if not finite_limit(limits.max_depth):
        return "max_depth"
    return None


@dataclass(frozen=True)
class Limits:
    steps: int | None = None
    minutes: float | None = None
    usd: float | None = None
    hard_usd: float | None = None
    max_children: int | None = None
    max_depth: int = 3
    # A20: a token budget is not an input surface anymore (config/spawn reject it).
    # The field survives only for persisted session-state compatibility; it is never
    # set from configuration and stays None.
    tokens: int | None = None
    seconds: float | None = None
    cycles: int | None = None
    # S136-07: stop threshold for consecutive protocol errors (default 5, range 3..10).
    protocol_errors: int = 5
    # S135-17: identical consecutive action.key() count that raises a protocol error.
    repeated_actions: int = 3
    # W047-02: optional override for consecutive identical read-only actions.
    repeated_actions_read_only: int | None = None
    # S139-11: consecutive steps without a file change or a new tool result.
    # These are cycle guards, not token budgets (A20).
    no_progress_steps: int = 8
    # W047-02: optional override for read-only/plan cycles (None -> max(no_progress_steps * 2, 16)).
    no_progress_read_only_steps: int | None = None
    # W045-05: --non-interactive — отказов жёсткого пола подряд до остановки `permission_required`
    # (меньше — отказ возвращается модели наблюдением `denied: …`, действие не исполняется).
    denied_in_row: int = 2


def effective_no_progress_steps(limits: Limits, phase: str | None = None) -> int:
    """W047-02: separate stagnation threshold for read-only/plan cycles vs build."""
    base = max(1, int(limits.no_progress_steps))
    if phase in ("plan", "read_only"):
        if limits.no_progress_read_only_steps is not None:
            return max(1, int(limits.no_progress_read_only_steps))
        return max(base * 2, 16)
    return base


def effective_repeated_actions(limits: Limits, *, read_only: bool = False) -> int:
    """W047-02: optional separate repeat threshold for read-only vs mutating calls."""
    if read_only and limits.repeated_actions_read_only is not None:
        return max(2, int(limits.repeated_actions_read_only))
    return max(2, int(limits.repeated_actions))


def parse_physical_limits(raw: object) -> Limits:
    """Parse limits supplied at an external task or spawn boundary."""
    if isinstance(raw, dict) and "tokens" in raw:
        raise ValueError("invalid physical budget: tokens (A20: ограничивают время и шаги, не токены)")
    if not isinstance(raw, dict) or raw.keys() - {"seconds", "cycles", "steps"}:
        raise ValueError("invalid physical budget")
    for name, value in raw.items():
        if name == "seconds":
            try:
                valid = finite_limit(value) and math.isfinite(value) and value > 0
            except OverflowError:
                valid = False
        else:
            valid = type(value) is int and value > 0
        if not valid:
            raise ValueError(f"invalid physical budget: {name}")
    return Limits(**raw)


class Budget:
    """Общий счётчик расхода и времени: делится между родителем и детьми.

    Токены и циклы — физический расход дерева; деньги справочны. Все счётчики
    потокобезопасны: дети работают в отдельных потоках и пишут в тот же объект."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, *, elapsed_prior: float = 0.0, usd: float = 0.0,
                  tokens_prior: int = 0, cycles_prior: int = 0, unknown_prior: int = 0) -> None:
        self._clock, self._start, self._prior = clock, clock(), elapsed_prior
        self._usd = usd
        self._tokens_in, self._tokens_out = tokens_prior, 0
        self._cycles = cycles_prior
        self._reserved_cycles = 0
        self._unknown = unknown_prior
        self._lock = threading.Lock()
        # Separate from the counters lock: admission and settlement share a single
        # turn across local children, without holding the counters lock over I/O.
        self.model_turn = threading.Lock()

    def note_unknown(self) -> None:
        with self._lock:
            self._unknown += 1

    @property
    def unknown_calls(self) -> int:
        with self._lock:
            return self._unknown

    def add_usd(self, amount: float) -> None:
        with self._lock:
            self._usd += amount

    @property
    def usd(self) -> float:
        with self._lock:
            return self._usd

    def add_tokens(self, tokens_in: int, tokens_out: int) -> None:
        with self._lock:
            self._tokens_in += tokens_in
            self._tokens_out += tokens_out

    @property
    def tokens_in(self) -> int:
        with self._lock:
            return self._tokens_in

    @property
    def tokens_out(self) -> int:
        with self._lock:
            return self._tokens_out

    @property
    def tokens_total(self) -> int:
        with self._lock:
            return self._tokens_in + self._tokens_out

    def add_cycle(self) -> None:
        """Один потреблённый итог детей = цикл review→fix (сторона L8-BUDGET-PRE, перенесена при слиянии)."""
        with self._lock:
            self._cycles += 1

    def reserve_cycle(self, limit: int | None) -> bool:
        """Reserve one round without blocking calls belonging to that round."""
        with self._lock:
            if limit is not None and self._cycles + self._reserved_cycles >= limit:
                return False
            self._reserved_cycles += 1
            return True

    def settle_cycle(self) -> None:
        with self._lock:
            self._reserved_cycles -= 1
            self._cycles += 1

    def release_cycle(self) -> None:
        """Return an unused round reservation; no child effect has begun."""
        with self._lock:
            if self._reserved_cycles <= 0:
                raise RuntimeError("cycle reservation was not held")
            self._reserved_cycles -= 1

    @property
    def cycles(self) -> int:
        with self._lock:
            return self._cycles

    def elapsed_s(self) -> float:
        return self._prior + (self._clock() - self._start)


@dataclass(frozen=True)
class LimitHit:
    kind: str  # hard_usd | steps | minutes | usd
    hard: bool
    detail: str


def check(limits: Limits, steps: int, budget: Budget) -> LimitHit | None:
    """Исчерпан ли какой-либо лимит. Первым проверяется жёсткий потолок.

    Негодный лимит (nan/inf/bool/нечисло) — тоже жёсткая остановка: сравнение с nan
    всегда ложно, и такой лимит молча разрешал бы и финальный ход модели."""
    bad = bad_limit(limits)
    if bad is not None:
        value = getattr(limits, bad)
        return LimitHit("invalid_limit", True, f"некорректный лимит {bad}={value!r}: бюджет не может быть проверен")
    if limits.hard_usd is not None and budget.usd >= limits.hard_usd:
        return LimitHit("hard_usd", True, f"жёсткий потолок {limits.hard_usd} USD достигнут (потрачено {budget.usd:.4f})")
    if limits.steps is not None and steps >= limits.steps:
        return LimitHit("steps", False, f"лимит шагов {limits.steps} исчерпан")
    if limits.minutes is not None and budget.elapsed_s() >= limits.minutes * 60:
        return LimitHit("minutes", False, f"лимит времени {limits.minutes} мин исчерпан")
    if limits.usd is not None and budget.usd >= limits.usd:
        return LimitHit("usd", False, f"лимит денег {limits.usd} USD исчерпан (потрачено {budget.usd:.4f})")
    return None


@dataclass(frozen=True)
class BudgetDecision:
    """Решение до вызова модели. `verdict`: run | later | cheaper | deny.

    run — бюджет позволяет вызов; later — окно wall-clock исчерпано (можно возобновить
    позже); cheaper — токены исчерпаны (продолжение только дешевле/с новым бюджетом);
    deny — потолок циклов review→fix (жёсткий отказ). Любой не-run — отказ с `code`
    ДО отправки запроса."""

    verdict: str
    code: str | None
    detail: str


def decide(limits: Limits, budget: Budget) -> BudgetDecision:
    """Проверка бюджета ДО вызова модели: циклы, токены, wall-clock. Доллары справочны.

    Порядок: сначала потолок циклов (зацикленный job не должен крутить review→fix),
    затем токены, затем время. Превышение любого измерения — отказ с кодом; вызов
    модели не делается. Любой негодный лимит (nan/inf/bool/нечисло, включая legacy
    мягкие) тоже отказ: иначе сравнение с ним всегда ложно и лимит молча отключается
    (fail-open)."""
    bad = bad_limit(limits)
    if bad is not None:
        value = getattr(limits, bad)
        return BudgetDecision("deny", "invalid_limit",
                              f"некорректный лимит {bad}={value!r}: бюджет не может быть проверен")
    if limits.cycles is not None and budget.cycles >= limits.cycles:
        return BudgetDecision("deny", "cycles_exhausted",
                              f"потолок циклов review→fix {limits.cycles} исчерпан (пройдено {budget.cycles})")
    if limits.tokens is not None and budget.tokens_total >= limits.tokens:
        return BudgetDecision("cheaper", "tokens_exhausted",
                              f"бюджет токенов {limits.tokens} исчерпан (потрачено {budget.tokens_total})")
    if limits.tokens is not None and budget.unknown_calls:
        return BudgetDecision("deny", "tokens_unknown", "остаток токенов неизвестен: нет полного usage")
    if limits.seconds is not None and budget.elapsed_s() >= limits.seconds:
        return BudgetDecision("later", "seconds_exhausted",
                              f"бюджет времени {limits.seconds} с исчерпан (прошло {budget.elapsed_s():.1f} с)")
    return BudgetDecision("run", None, "")


def _stricter(a: float | None, b: float | None) -> float | None:
    """Строгий минимум двух лимитов: `None` не отбрасывает заданный, негодный — не теряется.

    `min(10, nan)` возвращает 10 и молча выбрасывает сломанный лимит ребёнка: ребёнок
    получал бы чужой бюджет и делал вызов модели. Негодное значение сохраняется, чтобы
    `decide`/`check` отказали с кодом до вызова."""
    if a is None:
        return b
    if b is None:
        return a
    if not finite_limit(a):
        return a
    if not finite_limit(b):
        return b
    return min(a, b)


def child_limits(parent: Limits, child: Limits | None) -> Limits:
    """Эффективные лимиты ребёнка: строгий минимум по каждому измерению.

    Лимит ребёнка не может быть тихо отброшен: если ребёнок задал более строгий
    потолок, он действует; лимит родителя тоже сохраняется. `None` у одного не
    отменяет заданный лимит другого. Глубина — минимум (ребёнок не глубже родителя)."""
    if child is None or bad_limit(parent) is not None:
        return parent
    if bad_limit(child) is not None:
        # Сломанный лимит ребёнка не смешивается с родительскими: отказ до вызова.
        return child
    return Limits(
        steps=_stricter(parent.steps, child.steps),
        minutes=_stricter(parent.minutes, child.minutes),
        usd=_stricter(parent.usd, child.usd),
        hard_usd=_stricter(parent.hard_usd, child.hard_usd),
        max_children=_stricter(parent.max_children, child.max_children),
        max_depth=min(parent.max_depth, child.max_depth),
        tokens=_stricter(parent.tokens, child.tokens),
        seconds=_stricter(parent.seconds, child.seconds),
        cycles=_stricter(parent.cycles, child.cycles),
        protocol_errors=min(parent.protocol_errors, child.protocol_errors),
        repeated_actions=min(parent.repeated_actions, child.repeated_actions),
        repeated_actions_read_only=_stricter(parent.repeated_actions_read_only, child.repeated_actions_read_only),
        no_progress_steps=min(parent.no_progress_steps, child.no_progress_steps),
        no_progress_read_only_steps=_stricter(parent.no_progress_read_only_steps, child.no_progress_read_only_steps),
        denied_in_row=min(parent.denied_in_row, child.denied_in_row),
    )
