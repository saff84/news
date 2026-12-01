from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.domain import NewsItem, NewsItemCluster

log = logging.getLogger("services.news_cleanup")

_BATCH_SIZE = 1000


def _published_date_bounds(date_from: date, date_to: date) -> tuple[datetime, datetime]:
    if date_from > date_to:
        raise ValueError("date_from must be on or before date_to")
    try:
        ends_before = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=timezone.utc)
    except OverflowError as exc:
        raise ValueError("date_to is outside the supported range") from exc
    return datetime.combine(date_from, time.min, tzinfo=timezone.utc), ends_before


def _safe_raw_html_path(raw_html_path: str | None, storage_dir: str) -> Path | None:
    if not raw_html_path:
        return None

    storage_root = Path(storage_dir).resolve()
    path = Path(raw_html_path)
    if not path.is_absolute():
        path = storage_root / path
    try:
        resolved = path.resolve()
        resolved.relative_to(storage_root)
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved == storage_root or not path.is_file():
        return None
    return path


def cleanup_news_period(
    db: Session,
    *,
    date_from: date,
    date_to: date,
    storage_dir: str,
    dry_run: bool,
) -> dict[str, Any]:
    """Delete news by inclusive publication-date range and remove safe local HTML files."""
    starts_at, ends_before = _published_date_bounds(date_from, date_to)

    matched = 0
    deleted = 0
    file_paths: set[Path] = set()
    skipped_file_refs: set[str] = set()
    last_id: uuid.UUID | None = None

    while True:
        query = db.query(NewsItem.id, NewsItem.raw_html_path).filter(
            NewsItem.published_at >= starts_at,
            NewsItem.published_at < ends_before,
        )
        if last_id is not None:
            query = query.filter(NewsItem.id > last_id)
        rows = query.order_by(NewsItem.id.asc()).limit(_BATCH_SIZE).all()
        if not rows:
            break

        ids = [row.id for row in rows]
        matched += len(ids)
        for row in rows:
            if not row.raw_html_path:
                continue
            safe_path = _safe_raw_html_path(row.raw_html_path, storage_dir)
            if safe_path is None:
                skipped_file_refs.add(row.raw_html_path)
            else:
                file_paths.add(safe_path)

        if not dry_run:
            db.query(NewsItemCluster).filter(
                or_(
                    NewsItemCluster.primary_item_id.in_(ids),
                    NewsItemCluster.related_item_ids.overlap(ids),
                )
            ).delete(synchronize_session=False)
            deleted += (
                db.query(NewsItem)
                .filter(NewsItem.id.in_(ids))
                .delete(synchronize_session=False)
            )
        last_id = rows[-1].id

    if dry_run:
        return {
            "deleted": 0,
            "total_matched": matched,
            "raw_files_to_remove": len(file_paths),
            "raw_files_skipped": len(skipped_file_refs),
            "raw_files_failed": 0,
            "dry_run": True,
        }

    db.commit()
    removed_files = 0
    failed_files = 0
    for path in file_paths:
        try:
            path.unlink()
            removed_files += 1
        except FileNotFoundError:
            continue
        except OSError:
            failed_files += 1
            log.exception("failed to remove raw news HTML file")

    return {
        "deleted": deleted,
        "total_matched": matched,
        "raw_files_to_remove": len(file_paths),
        "raw_files_deleted": removed_files,
        "raw_files_skipped": len(skipped_file_refs),
        "raw_files_failed": failed_files,
        "dry_run": False,
    }
