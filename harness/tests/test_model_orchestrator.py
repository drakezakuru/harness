from sqwidix.model_orchestrator import Complexity, estimate_complexity


def test_estimate_complexity_keywords_and_tokens():
    assert estimate_complexity("fix typo in readme") is Complexity.TRIVIAL
    assert estimate_complexity("перепроектировать архитектуру модуля") is Complexity.COMPLEX
    assert estimate_complexity("ревью алгоритма") is Complexity.COMPLEX
    assert estimate_complexity("обработать запрос") is Complexity.MODERATE
    assert estimate_complexity("что-то", declared=Complexity.COMPLEX) is Complexity.COMPLEX
    assert estimate_complexity("что-то", estimated_tokens=5000) is Complexity.COMPLEX
    assert estimate_complexity("что-то", estimated_tokens=100) is Complexity.TRIVIAL
