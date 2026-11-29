import unittest

from swarmdeck.model_check.forensics import (
    deltas,
    hidden_prefix_tokens,
    match_score,
    rank_candidates,
    verdict,
)


class TestDeltas(unittest.TestCase):
    def test_empty_counts(self):
        self.assertEqual(deltas({}, 7), {})

    def test_subtracts_base_from_every_probe(self):
        self.assertEqual(
            deltas({"a": 10, "b": 3, "c": 2}, 2),
            {"a": 8, "b": 1, "c": 0},
        )

    def test_negative_deltas_are_kept(self):
        self.assertEqual(deltas({"short": 1}, 5), {"short": -4})

    def test_zero_base_returns_equal_copy(self):
        src = {"a": 4}
        result = deltas(src, 0)
        self.assertEqual(result, src)
        self.assertIsNot(result, src)

    def test_input_is_not_mutated(self):
        src = {"a": 5}
        deltas(src, 3)
        self.assertEqual(src, {"a": 5})


class TestMatchScore(unittest.TestCase):
    def test_both_empty(self):
        self.assertEqual(match_score({}, {}), (0, 0))

    def test_no_common_keys(self):
        self.assertEqual(match_score({"a": 1}, {"b": 1}), (0, 0))

    def test_identical_maps(self):
        model = {"a": 0, "b": -2, "c": 7}
        self.assertEqual(match_score(model, dict(model)), (3, 3))

    def test_only_common_keys_are_counted(self):
        model = {"a": 1, "b": 2, "only_model": 9}
        cand = {"a": 1, "b": 5, "only_cand": 9}
        self.assertEqual(match_score(model, cand), (1, 2))

    def test_negative_deltas_can_match(self):
        self.assertEqual(match_score({"a": -3, "b": -1}, {"a": -3, "b": -1}), (2, 2))


class TestRankCandidates(unittest.TestCase):
    def test_no_candidates(self):
        self.assertEqual(rank_candidates({"a": 1}, {}), [])

    def test_sorted_by_matches_desc_then_name_asc(self):
        model = {"a": 1, "b": 2, "c": 3}
        candidates = {
            "zeta": {"a": 1, "b": 2, "c": 0},    # 2 matches
            "alpha": {"a": 1, "b": 2, "c": 3},   # 3 matches
            "beta": {"a": 1, "b": 2, "c": 0},    # 2 matches, tie with zeta
        }
        self.assertEqual(
            rank_candidates(model, candidates),
            [("alpha", 3, 3), ("beta", 2, 3), ("zeta", 2, 3)],
        )

    def test_reports_common_total_per_candidate(self):
        model = {"a": 1, "b": 2}
        candidates = {"partial": {"a": 1}, "full": {"a": 0, "b": 0}}
        self.assertEqual(
            rank_candidates(model, candidates),
            [("partial", 1, 1), ("full", 0, 2)],
        )


class TestVerdict(unittest.TestCase):
    def test_control_not_ok_is_inconclusive(self):
        self.assertEqual(verdict([("a", 20, 20)], control_ok=False), "inconclusive")

    def test_empty_rank_is_inconclusive(self):
        self.assertEqual(verdict([], control_ok=True), "inconclusive")

    def test_total_below_min_total_is_inconclusive(self):
        self.assertEqual(verdict([("a", 19, 19)], True, min_total=20), "inconclusive")

    def test_total_at_min_total_boundary(self):
        rank = [("a", 18, 20), ("b", 10, 20)]
        self.assertEqual(verdict(rank, True, min_total=20, min_ratio=0.9), "match:a")

    def test_clear_match(self):
        rank = [("bpe52k", 20, 20), ("bpe32k", 9, 20)]
        self.assertEqual(verdict(rank, True), "match:bpe52k")

    def test_gap_of_five_is_a_match(self):
        rank = [("a", 19, 20), ("b", 14, 20)]
        self.assertEqual(verdict(rank, True), "match:a")

    def test_gap_of_four_is_ambiguous(self):
        rank = [("a", 19, 20), ("b", 15, 20)]
        self.assertEqual(verdict(rank, True), "ambiguous")

    def test_ratio_exactly_at_threshold_is_a_match(self):
        rank = [("a", 18, 20), ("b", 0, 20)]
        self.assertEqual(verdict(rank, True, min_ratio=0.9), "match:a")

    def test_ratio_just_below_threshold_is_ambiguous(self):
        rank = [("a", 17, 20), ("b", 0, 20)]
        self.assertEqual(verdict(rank, True, min_ratio=0.9), "ambiguous")

    def test_single_candidate_can_match(self):
        self.assertEqual(verdict([("solo", 20, 20)], True), "match:solo")

    def test_single_candidate_low_ratio_is_ambiguous(self):
        self.assertEqual(verdict([("solo", 10, 25)], True), "ambiguous")


class TestHiddenPrefix(unittest.TestCase):
    def test_prefix_is_the_remainder_over_content(self):
        self.assertEqual(hidden_prefix_tokens(1 + 37, 20 + 37, 1, 20), 37)

    def test_no_prefix(self):
        self.assertEqual(hidden_prefix_tokens(1, 20, 1, 20), 0)

    def test_inconsistent_arithmetic_is_not_a_verdict(self):
        self.assertIsNone(hidden_prefix_tokens(10, 15, 1, 20))
        self.assertIsNone(hidden_prefix_tokens(10, 9, 1, 20))
        self.assertIsNone(hidden_prefix_tokens(10, 20, 5, 5))

