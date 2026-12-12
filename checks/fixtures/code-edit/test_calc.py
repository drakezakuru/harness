"""Failing tests for the EDIT-01 benchmark fixture (stdlib unittest only)."""

from __future__ import annotations

import unittest

from calc import add, mul, parse_int


class AddTests(unittest.TestCase):
    def test_add_positive(self) -> None:
        self.assertEqual(add(2, 3), 5)

    def test_add_negative(self) -> None:
        self.assertEqual(add(-4, 1), -3)


class MulTests(unittest.TestCase):
    def test_mul_positive(self) -> None:
        self.assertEqual(mul(6, 7), 42)

    def test_mul_zero(self) -> None:
        self.assertEqual(mul(9, 0), 0)


class ParseIntTests(unittest.TestCase):
    def test_parse_int_strips_whitespace(self) -> None:
        self.assertEqual(parse_int("  42  "), 42)

    def test_parse_int_keeps_sign(self) -> None:
        self.assertEqual(parse_int("-7"), -7)
        self.assertEqual(parse_int("+8"), 8)

    def test_parse_int_rejects_text(self) -> None:
        with self.assertRaises(ValueError):
            parse_int("forty-two")


if __name__ == "__main__":
    unittest.main()
