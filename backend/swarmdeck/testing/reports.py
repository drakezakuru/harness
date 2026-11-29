"""Минимальный валидный отчёт по шаблону Э3a для тестов, где сценарий модели должен завершить researcher/finder."""

GOOD_REPORT = {
    "what": "Acme API: бесплатные кредиты на модели.",
    "steps": ["Зайти на https://acme.example/signup", "Нажать «Get key»"],
    "steps_not_found": None,
    "conditions": [{
        "item": "стартовый кредит", "amount": "5", "unit": "usd", "period": "once", "valid_until": None,
        "card_required": "no", "region": None, "url": "https://acme.example/pricing",
        "quote": "Get $5 free credit. No credit card required.",
    }],
    "unknown": [],
    "sources": {"official": ["https://acme.example/pricing"], "other": []},
}

# Минимальная выполненная самопроверка (шаг verify, L10-SMALL-QUALITY): критерии перечитаны, результат проверен.
GOOD_SELF_CHECK = {
    "criteria": ["условия найдены и подтверждены"],
    "done": ["страница тарифов открыта"],
    "verified_by": ["fetch страницы тарифов"],
    "failed": [],
    "next_step": "",
    "met": True,
}
