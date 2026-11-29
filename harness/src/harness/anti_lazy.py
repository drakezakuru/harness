"""Anti-laziness policy: a versioned completion contract for agents that tend to stop early.

Stdlib only, same shape as `validation_policy.py`: one versioned constant, injected
once into the harness system prompt and into Roy preambles so a model cannot quietly
"summarise" instead of finishing. The text is deliberately behavioural and testable:
it names the failure modes, forbids them, and requires evidence a reviewer can check.
"""

from __future__ import annotations

ANTI_LAZY_VERSION = "anti-lazy-v1"
ANTI_LAZY_PLACEHOLDER = "{{ANTI_LAZY_POLICY}}"

ANTI_LAZY_TEXT = f"""КОНТРАКТ ДОДЕЛКИ — {ANTI_LAZY_VERSION}

Модели (особенно новые GPT-класса) склонны экономить шаги. Здесь перечислено, что считается недоделкой, и что обязано быть в результате. Это часть приёмки, а не пожелание.

1. ЗАПРЕЩЕНО заканчивать задачу словами «дальше можно сделать», «в следующей итерации», «осталось только» или планом вместо кода. Если пункт задания входит в объём — он либо сделан и проверен, либо честно помечен как невыполнимый с причиной и доказательством.
2. ЗАПРЕЩЕНО сокращать объём молча. Нельзя выкидывать пункт задания, тест, платформу, кейс или файл «чтобы уложиться». Сокращение объёма допустимо только с явной пометкой SCOPE-CUT и причиной.
3. Заглушки запрещены: `pass`, `TODO`, `NotImplementedError`, `return None  # later`, пустые обработчики, `except: pass`, фейковые данные вместо реальных вызовов — это не выполненная работа. Если внешнего доступа нет, реализуется честный отказ с понятной ошибкой и тестом на него.
4. Каждый пункт задания закрывается фактом: команда и её дословный итог, путь к артефакту, номер строки, ответ API, скриншот. «Работает» без запуска не считается.
5. Проверка на реальном сценарии обязательна, если задание меняет поведение: не только unit-тест, но и прогон настоящего пути (CLI, HTTP, бот, файл) либо явная запись, почему он невозможен здесь.
6. Перед финалом агент сам проводит ревизию: перечитывает задание по пунктам, отмечает каждый как DONE / PARTIAL / BLOCKED с доказательством. PARTIAL и BLOCKED разрешены и не штрафуются; молчание о них — дефект.
7. Запрещено выдавать прошлый результат или кэш за текущую проверку, а также описывать работу, которой не было в этой сессии.
8. Если упёрся в предел шагов, времени или прав — фиксируется точное место остановки и следующий конкретный шаг, а не общий вывод «нужно доработать».

Короткая форма для отчёта: `COMPLETION: DONE n/n` либо `COMPLETION: PARTIAL k/n` + список невыполненных пунктов с причиной.
"""


def materialize_anti_lazy(template: str) -> str:
    """Expand the seed token before publication; never inject lazily at render time."""
    return template.replace(ANTI_LAZY_PLACEHOLDER, ANTI_LAZY_TEXT)


def with_anti_lazy(text: str) -> str:
    """Append the contract once, keeping an existing copy untouched."""
    if ANTI_LAZY_TEXT in text:
        return text
    body = text.rstrip()
    return f"{body}\n\n{ANTI_LAZY_TEXT}" if body else ANTI_LAZY_TEXT
