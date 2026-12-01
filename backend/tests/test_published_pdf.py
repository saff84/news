"""Integration checks; install Playwright Chromium before running this module."""

from io import BytesIO

import pytest
from pypdf import PdfReader

from app.services.published_pdf import build_published_pdf, _render_slot


def test_saved_text_and_clickable_links_survive_pdf(tmp_path):
    pdf = build_published_pdf("""<!doctype html><html><head><meta charset="utf-8"></head>
    <body><h1>Сохранённый отчёт</h1><p>Edited report snapshot</p>
    <a href="https://example.org/news?id=1&amp;source=report">Источник</a>
    <a href="/reports/abcdef123456.html">Original report</a>
    <img src="http://127.0.0.1:8000/private" />
    </body></html>""", storage_dir=str(tmp_path))
    reader = PdfReader(BytesIO(pdf))
    assert "Edited report snapshot" in "".join(p.extract_text() for p in reader.pages)
    assert "Сохранённый отчёт" in "".join(p.extract_text() for p in reader.pages)
    links = [annotation.get_object()["/A"]["/URI"]
             for page in reader.pages for annotation in page.get("/Annots", [])
             if annotation.get_object().get("/A", {}).get("/S") == "/URI"]
    assert "https://example.org/news?id=1&source=report" in links
    assert "https://news.sanext.ru/reports/abcdef123456.html" in links


def test_chart_is_rendered_without_external_plotly(tmp_path):
    html = """<html><head></head><body><div id="cny_chart"></div>
    <script src="/plotly-2.35.2.min.js"></script>
    <script>const cnyX = ['2026-01-01', '2026-01-02'];
    Plotly.newPlot('cny_chart', [{x:cnyX, y:[10,12]}], {title:{text:'Offline chart'}});
    </script></body></html>"""
    reader = PdfReader(BytesIO(build_published_pdf(html, storage_dir=str(tmp_path))))
    assert "Offline chart" in "".join(p.extract_text() for p in reader.pages)


def test_concurrent_export_is_rejected():
    _render_slot.acquire()
    try:
        with pytest.raises(BlockingIOError):
            build_published_pdf("<html></html>", storage_dir=".")
    finally:
        _render_slot.release()
