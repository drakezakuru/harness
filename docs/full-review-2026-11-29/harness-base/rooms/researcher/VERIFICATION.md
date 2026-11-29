# VERIFICATION — комната 1 (researcher), пакет H-HERMES-ROOMS

Спек: `SPEC.md` (SHA256 `6950f97c…aa47`). Исходник: read-only копия 16 файлов,
SHA256 каждого в `source-manifest.json`. Hermes не импортировался и не запускался:
это статический анализ копии.

## Команда и итог (дословно, сессия 2026-11-28)

```
$ env PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q tests/test_room1_spec_verification.py
.....                                                                    [100%]
5 passed in 0.02s
```

(предупреждение pytest_asyncio про `asyncio_default_fixture_loop_scope` не влияет на
итог; тесты синхронные).

## Что именно проверено

| Проверка | Факт |
|---|---|
| `test_source_copy_matches_manifest` | Множество файлов копии и SHA256 каждого совпадает с `source-manifest.json` (16 файлов). |
| `test_spec_is_hash_pinned_between_rooms` | `rooms/implementer/SPEC.md` побайтно равен `rooms/researcher/SPEC.md`; хэш равен значению в `inputs-manifest.json` комнаты 2. Вход комнаты 2 зафиксирован. |
| `test_every_area_is_cited` | 8 областей (ARCH, SESSION, STREAM, SKILLS, TOOLS, ORCH, POLICY, DELIVERY) покрыты цитатами; 32 цитаты. |
| `test_citations_resolve_to_exact_lines` | Для каждой из 32 цитат указанная строка исходника существует и содержит ожидаемый символ. |
| `test_spec_contains_all_acceptance_scenarios` | В спеке присутствуют AC-01…AC-16 и все 13 имён исходных файлов. |

## Примеры цитат (проверены той же командой)

- `agent/provider_registry.py:134` → `def restore_registration(` — ARCH-1 (CAS-откат).
- `gateway/platform_registry.py:409` → `if not deps_ok and entry.ensure_deps_fn is not None:` — ARCH-2.
- `gateway/stream_consumer.py:330` → `def delivered_final_matches(` — STREAM-4.
- `gateway/delivery_ledger.py:151` → `def retry_not_before(` — DELIVERY-2.
- `gateway/readiness.py:97` → `def collect_runtime_readiness(` — DELIVERY-5.

Если цитата в спеке не совпадает со строкой — тест падает; спек не считается
проверенным. Хэш спека меняется при любой правке, значит manifest комнаты 2
требует перефиксации — это защита от подмены входа.
