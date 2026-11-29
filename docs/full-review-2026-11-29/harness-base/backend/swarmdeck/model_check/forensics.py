"""K1 (ПЛАН-ПРОВЕРКИ-КЛЮЧЕЙ): отпечаток токенайзера по разнице числа токенов на пробных строках и арифметика скрытого префикса.

Чистые функции без сети и БД; результат — приблизительная сверка, а не доказательство backend."""


def deltas(counts: dict[str, int], base: int) -> dict[str, int]:
    """Subtract *base* from every probe-string counter.

    Negative deltas are kept: a probe may tokenize into fewer tokens than
    *base*.  The input mapping is not modified.
    """
    return {probe: count - base for probe, count in counts.items()}


def match_score(
    model_deltas: dict[str, int],
    candidate_deltas: dict[str, int],
) -> tuple[int, int]:
    """Compare two delta maps over their common probe strings.

    Returns ``(matches, common)``: how many common probes have exactly equal
    deltas, and how many common probes there are in total.
    """
    common = model_deltas.keys() & candidate_deltas.keys()
    matches = sum(1 for key in common if model_deltas[key] == candidate_deltas[key])
    return matches, len(common)


def rank_candidates(
    model_deltas: dict[str, int],
    candidates: dict[str, dict[str, int]],
) -> list[tuple[str, int, int]]:
    """Rank candidate tokenizers against the model deltas.

    Returns ``(name, matches, common)`` tuples sorted by the number of exact
    matches (descending), ties broken by name (ascending).
    """
    rows = [
        (name, *match_score(model_deltas, candidate))
        for name, candidate in candidates.items()
    ]
    rows.sort(key=lambda row: (-row[1], row[0]))
    return rows


def verdict(
    rank: list[tuple[str, int, int]],
    control_ok: bool,
    min_total: int = 20,
    min_ratio: float = 0.9,
) -> str:
    """Decide whether a ranking identifies the tokenizer.

    * ``'inconclusive'`` — the control check failed, the ranking is empty,
      or the top candidate shares fewer than *min_total* probe strings.
    * ``'match:<name>'`` — the top candidate matches at least *min_ratio*
      of the common probes and leads the runner-up by at least 5 exact
      matches (a missing runner-up counts as 0 matches).
    * ``'ambiguous'`` — otherwise.
    """
    if not control_ok or not rank:
        return "inconclusive"
    name, matches, total = rank[0]
    if total < min_total:
        return "inconclusive"
    ratio = matches / total if total else 0.0
    runner_up = rank[1][1] if len(rank) > 1 else 0
    if ratio >= min_ratio and matches - runner_up >= 5:
        return f"match:{name}"
    return "ambiguous"


def hidden_prefix_tokens(short_prompt_tokens: int, long_prompt_tokens: int, short_chars: int, long_chars: int, tokens_per_extra_char: float = 1.0) -> int | None:
    """Скрытый префикс провайдера: `prompt_tokens` короткого запроса минус цена самого содержимого.

    Два запроса с `max_tokens=1`: содержимое из повторов одного токена (`short_chars` и `long_chars` символов, по токену на символ
    при `tokens_per_extra_char=1`). Разность счётчиков должна равняться разнице длин; остаток короткого запроса сверх своей длины
    — и есть скрытый префикс (шаблон чата + чужой system prompt). `None` — арифметика не сходится (токенайзер не «токен на символ»,
    пробу надо повторить другой строкой)."""
    if long_chars <= short_chars or long_prompt_tokens < short_prompt_tokens:
        return None
    expected_delta = (long_chars - short_chars) * tokens_per_extra_char
    if abs((long_prompt_tokens - short_prompt_tokens) - expected_delta) > 0.5:
        return None
    return max(0, round(short_prompt_tokens - short_chars * tokens_per_extra_char))
