# SPDX-License-Identifier: MIT
import unittest
from copy import deepcopy
from dataclasses import FrozenInstanceError

from draft_review import Draft, review


# Deliberately pinned: tests do not access a calendar, clock or timezone database.
ZONES = frozenset({"Europe/Kyiv", "America/New_York", "Etc/GMT+3", "UTC"})
BOOK_FAIR = {"tzid": "Europe/Kyiv", "rrule": "FREQ=DAILY", "budget": {"steps": 4}}


def checked(**changes):
    return review({**BOOK_FAIR, **changes}, zones=ZONES)


class DraftReviewTests(unittest.TestCase):
    def test_never_active(self):
        self.assertEqual(checked(), checked(enabled=False))
        self.assertEqual(checked().status, "draft-off")
        for value in [True, None, 0, 1, "false", []]:
            with self.subTest(value=value):
                self.assertEqual(checked(enabled=value).issues, ("draft.must-be-off",))

    def test_canonical_week(self):
        got = checked(rrule="freq=weekly;byday=su,tu,mo", budget={"cycles": 2, "seconds": 90})
        self.assertEqual(got.draft, Draft("FREQ=WEEKLY;BYDAY=MO,TU,SU", "Europe/Kyiv", 90, 2))
        self.assertFalse(got.issues)
        full = "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR,SA,SU"
        self.assertEqual(checked(rrule=full).draft.rrule, full)
        self.assertEqual(checked(rrule="FREQ=WEEKLY").draft.rrule, "FREQ=WEEKLY")

    def test_not_a_general_rrule_reader(self):
        for value in [None, {}, "", "RRULE:FREQ=DAILY", "FREQ=MONTHLY", "FREQ=DAILY\n",
                      "FREQ=WEEKLY;BYDAY=", "FREQ=WEEKLY;BYDAY=MO,", "FREQ=WEEKLY;BYDAY=mo,MO",
                      "FREQ=WEEKLY;BYDAY=1TU", "FREQ=WEEKLY;BYDAY=TH;BYDAY=FR",
                      "FREQ=DAILY;BYDAY=TH", "FREQ=DAILY;COUNT=5", "FREQ=DAILY;FREQ=DAILY",
                      "FREQ=WEEKLY;BYDAY=ſu"]:
            with self.subTest(value=value):
                self.assertEqual(checked(rrule=value).issues, ("rrule.unsupported",))

    def test_exact_local_zone_snapshot(self):
        for zone in ZONES:
            self.assertEqual(checked(tzid=zone).draft.tzid, zone)
        for zone in [None, [], "europe/kyiv", "Europe/Unknown", "+02:00", "/UTC", "../UTC", "UTC\n"]:
            with self.subTest(zone=zone):
                self.assertEqual(checked(tzid=zone).issues, ("tzid.unknown",))
        self.assertEqual(review(BOOK_FAIR, zones=frozenset()).issues, ("tzid.unknown",))

    def test_limits_follow_a20(self):
        self.assertIsNone(checked(budget={"seconds": 30}).draft.steps)
        self.assertIsNone(checked(budget={"steps": 2}).draft.seconds)
        self.assertEqual(checked(budget={"cycles": 3}), checked(budget={"steps": 3}))
        self.assertEqual(checked(budget={"steps": 2, "cycles": 2}).issues,
                         ("budget.duplicate-steps",))
        for key in ["tokens", "bytes", "max_tokens", "price", "minutes"]:
            with self.subTest(key=key):
                self.assertEqual(checked(budget={"seconds": 1, key: 1}).issues,
                                 ("budget.unknown-limit",))

    def test_invalid_limits(self):
        for value in [None, {}, [], False, ""]:
            self.assertEqual(checked(budget=value).issues, ("budget.required",))
        for value in [None, False, True, -1, 0, 1.5, "30", [], {"step": 1}]:
            for key in ["seconds", "steps", "cycles"]:
                with self.subTest(key=key, value=value):
                    self.assertEqual(checked(budget={key: value}).issues,
                                     ("budget.positive-integers",))

    def test_multiple_errors_never_echo_or_pass_partial_data(self):
        marker = "unpublished-book-title"
        result = checked(enabled=True, rrule=marker, tzid=marker, budget={}, delivery=marker)
        self.assertEqual(result.status, "invalid")
        self.assertIsNone(result.draft)
        self.assertEqual(result.issues, ("draft.unknown-field", "draft.must-be-off",
                                        "rrule.unsupported", "tzid.unknown", "budget.required"))
        self.assertNotIn(marker, repr(result))

    def test_no_payload_or_implicit_defaults(self):
        for value in [None, [], "", 1]:
            self.assertEqual(review(value, zones=ZONES).issues, ("draft.object",))
        self.assertEqual(review({}, zones=ZONES).issues,
                         ("rrule.unsupported", "tzid.unknown", "budget.required"))
        self.assertEqual(checked(task="read").issues, ("draft.unknown-field",))

    def test_no_mutation_or_reference_to_input(self):
        original = deepcopy(BOOK_FAIR)
        result = review(original, zones=ZONES)
        self.assertEqual(original, BOOK_FAIR)
        original["budget"]["steps"] = 70
        self.assertEqual(result.draft.steps, 4)
        with self.assertRaises(FrozenInstanceError):
            result.draft.steps = 8


if __name__ == "__main__":
    unittest.main()
