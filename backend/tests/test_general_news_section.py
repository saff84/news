"""Tests for general news theme assembly."""

from app.services.report_section_render import build_general_news_section, merge_report_section_payloads


def test_build_general_news_keeps_multiple_themes_from_subsections_only():
    merged = build_general_news_section(
        [
            (
                "Ипотека и ставка",
                {
                    "headline": "Общие",
                    "lead": "Лид",
                    "subsections": [{"title": "Подтема", "bullets": [{"text": "Ставка выросла", "citations": []}]}],
                },
            ),
            (
                "Рынок и цены",
                {
                    "subsections": [{"title": "Цены", "paragraphs": ["Цены стабильны"], "bullets": []}],
                },
            ),
        ]
    )
    titles = [s["title"] for s in merged["subsections"]]
    assert titles == ["Ипотека и ставка", "Рынок и цены"]
    assert any("Ставка выросла" in str(b.get("text")) for b in merged["subsections"][0]["bullets"])
    assert "Цены стабильны" in merged["subsections"][1]["paragraphs"]


def test_merge_single_batch_flattens_subsections():
    out = merge_report_section_payloads(
        [
            {
                "headline": "Тема",
                "subsections": [{"title": "X", "bullets": [{"text": "Факт", "citations": []}]}],
            }
        ]
    )
    assert out["bullets"]
    assert out["bullets"][0]["text"].endswith("Факт") or "Факт" in out["bullets"][0]["text"]
    assert out.get("subsections") == []
