"""Журнал процесса: секрет не доходит до вывода ни через сообщение, ни через трассировку; уровень берётся из окружения."""

import io
import logging

import pytest

from swarmdeck import logging_setup

KEY = "sk-" + "synthetic" + "Ab1" * 8  # собирается на лету, чтобы репозиторий сам не срабатывал на образец


@pytest.fixture
def stream():
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    buffer = io.StringIO()
    logging_setup.configure("DEBUG", stream=buffer)
    yield buffer
    root.handlers, root.level = before, level


def test_a_secret_in_the_message_or_arguments_is_cut(stream):
    log = logging.getLogger("swarmdeck.test")
    log.info("вызов с ключом %s завершён", KEY)
    log.warning("токен: Bearer %s", "abcdefghij" * 3)
    out = stream.getvalue()
    assert KEY not in out and "…redacted…" in out and "завершён" in out


def test_a_secret_inside_an_exception_traceback_is_cut_too(stream):
    log = logging.getLogger("swarmdeck.test")
    try:
        raise RuntimeError(f"upstream отверг ключ {KEY}")
    except RuntimeError:
        log.exception("сбой")
    out = stream.getvalue()
    assert "Traceback" in out and KEY not in out and "…redacted…" in out


def test_level_comes_from_the_argument_and_a_bad_one_falls_back_to_info(stream):
    logging_setup.configure("WARNING", stream=stream)
    assert logging.getLogger().level == logging.WARNING
    logging_setup.configure("nonsense", stream=stream)
    assert logging.getLogger().level == logging.INFO
    logging_setup.configure(None, stream=stream)
    assert logging.getLogger().level == logging.INFO


def test_repeated_configuration_keeps_exactly_one_swarmdeck_handler(stream):
    logging_setup.configure("INFO", stream=stream)
    logging_setup.configure("INFO", stream=stream)
    assert [h.get_name() for h in logging.getLogger().handlers].count("swarmdeck") == 1


def test_timestamps_are_utc_and_the_http_client_logger_stays_quiet(stream):
    logging.getLogger("swarmdeck.test").info("метка")
    assert "Z INFO swarmdeck.test: метка" in stream.getvalue()
    assert logging.getLogger("httpx").level == logging.WARNING
