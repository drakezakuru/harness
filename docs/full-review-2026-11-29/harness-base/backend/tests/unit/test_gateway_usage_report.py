"""Счётчики токенов из ответа источника: правдоподобные принимаются, невозможные не принимаются за число и помечаются."""

import json

import pytest

from swarmdeck.gateway.chat import SANE_TOKENS, SseUsageScanner, parse_usage


def body(tin, tout):
    return json.dumps({"model": "m", "usage": {"prompt_tokens": tin, "completion_tokens": tout}}).encode()


def test_plausible_counters_are_taken_as_they_are():
    report = parse_usage(body(SANE_TOKENS, 0))
    assert (report.tokens_in, report.tokens_out, report.anomalous, report.complete) == (SANE_TOKENS, 0, False, True)


@pytest.mark.parametrize("tin,tout", [(SANE_TOKENS + 1, 5), (5, SANE_TOKENS + 1), (10**16, 10**16), (2**63, 1)])
def test_impossible_counters_are_not_numbers_and_the_report_is_marked(tin, tout):
    report = parse_usage(body(tin, tout))
    assert report.anomalous is True and report.complete is False
    assert (report.tokens_in is None) == (tin > SANE_TOKENS) and (report.tokens_out is None) == (tout > SANE_TOKENS)


def test_the_stream_scanner_marks_an_absurd_final_counter_too():
    scanner = SseUsageScanner()
    scanner.feed(b'data: {"choices":[],"usage":{"prompt_tokens":10000000000000000,"completion_tokens":3}}\n\ndata: [DONE]\n\n')
    assert scanner.done and scanner.report.anomalous is True and scanner.report.complete is False


def test_an_absurd_counter_after_a_full_one_voids_the_earlier_numbers_and_later_ones_do_not_revive_them():
    scanner = SseUsageScanner()
    scanner.feed(b'data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\n')
    assert scanner.report.complete is True
    scanner.feed(b'data: {"usage":{"prompt_tokens":10000000000000000,"completion_tokens":3}}\n\n')
    scanner.feed(b'data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n')
    assert scanner.done and scanner.report.anomalous is True
    assert (scanner.report.tokens_in, scanner.report.tokens_out, scanner.report.complete) == (None, None, False)


def test_an_overlong_line_that_arrives_together_with_its_newline_is_skipped_not_parsed():
    scanner = SseUsageScanner()
    long_line = b'data: {"usage":{"prompt_tokens":1,"completion_tokens":1},"pad":"' + b"x" * (SseUsageScanner.MAX_LINE + 10) + b'"}\n'
    scanner.feed(long_line + b'data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n')
    assert scanner.done and (scanner.report.tokens_in, scanner.report.tokens_out) == (100, 20)
