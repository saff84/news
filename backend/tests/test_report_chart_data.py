from datetime import date
from types import SimpleNamespace

import pytest

from app.services.report_html_builder import replace_report_chart_data, report_chart_indicator_names


def test_refresh_replaces_only_chart_payloads():
    html = """<div id="summary">AI summary stays intact</div>
<script>
const cnyX = [];
const cnyY = [];
const parsed = {};
const holder = document.getElementById('parsed_charts');
</script>"""
    daily = [SimpleNamespace(period_date=date(2026, 3, 1), value=12.5)]
    parsed = [SimpleNamespace(indicator_name="Ключевая ставка", period="10 февраля 2026", value=15.0)]

    updated = replace_report_chart_data(html, daily_indicators=daily, parsed_indicators=parsed)

    assert 'id="summary">AI summary stays intact' in updated
    assert 'const cnyX = ["2026-03-01"];' in updated
    assert 'const cnyY = [12.5];' in updated
    assert report_chart_indicator_names(updated) == ["Ключевая ставка"]


def test_chart_names_reject_html_without_expected_payload():
    with pytest.raises(ValueError, match="не найдены"):
        report_chart_indicator_names("<html></html>")
