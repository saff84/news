"""Print the saved report, including link annotations, without public network access."""

from __future__ import annotations

import mimetypes
from pathlib import Path
from threading import BoundedSemaphore
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup
from plotly.offline import get_plotlyjs
from playwright.sync_api import sync_playwright


_render_slot = BoundedSemaphore(1)
PUBLIC_ORIGIN = "https://news.sanext.ru"


def build_published_pdf(html: str, *, storage_dir: str) -> bytes:
    """Use the published HTML, rather than regenerate AI text or query current news."""
    if not _render_slot.acquire(blocking=False):
        raise BlockingIOError("PDF generation is already running")
    try:
        return _render(html, Path(storage_dir))
    finally:
        _render_slot.release()


def _render(html: str, storage: Path) -> bytes:
    soup = BeautifulSoup(html, "html.parser")
    chart_scripts = []
    for script in soup.find_all("script"):
        text = script.string or ""
        if "const cnyX =" in text and "Plotly.newPlot" in text:
            chart_scripts.append(text)
        script.decompose()
    for node in soup.select("base, iframe, object, embed, link, meta[http-equiv]"):
        node.decompose()
    for anchor in soup.find_all("a", href=True):
        anchor["href"] = urljoin(PUBLIC_ORIGIN + "/", anchor["href"])
    # Lazy images must be loaded even on pages below the first viewport.
    for image in soup.find_all("img"):
        image["loading"] = "eager"

    media_root = (storage / "indicator_tg").resolve()

    def resource(route):
        # Only report images from the shared storage may be loaded. Never fetch
        # public URLs (which may be slow) or arbitrary internal services.
        parsed = urlsplit(route.request.url)
        path = unquote(parsed.path)
        if (parsed.scheme == "https" and parsed.netloc == "news.sanext.ru"
                and path.startswith("/indicator-media/")):
            target = (media_root / path.removeprefix("/indicator-media/")).resolve()
            if target.is_relative_to(media_root) and target.is_file():
                route.fulfill(body=target.read_bytes(), content_type=mimetypes.guess_type(str(target))[0] or "application/octet-stream")
                return
        route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--disable-dev-shm-usage"])
        try:
            context = browser.new_context(service_workers="block", viewport={"width": 1000, "height": 900})
            context.route("**/*", resource)
            page = context.new_page()
            script_errors = []
            page.on("pageerror", lambda error: script_errors.append(str(error)))
            page.set_default_timeout(30_000)
            # A base URL resolves local media; it does not make a network request.
            head = soup.head
            if head is not None:
                base = soup.new_tag("base", href=PUBLIC_ORIGIN + "/")
                head.insert(0, base)
            page.set_content(str(soup), wait_until="load")
            page.emulate_media(media="screen")
            if chart_scripts:
                page.add_script_tag(content=get_plotlyjs())
                page.evaluate("""() => {
                    window.__pdfCharts = [];
                    const original = Plotly.newPlot;
                    Plotly.newPlot = (...args) => {
                        const result = original(...args);
                        window.__pdfCharts.push(result);
                        return result;
                    };
                }""")
                for script in chart_scripts:
                    page.add_script_tag(content=script)
                page.evaluate("() => Promise.all(window.__pdfCharts)")
                if script_errors:
                    raise ValueError("Report charts could not be rendered: " + script_errors[0])
            page.evaluate("() => document.fonts.ready")
            page.evaluate("""() => Promise.all(Array.from(document.images).map(img =>
                img.complete ? Promise.resolve() : new Promise(resolve => {
                    img.onload = resolve; img.onerror = resolve;
                })))""")
            page.add_style_tag(content="""
                .wrap { max-width: none !important; padding: 0 !important; }
                .two, .grid { display: block !important; }
                .card, .hdr, .tg-post-card { box-shadow: none !important; }
                h1, h2, h3 { break-after: avoid; }
                .js-plotly-plot, img { break-inside: avoid; }
                a { color: #0369a1 !important; text-decoration: underline !important; }
                body { background: white !important; }
            """)
            if chart_scripts:
                page.evaluate("""() => Promise.all(Array.from(document.querySelectorAll('.js-plotly-plot'))
                    .map(el => Plotly.Plots.resize(el)))""")
            return page.pdf(format="A4", print_background=True,
                            margin={"top": "12mm", "bottom": "12mm", "left": "12mm", "right": "12mm"})
        finally:
            browser.close()
