import logging

import pytest

from app.config import Settings


@pytest.mark.parametrize("raw", ["", "5m", "abc", " "])
def test_invalid_ttl_falls_back_to_default(monkeypatch, caplog, raw):
    monkeypatch.setenv("CACHE_TTL_SECONDS", raw)
    with caplog.at_level(logging.WARNING):
        s = Settings.from_env()
    assert s.cache_ttl_seconds == 300
    assert "CACHE_TTL_SECONDS" in caplog.text


@pytest.mark.parametrize("raw", ["0", "-5"])
def test_non_positive_ttl_corrected_to_default(monkeypatch, caplog, raw):
    monkeypatch.setenv("CACHE_TTL_SECONDS", raw)
    with caplog.at_level(logging.WARNING):
        s = Settings.from_env()
    assert s.cache_ttl_seconds == 300
    assert "CACHE_TTL_SECONDS" in caplog.text


def test_valid_ttl_used(monkeypatch):
    monkeypatch.setenv("CACHE_TTL_SECONDS", "42")
    assert Settings.from_env().cache_ttl_seconds == 42


@pytest.mark.parametrize("raw", ["", "5m"])
def test_invalid_rate_limits_fall_back(monkeypatch, caplog, raw):
    monkeypatch.setenv("REVIEW_RATE_LIMIT_PER_MIN", raw)
    monkeypatch.setenv("BENCHMARK_RATE_LIMIT_PER_MIN", raw)
    with caplog.at_level(logging.WARNING):
        s = Settings.from_env()
    assert s.review_rate_limit_per_min == 10
    assert s.benchmark_rate_limit_per_min == 6
    assert "REVIEW_RATE_LIMIT_PER_MIN" in caplog.text


def test_rate_limit_zero_still_disables(monkeypatch):
    monkeypatch.setenv("REVIEW_RATE_LIMIT_PER_MIN", "0")
    assert Settings.from_env().review_rate_limit_per_min == 0
