# SPDX-License-Identifier: MIT
import copy
import unittest
from html.parser import HTMLParser

from sqwidix.finish_cards import finish_card, render_finish_card, render_finish_page


class Elements(HTMLParser):
    def __init__(self):
        super().__init__()
        self.nodes = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        self.nodes.append((tag, attrs))

    def handle_data(self, data):
        self.text.append(data)


class FinishCardsTest(unittest.TestCase):
    def test_minimal_finish(self):
        event = {"action": "finish", "summary": "Готово"}
        self.assertEqual(render_finish_card(event),
                         '<article class="sq-finish" lang="ru"><h2>Итог</h2><p>Готово</p></article>')

    def test_nested_params_do_not_turn_claims_into_telemetry(self):
        event = {"action": "finish", "params": {
            "summary": " Каталог ", "report": {"changes": ["Обложка", "", 3],
            "evidence": "Сверены названия", "limitations": ["Печать", "Цвет"],
            "steps": 900}, "limitations": "Печать"}}
        old = copy.deepcopy(event)
        card = finish_card(event)
        self.assertEqual(card.summary, "Каталог")
        self.assertEqual(card.changes, ("Обложка",))
        self.assertEqual(card.evidence, ("Сверены названия",))
        self.assertEqual(card.limitations, ("Печать", "Цвет"))
        self.assertEqual(card.metrics, ())
        view = render_finish_card(event)
        self.assertEqual(view.count('<th scope="row">'), 3)
        self.assertEqual(event, old)

    def test_measured_zero_is_not_missing(self):
        event = {"kind": "report", "summary": "Сводка", "stop_reason": "finish",
                 "partial": False, "usd": 0.0, "session": "EXAMPLE",
                 "steps": 5, "goal_checks": 0, "tool_timeouts": None}
        card = finish_card(event)
        self.assertEqual(card.metrics, (("Шаги", 5), ("Проверки цели", 0)))
        self.assertFalse(card.partial)
        self.assertEqual(render_finish_card(event).count('<div class="sq-finish-kpi">'), 2)

    def test_outer_or_inner_interruption_wins_both_conflict_directions(self):
        completed = {"partial": False, "aborted": False, "stop_reason": "finish"}
        for flag, value in (("partial", True), ("aborted", True), ("stop_reason", "interrupted")):
            stopped = {**completed, flag: value}
            for outer, inner in ((stopped, completed), (completed, stopped)):
                event = {"action": "finish", **outer, "params": {"summary": "Сводка", **inner}}
                with self.subTest(flag=flag, outer=outer):
                    self.assertTrue(finish_card(event).partial)
                    self.assertIn("Частичный итог", render_finish_page(event))

    def test_constraints_from_both_envelopes_are_visible_once(self):
        for marker in ({"action": "finish"}, {"kind": "finish"}):
            event = {**marker, "limitations": ["Макет <A>", "Общее"],
                     "report": {"limitations": "Вне макета"},
                     "params": {"summary": "Результат", "limitations": "Печать",
                                "report": {"limitations": ["Общее", "Тираж"]}}}
            self.assertEqual(finish_card(event).limitations,
                             ("Макет <A>", "Общее", "Вне макета", "Печать", "Тираж"))
            html = render_finish_card(event)
            self.assertIn("Макет &lt;A&gt;", html)
            self.assertEqual(html.count("Общее"), 1)
            self.assertIn("Печать", html)

    def test_bare_report_and_journal_report_have_identical_metrics(self):
        report = {"summary": "Обзор", "partial": True, "stop_reason": "interrupted",
                  "steps": 4, "usd": 0, "session": "EXAMPLE", "tool_timeouts": 0}
        for item in (report, dict(report, kind="report", agent="root")):
            self.assertEqual(finish_card(item).metrics, (("Шаги", 4), ("Тайм-ауты", 0)))
            self.assertTrue(finish_card(item).partial)
            self.assertNotIn("EXAMPLE", render_finish_page(item))

    def test_finish_and_untyped_fragments_never_supply_metrics(self):
        full = {"summary": "Обзор", "partial": False, "stop_reason": "finish",
                "steps": 4, "usd": 0, "session": "EXAMPLE", "goal_checks": 1}
        for marker in ({"action": "finish"}, {"kind": "finish"}):
            for item in ({**marker, **full}, {**marker, "params": full}):
                self.assertEqual(finish_card(item).metrics, ())
        for key in ("partial", "stop_reason", "steps", "usd", "session"):
            item = dict(full, kind="report")
            del item[key]
            with self.subTest(missing=key):
                self.assertEqual(finish_card(item).metrics, ())
        for reason in (None, {}, "", " ", "finish"):
            item = {"summary": "Сводка", "stop_reason": reason, "steps": 9}
            self.assertEqual(finish_card(item).metrics, ())

    def test_malformed_report_never_supplies_metrics(self):
        report = {"kind": "report", "summary": "Обзор", "partial": False,
                  "stop_reason": "finish", "steps": 1, "usd": 0, "session": "EXAMPLE"}
        invalid = {"partial": [None, 0, "false"], "stop_reason": [None, {}, "  "], "steps": [True, -1],
                   "session": [None, "", {}], "usd": [True, float("nan"), float("inf"), -1],
                   "aborted": ["no"], "report": [None], "limitations": [42]}
        for key, values in invalid.items():
            for value in values:
                with self.subTest(field=key, kind=type(value).__name__):
                    self.assertEqual(finish_card({**report, key: value}).metrics, ())

    def test_invalid_counts_are_not_assertions(self):
        event = {"summary": "Сводка", "stop_reason": "finish",
                 "steps": True, "goal_checks": -3, "tool_timeouts": 2.1}
        self.assertFalse(finish_card(event).metrics)

    def test_interrupted_is_not_presented_as_complete(self):
        for flags in ({"partial": True}, {"aborted": True}, {"stop_reason": "interrupted"}):
            with self.subTest(flags=flags):
                self.assertIn("Частичный итог", render_finish_card({"summary": "Черновик", **flags}))

    def test_unknown_fields_are_not_displayed_or_stringified(self):
        event = {"summary": "Обзор", "session": "INTERNAL",
                 "report": {"raw": "INTERNAL", "html_body": "INTERNAL",
                            "actions": ["INTERNAL"], "evidence": [{"title": "INTERNAL"}]}}
        self.assertNotIn("INTERNAL", render_finish_card(event))
        self.assertNotIn("INTERNAL", render_finish_card(dict(event, report="INTERNAL")))

    def test_text_never_creates_elements_or_attributes(self):
        value = 'Поля <title> "Один" & «Два»'
        def parse(text):
            parser = Elements()
            parser.feed(render_finish_card({"summary": text, "limitations": text,
                                            "report": {"changes": text, "evidence": [text]}}))
            parser.close()
            return parser
        actual = parse(value)
        self.assertEqual(actual.nodes, parse("Заголовок").nodes)
        self.assertEqual(actual.text.count(value), 4)

    def test_standalone_page_is_inert_and_contains_the_same_fragment(self):
        event = {"summary": "A < B & C", "report": {"html": "INTERNAL"}}
        page = render_finish_page(event)
        parser = Elements()
        parser.feed(page)
        parser.close()
        self.assertIn(render_finish_card(event), page)
        self.assertIn("default-src 'none'", page)
        self.assertNotIn("INTERNAL", page)
        self.assertFalse({"script", "iframe", "a", "link", "img", "form", "button"}
                         .intersection(tag for tag, _ in parser.nodes))

    def test_reject_invalid_events_without_echoing_content(self):
        for event in (None, {}, {"summary": " "}, {"summary": ["INTERNAL"]},
                      {"kind": "progress", "summary": "INTERNAL"},
                      {"action": "note", "summary": "INTERNAL"},
                      {"action": "finish", "params": "INTERNAL"}):
            with self.subTest(event_type=type(event).__name__):
                with self.assertRaises(ValueError) as caught:
                    finish_card(event)
                self.assertNotIn("INTERNAL", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
