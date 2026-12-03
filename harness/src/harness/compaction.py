"""Контекстное сжатие (compaction) длинных сессий с сохранением стабильного системного префикса.

Паттерн OpenCode / Goose / Hermes:
- `messages[0]` (stable system prefix) никогда не изменяется, чтобы не сбивать KV-prefix cache.
- Последние `keep_recent` сообщений сохраняются дословно.
- Промежуточная история сворачивается в компактное summary-сообщение при превышении `max_chars`.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CompactionResult:
    messages: list[dict[str, str]]
    compacted: bool
    dropped_count: int
    chars_before: int
    chars_after: int


def _total_chars(messages: list[dict[str, str]]) -> int:
    return sum(len(m.get("content", "")) for m in messages)


def compact_messages(
    messages: list[dict[str, str]],
    *,
    max_chars: int = 24_000,
    keep_recent: int = 6,
    summary_item_chars: int = 160,
) -> CompactionResult:
    """Сжать историю, сохраняя `messages[0]` (если это system) и последние `keep_recent` сообщений."""
    chars_before = _total_chars(messages)
    if chars_before <= max_chars or len(messages) <= keep_recent + 2:
        return CompactionResult(list(messages), False, 0, chars_before, chars_before)

    has_system = bool(messages and messages[0].get("role") == "system")
    head = [messages[0]] if has_system else []
    body = messages[1:] if has_system else messages

    if len(body) <= keep_recent:
        return CompactionResult(list(messages), False, 0, chars_before, chars_before)

    middle = body[:-keep_recent]
    tail = body[-keep_recent:]

    bullets: list[str] = []
    for idx, msg in enumerate(middle, start=1):
        role = msg.get("role", "user")
        snippet = " ".join(msg.get("content", "").split())
        if len(snippet) > summary_item_chars:
            snippet = snippet[: summary_item_chars - 1] + "…"
        bullets.append(f"{idx}. [{role}] {snippet}")

    summary_msg = {
        "role": "user",
        "content": f"[Сжатая история: {len(middle)} ранних сообщений]\n" + "\n".join(bullets),
    }
    compacted_msgs = [*head, summary_msg, *tail]
    chars_after = _total_chars(compacted_msgs)
    return CompactionResult(compacted_msgs, True, len(middle), chars_before, chars_after)


def emergency_compact(messages: list[dict[str, str]], *, keep_groups: int = 5) -> CompactionResult:
    """Force emergency keep-5 compaction on `prompt_too_long` (400/413), preserving `stable` and `context`."""
    chars_before = _total_chars(messages)
    has_system = bool(messages and messages[0].get("role") == "system")
    head_end = 1 if has_system else 0
    if len(messages) > head_end and "<untrusted_content" in messages[head_end].get("content", ""):
        head_end += 1
    head = list(messages[:head_end])
    body = list(messages[head_end:])
    if len(body) <= keep_groups:
        return CompactionResult(list(messages), False, 0, chars_before, chars_before)
    middle = body[:-keep_groups]
    tail = body[-keep_groups:]
    summary_msg = {
        "role": "user",
        "content": f"[Экстренное сжатие: свёрнуто {len(middle)} ранних сообщений; последние {len(tail)} сохранены]",
    }
    compacted_msgs = [*head, summary_msg, *tail]
    return CompactionResult(compacted_msgs, True, len(middle), chars_before, _total_chars(compacted_msgs))
