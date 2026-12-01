from datetime import date, datetime, timezone
from types import SimpleNamespace
import uuid

import pytest

from app.models.domain import NewsItem, NewsItemCluster
from app.services.news_cleanup import (
    _published_date_bounds,
    _safe_raw_html_path,
    cleanup_news_period,
)


class FakeSession:
    def __init__(self, rows):
        self.rows = rows
        self.selection_calls = 0
        self.deleted_news = 0
        self.deleted_clusters = 0
        self.committed = False

    def query(self, *entities):
        if len(entities) == 2 and entities[0] is NewsItem.id and entities[1] is NewsItem.raw_html_path:
            self.selection_calls += 1
            rows = self.rows if self.selection_calls == 1 else []
            return FakeQuery(self, "selection", rows)
        if len(entities) == 1 and entities[0] is NewsItemCluster:
            return FakeQuery(self, "clusters", [])
        if len(entities) == 1 and entities[0] is NewsItem:
            return FakeQuery(self, "news", [])
        raise AssertionError(f"Unexpected query: {entities}")

    def commit(self):
        self.committed = True


class FakeQuery:
    def __init__(self, session, kind, rows):
        self.session = session
        self.kind = kind
        self.rows = rows

    def filter(self, *criteria):
        return self

    def order_by(self, *criteria):
        return self

    def limit(self, value):
        return self

    def all(self):
        return self.rows

    def delete(self, synchronize_session=False):
        if self.kind == "news":
            self.session.deleted_news += 1
            return 1
        if self.kind == "clusters":
            self.session.deleted_clusters += 1
            return 1
        raise AssertionError("Only delete queries are expected")


def test_published_date_bounds_include_both_calendar_dates():
    starts_at, ends_before = _published_date_bounds(date(2026, 11, 1), date(2026, 11, 3))

    assert starts_at == datetime(2026, 11, 1, tzinfo=timezone.utc)
    assert ends_before == datetime(2026, 11, 4, tzinfo=timezone.utc)


def test_published_date_bounds_reject_reversed_range():
    with pytest.raises(ValueError, match="on or before"):
        _published_date_bounds(date(2026, 11, 3), date(2026, 11, 1))


def test_raw_html_cleanup_is_limited_to_storage_root(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir()
    safe_file = storage / "news" / "article.html"
    safe_file.parent.mkdir()
    safe_file.write_text("<html></html>", encoding="utf-8")
    outside_file = tmp_path / "outside.html"
    outside_file.write_text("<html></html>", encoding="utf-8")

    assert _safe_raw_html_path(str(safe_file), str(storage)) == safe_file
    assert _safe_raw_html_path(str(outside_file), str(storage)) is None
    assert _safe_raw_html_path("../outside.html", str(storage)) is None


def test_cleanup_preview_preserves_database_and_files(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir()
    raw_html = storage / "article.html"
    raw_html.write_text("<html></html>", encoding="utf-8")
    session = FakeSession([SimpleNamespace(id=uuid.uuid4(), raw_html_path=str(raw_html))])

    result = cleanup_news_period(
        session,
        date_from=date(2026, 11, 1),
        date_to=date(2026, 11, 30),
        storage_dir=str(storage),
        dry_run=True,
    )

    assert result["total_matched"] == 1
    assert result["raw_files_to_remove"] == 1
    assert raw_html.is_file()
    assert session.deleted_news == 0
    assert not session.committed


def test_cleanup_deletes_news_and_safe_raw_html_after_commit(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir()
    raw_html = storage / "article.html"
    raw_html.write_text("<html></html>", encoding="utf-8")
    session = FakeSession([SimpleNamespace(id=uuid.uuid4(), raw_html_path=str(raw_html))])

    result = cleanup_news_period(
        session,
        date_from=date(2026, 11, 1),
        date_to=date(2026, 11, 30),
        storage_dir=str(storage),
        dry_run=False,
    )

    assert result["deleted"] == 1
    assert result["raw_files_deleted"] == 1
    assert not raw_html.exists()
    assert session.deleted_clusters == 1
    assert session.committed
