from datetime import date
from types import SimpleNamespace

from app.services.period_sort import filter_parsed_indicators_for_period, period_sort_key
from app.services.report_section_render import build_general_news_section


def test_period_sort_key_russian_date():
    assert period_sort_key("16 февраля 2026 года") == (2026, 2, 16)
    assert period_sort_key("27 апреля 2026") == (2026, 4, 27)


def test_filter_parsed_indicators_september_keeps_latest_before():
    rows = [
        SimpleNamespace(indicator_name="Ключевая ставка", period="16 февраля 2026 года", value=15.5, unit="%"),
        SimpleNamespace(indicator_name="Ключевая ставка", period="27 апреля 2026 года", value=14.5, unit="%"),
        SimpleNamespace(indicator_name="Ключевая ставка", period="1 сентября 2026", value=14.5, unit="%"),
    ]
    out = filter_parsed_indicators_for_period(rows, date(2026, 9, 1), date(2026, 9, 30))
    periods = [r.period for r in out]
    assert "16 февраля 2026 года" not in periods
    assert "1 сентября 2026" in periods
    # база до периода + точки внутри
    assert "27 апреля 2026 года" in periods


def test_filter_parsed_indicators_no_in_period_keeps_last_before():
    rows = [
        SimpleNamespace(indicator_name="Ключевая ставка", period="16 февраля 2026 года", value=15.5, unit="%"),
        SimpleNamespace(indicator_name="Ключевая ставка", period="27 апреля 2026 года", value=14.5, unit="%"),
    ]
    out = filter_parsed_indicators_for_period(rows, date(2026, 9, 1), date(2026, 9, 30))
    assert len(out) == 1
    assert out[0].period == "27 апреля 2026 года"
    assert out[0].value == 14.5


def test_build_general_news_keeps_themes_from_subsections():
    merged = build_general_news_section(
        [
            (
                "Ипотека и ставка",
                {"headline": "Общие", "lead": "Лид", "bullets": [{"text": "Ставка", "citations": []}]},
            ),
            (
                "Рынок и цены",
                {
                    "headline": "x",
                    "subsections": [
                        {"title": "Спрос", "paragraphs": [], "bullets": [{"text": "Продажи упали", "citations": []}]}
                    ],
                },
            ),
        ]
    )
    titles = [s["title"] for s in merged.get("subsections") or []]
    assert titles == ["Ипотека и ставка", "Рынок и цены"]
    market = merged["subsections"][1]
    assert any("Продажи упали" in (b.get("text") or "") for b in market["bullets"])
