"""Versioned validation guidance shared by clients and materialized prompt seeds.

Stdlib only. This file is also the standalone Roy helper: operators install an
exact copy beside the trusted launcher, outside candidate workspaces. Runtime
resumes keep their saved prompt; importing this module does not upgrade it.
"""

from __future__ import annotations

import argparse
from pathlib import Path

VALIDATION_POLICY_VERSION = "validation-policy-v1"
VALIDATION_POLICY_PLACEHOLDER = "{{VALIDATION_POLICY}}"
VALIDATION_POLICY_TEXT = f"""ПОЛИТИКА ПРОВЕРОК — {VALIDATION_POLICY_VERSION}

Цель проверок — подтвердить поведение и снизить риск изменений. Объём проверки выбирай по риску и зависимостям, а не по числу тестов или строкам отчёта.

1. Начни с существующих тестов, команд и соглашений проекта. Расширяй подходящий тест наблюдаемого поведения; новый тест добавляй для действительно нового сценария или регрессии. Число тестов — сигнал состава набора, а не квота качества.
2. Во время разработки сначала выполни самые маленькие релевантные проверки. Расширяй охват по затронутым контрактам и зависимостям; безопасность, миграции, конкуренция и интеграции требуют соответствующих проверок. Проверяй результат, а не только код возврата.
3. Различай development-проверку и приёмку. Selective/smoke-прогон подтверждает только выбранную область. Сохраняй установленные acceptance-, CI- и release-гейты; полный прогон выполняется там, где его требует действующий профиль приёмки.
4. В результате укажи фактические команды, область, итог и ограничения, а также проверенный снимок и артефакты, если они доступны. Сообщение агента «PASS» и прошлый или кэшированный результат — сведения о прошлом, не доказательство текущей проверки и не самостоятельное основание пропустить гейт.
5. Пользуйся только выданными инструментами и полномочиями. Если нужного раннера или shell нет, передай проверку разрешённому исполнителю либо честно укажи, что она не выполнена; этот текст не добавляет инструментов или прав."""


def materialize_validation_policy(template: str) -> str:
    """Expand a seed token before publication, never while rendering a bundle."""
    return template.replace(VALIDATION_POLICY_PLACEHOLDER, VALIDATION_POLICY_TEXT)


def roy_prompt(preamble: str, task: str) -> str:
    """Include the mandatory policy once, even with a custom/absent preamble."""
    from harness.anti_lazy import with_anti_lazy

    def without_policy(text: str) -> str:
        return text.replace(VALIDATION_POLICY_TEXT, "").replace(VALIDATION_POLICY_PLACEHOLDER, "").strip()

    body = "\n\n".join(part for part in (VALIDATION_POLICY_TEXT, without_policy(preamble), without_policy(task)) if part)
    return with_anti_lazy(body) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Materialize the versioned Roy validation policy")
    parser.add_argument("--version", action="version", version=VALIDATION_POLICY_VERSION)
    parser.add_argument("--preamble", type=Path, required=True)
    parser.add_argument("--task", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        try:
            preamble = args.preamble.read_text(encoding="utf-8")
        except FileNotFoundError:
            preamble = ""
        text = roy_prompt(preamble, args.task.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        parser.exit(1, f"roy: cannot materialize validation policy prompt ({type(exc).__name__})\n")
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
