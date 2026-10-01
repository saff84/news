"""Tests for indicator period filtering in reports."""

from datetime import date
from types import SimpleNamespace

from app.services.period_sort import filter_parsed_indicators_for_period, period_bounds, period_sort_key


def test_period_sort_key_russian_date():
    assert period_sort_key("16 февраля 2026 г.") == (2026, 2, 16)
    assert period_sort_key("27 апреля 2026") == (2026, 4, 27)


def test_period_bounds_range():
    start, end = period_bounds("22 декабря 2025 г. - 15 февраля 2026 г.")
    assert start == (2025, 12, 22)
    assert end == (2026, 2, 15)


def test_filter_parsed_indicators_keeps_baseline_not_ancient_history():
    rows = [
        SimpleNamespace(indicator_name="Ключевая ставка", period="16 февраля 2026 г.", value=15.5),
        SimpleNamespace(indicator_name="Ключевая ставка", period="27 апреля 2026 г.", value=14.5),
        SimpleNamespace(indicator_name="Ключевая ставка", period="1 сентября 2026 г.", value=14.0),
    ]
    filtered = filter_parsed_indicators_for_period(rows, date(2026, 9, 1), date(2026, 9, 30))
    periods = [r.period for r in filtered]
    assert "16 февраля 2026 г." not in periods
    assert "27 апреля 2026 г." in periods  # baseline before September
    assert "1 сентября 2026 г." in periods


def test_filter_parsed_indicators_september_without_in_period_change():
    rows = [
        SimpleNamespace(indicator_name="Ключевая ставка", period="16 февраля 2026 г.", value=15.5),
        SimpleNamespace(indicator_name="Ключевая ставка", period="27 апреля 2026 г.", value=14.5),
    ]
    filtered = filter_parsed_indicators_for_period(rows, date(2026, 9, 1), date(2026, 9, 30))
    assert len(filtered) == 1
    assert filtered[0].period == "27 апреля 2026 г."
    assert filtered[0].value == 14.5
