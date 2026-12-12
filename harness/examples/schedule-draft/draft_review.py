# SPDX-License-Identifier: MIT
"""Offline metadata review for S138-09. No recurrence expansion or task payloads."""

from dataclasses import dataclass
import re


_DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_FIELDS = {"enabled", "rrule", "tzid", "budget"}
_LIMITS = {"seconds", "steps", "cycles"}


@dataclass(frozen=True, slots=True)
class Draft:
    """A valid draft is still inactive. Neither delivery nor execution is defined."""

    rrule: str
    tzid: str
    seconds: int | None
    steps: int | None


@dataclass(frozen=True, slots=True)
class Review:
    draft: Draft | None
    issues: tuple[str, ...]

    @property
    def status(self) -> str:
        return "invalid" if self.draft is None else "draft-off"


def _rule(value: object) -> str | None:
    # RFC 5545 §3.3.10, deliberately limited to two frequencies. The longest
    # supported value is FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR,SA,SU.
    if type(value) is not str or len(value) > 38 or not value.isascii():
        return None
    rule = value.upper()
    if rule in {"FREQ=DAILY", "FREQ=WEEKLY"}:
        return rule
    prefix = "FREQ=WEEKLY;BYDAY="
    if not rule.startswith(prefix):
        return None
    days = rule[len(prefix):].split(",")
    if len(days) != len(set(days)) or any(day not in _DAYS for day in days):
        return None
    return prefix + ",".join(day for day in _DAYS if day in days)


def _known_zone(value: object, zones: frozenset[str]) -> bool:
    # No filesystem lookup or environment-derived default; names are case-sensitive.
    return (type(value) is str
            and re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", value) is not None
            and value not in {"localtime", "posixrules"}
            and not value.startswith(("right/", "posix/"))
            and value in zones)


def review(data: object, *, zones: frozenset[str]) -> Review:
    """Validate decoded metadata against a trusted local IANA name snapshot.

    The input is neither modified nor copied into errors. Unknown fields including
    commands and undeclared limits are not passed through. No partial result.
    """
    if type(data) is not dict:
        return Review(None, ("draft.object",))
    errors = []
    if data.keys() - _FIELDS:
        errors.append("draft.unknown-field")
    if data.get("enabled", False) is not False:
        errors.append("draft.must-be-off")
    rule = _rule(data.get("rrule"))
    if rule is None:
        errors.append("rrule.unsupported")
    zone = data.get("tzid")
    if not _known_zone(zone, zones):
        errors.append("tzid.unknown")
    budget = data.get("budget")
    if type(budget) is not dict or not budget:
        errors.append("budget.required")
    else:
        if budget.keys() - _LIMITS:
            errors.append("budget.unknown-limit")
        if "steps" in budget and "cycles" in budget:
            errors.append("budget.duplicate-steps")
        if any(type(n) is not int or n <= 0 for n in budget.values()):
            errors.append("budget.positive-integers")
    if errors:
        return Review(None, tuple(errors))
    return Review(Draft(rule, zone, budget.get("seconds"),
                        budget.get("steps", budget.get("cycles"))), ())
