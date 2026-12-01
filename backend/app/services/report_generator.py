"""Report data collection and AI processing for PDF generation."""

from __future__ import annotations

import threading
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

ProgressCallback = Callable[[dict[str, Any]], None]

from sqlalchemy import and_
from sqlalchemy.orm import Session

from app.services.indicator_telegram_config import get_indicator_telegram_config
from app.services.indicator_telegram_report import (
    build_indicator_telegram_sections,
    fetch_indicator_telegram_posts_for_period,
    merge_ai_into_sections,
    serialize_section_for_ai,
)
from app.models.domain import (
    Competitor,
    Developer,
    IndicatorDaily,
    IndicatorSeries,
    NewsItem,
    NewsItemCluster,
    ParsedIndicator,
    Region,
    Source,
)
from app.schemas.report_sections import REPORT_SECTION_JSON_INSTRUCTION
from app.services.ai_client import AIValidationError, call_provider
from app.services.ai_config import get_ai_config
from app.services.ai_runtime import (
    AIProcessingStats,
    pause_before_ai_call,
    runtime_from_config,
)
from app.services.report_config import get_report_config
from app.services.report_generation_gate import raise_if_cancelled
from app.services.report_section_render import (
    build_general_news_section,
    merge_report_section_payloads,
    section_dict_to_markdown,
    try_parse_report_section,
)
from app.services.general_news_themes import group_general_news_by_themes, normalize_general_news_themes
from app.services.period_sort import filter_parsed_indicators_for_period, period_bounds, period_sort_key
from app.tagging.rules import (
    effective_region_ids,
    filter_competitor_mentions,
    filter_developer_mentions,
)
from app.services.report_section_settings import (
    REGION_UNASSIGNED_LABEL,
    ReportSectionSettings,
    filter_competitor_groups,
    filter_developer_groups,
    filter_region_groups,
    parse_report_section_settings,
)


_AI_LINK_INSTRUCTION = (
    "\n\nИнструкция по ответу: при ссылке на конкретную публикацию используй Markdown "
    "[краткий текст](URL) ровно с тем URL, который указан во входных данных. Не выдумывай ссылки."
)
_REGION_SUMMARY_GUARDRAILS = """Обязательные правила регионального раздела:
- Учитывай только события, прямо относящиеся к указанному региону; одно случайное упоминание города в общероссийской новости не подтверждает событие в регионе.
- Используй только сведения из переданных новостей. Не делай общих выводов о спросе, ценах, инфраструктуре, активности рынка или присутствии девелопера без прямых подтверждений.
- Фактические тезисы размещай в bullets с citations на URL из входных данных. Не добавляй факты в lead, paragraphs или closing.
- Не оценивай интенсивность новостного фона и не делай прогнозов без достаточных данных.
- Если во входе нет подтверждённых региональных событий, верни JSON с headline, равным названию региона, и пустыми lead, paragraphs, bullets, subsections и closing."""

# Максимум новостей за период в отчёте (самые свежие по published_at).
MAX_NEWS_ITEMS_PER_REPORT = 5000
# Лимит блока «Данные» для ИИ (~40–55k tokens ru, запас под промпт и ответ в 128k context).
AI_NEWS_DATA_BUDGET_CHARS = 72_000
REPORT_CHART_CNY_HISTORY_DAYS = 90


def _news_published_sort_key(n: Any) -> datetime:
    return n.published_at or datetime.min.replace(tzinfo=timezone.utc)


def _news_item_lines(
    n: Any,
    *,
    competitor_names: dict[str, str] | None = None,
    snippet_chars: int,
) -> list[str]:
    pub = n.published_at.strftime("%Y-%m-%d") if n.published_at else "—"
    title = (n.title or "Без заголовка").replace("\n", " ").strip()
    url = (n.url or "").strip()
    prefix = ""
    if competitor_names:
        cid = n.competitor_id
        if cid and str(cid) in competitor_names:
            prefix = f"[{competitor_names[str(cid)]}] "
        elif n.competitor_mentions:
            names = [competitor_names.get(str(m), str(m)) for m in n.competitor_mentions]
            prefix = f"[{', '.join(names)}] " if names else ""
    link = f"[{title}]({url})" if url else title
    lines = [f"- {prefix}{pub} | {link}"]
    if snippet_chars > 0 and n.snippet:
        sn = n.snippet[:snippet_chars] + ("…" if len(n.snippet) > snippet_chars else "")
        lines.append(f"  {sn}")
    return lines


def _serialize_news_batch(
    batch: list,
    *,
    competitor_names: dict[str, str] | None = None,
    section_subject: str | None = None,
    snippet_chars: int = 400,
    header_lines: list[str] | None = None,
) -> str:
    lines: list[str] = list(header_lines or [])
    if section_subject:
        if lines:
            lines.append("")
        lines.extend(
            [
                f"Заголовок раздела отчёта: «{section_subject}». "
                f"Саммари должно относиться только к этому конкуренту/компании. "
                f"Не описывай других участников рынка и не включай в саммари новости про них, "
                f"даже если они упомянуты в тексте.",
                "",
            ]
        )
    elif lines:
        lines.append("")
    for n in batch:
        lines.extend(_news_item_lines(n, competitor_names=competitor_names, snippet_chars=snippet_chars))
    return "\n".join(lines) if lines else "(нет данных за период)"


def _general_news_theme_batch_header(
    *,
    theme_title: str,
    batch_index: int,
    batch_total: int,
    total_in_theme: int,
) -> list[str]:
    lines = [
        f"Тема в разделе «Общие новости»: «{theme_title}».",
        f"Новостей в теме: {total_in_theme}. Саммари только по новостям ниже, только по этой теме.",
        "Тема уже задана системой — не создавай вложенные subsections.",
        "Положи факты в bullets (и при необходимости paragraphs). headline можно опустить или повторить название темы.",
    ]
    if batch_total > 1:
        lines.append(f"Часть {batch_index} из {batch_total} внутри темы.")
        if batch_index == 1:
            lines.append("headline и lead для темы — только здесь (общий заголовок раздела возьмём из первой темы).")
        else:
            lines.append("headline и lead — null.")
        if batch_index < batch_total:
            lines.append("closing — null (итог темы — в последней части).")
    return lines


def _split_news_for_ai_batches(
    items: list,
    max_chars: int,
    *,
    snippet_chars: int = 320,
) -> list[list]:
    """Разбить новости на батчи, каждый укладывается в max_chars (с запасом под заголовок части)."""
    if not items:
        return []
    sorted_items = sorted(items, key=_news_published_sort_key, reverse=True)
    header_reserve = 280
    batches: list[list] = []
    current: list = []
    for item in sorted_items:
        trial = current + [item]
        text = _serialize_news_batch(trial, snippet_chars=snippet_chars)
        if len(text) + header_reserve > max_chars and current:
            batches.append(current)
            current = [item]
            continue
        if len(text) + header_reserve > max_chars:
            compact = _serialize_news_batch([item], snippet_chars=0)
            if len(compact) + header_reserve > max_chars and current:
                batches.append(current)
                current = [item]
            else:
                current = [item]
            continue
        current = trial
    if current:
        batches.append(current)
    return batches if batches else [sorted_items]


def _serialize_news_for_ai(
    items: list,
    *,
    competitor_names: dict[str, str] | None = None,
    section_subject: str | None = None,
    subject_instruction: str | None = None,
    snippet_chars: int = 400,
    max_chars: int | None = None,
    total_count: int | None = None,
) -> str:
    """Вход для ИИ: дата, заголовок+URL в Markdown, опционально фрагмент."""
    total = total_count if total_count is not None else len(items)

    def build_lines(batch: list, *, snip_len: int) -> list[str]:
        lines: list[str] = []
        if section_subject:
            lines.append(f"Заголовок раздела отчёта: «{section_subject}».")
            lines.append(
                subject_instruction
                or (
                    f"Саммари должно относиться только к этому конкуренту/компании. "
                    f"Не описывай других участников рынка и не включай в саммари новости про них, "
                    f"даже если они упомянуты в тексте."
                )
            )
            lines.append("")
        if total > len(batch):
            lines.append(
                f"Всего новостей в разделе: {total}. "
                f"Ниже {len(batch)} самых свежих (остальные опущены по лимиту контекста ИИ)."
            )
            lines.append("")
        for n in batch:
            lines.extend(_news_item_lines(n, competitor_names=competitor_names, snippet_chars=snip_len))
        return lines

    if not items:
        return "(нет данных за период)"

    if not max_chars:
        return "\n".join(build_lines(items, snip_len=max(0, snippet_chars)))

    sorted_items = sorted(items, key=_news_published_sort_key, reverse=True)
    limits = (800, 500, 350, 200, 120, 80)
    for snip_len in (snippet_chars, max(snippet_chars // 2, 180), 0):
        for limit in limits:
            batch = sorted_items[: min(len(sorted_items), limit)]
            text = "\n".join(build_lines(batch, snip_len=snip_len))
            if len(text) <= max_chars:
                return text

    text = "\n".join(build_lines(sorted_items[:60], snip_len=0))
    if len(text) > max_chars:
        return text[: max_chars - 40] + "\n\n[... обрезано по лимиту контекста ...]"
    return text


def _format_parsed_period_for_ai(period: str, *, date_from: date, date_to: date) -> str:
    """
    Переписать метку периода для ИИ: диапазоны вроде «16 февраля — 27 апреля»
    не должны уходить как «динамика месяца», если это лишь база до отчётного периода.
    """
    from app.services.period_sort import period_bounds

    raw = (period or "").strip()
    start, end = period_bounds(raw)
    from_k = (date_from.year, date_from.month, date_from.day)
    to_k = (date_to.year, date_to.month, date_to.day)
    if start == (9999, 99, 99):
        return raw or "—"

    end_label = raw.split(" - ", 1)[1].strip() if " - " in raw else raw
    if end < from_k:
        return f"действующее на начало периода отчёта (установлено с {end_label})"
    if start < from_k <= end:
        return f"действует в периоде отчёта (с {end_label})"
    if from_k <= start <= to_k:
        return raw
    return raw


def _serialize_indicators(daily: list, parsed: list, *, date_from: date | None = None, date_to: date | None = None) -> str:
    """Сериализация индикаторов для ИИ: цифровые данные для аналитики (не для отображения в PDF)."""
    parts = []
    if date_from and date_to:
        parts.append(f"Период отчёта: {date_from} — {date_to}.")
        parts.append(
            "Для ключевой ставки и др. сводных: опиши уровень В ЭТОМ периоде. "
            "Строки с пометкой «действующее на начало периода» — только база (кратко «действует с …»), "
            "не описывай смены ставки до начала отчётного периода как динамику месяца."
        )
    if daily:
        parts.append("Курс CNY/RUB — числовые данные (дата, значение):")
        for r in daily:
            parts.append(f"  {r.period_date},{float(r.value)}")
    if parsed:
        parts.append("Сводные показатели — числовые данные (показатель, период, значение):")
        for r in parsed:
            period_raw = str(getattr(r, "period", "") or "")
            if date_from and date_to:
                period_label = _format_parsed_period_for_ai(period_raw, date_from=date_from, date_to=date_to)
            else:
                period_label = period_raw
            unit = getattr(r, "unit", None) or ""
            parts.append(f"  {r.indicator_name}: {float(r.value)}{unit} — {period_label}")
    return "\n".join(parts) if parts else "(нет данных за период)"


def _fetch_clusters_for_report(db: Session, news_ids: frozenset) -> list[NewsItemCluster]:
    """Кластеры, у которых главная новость попала в выборку отчёта."""
    if not news_ids:
        return []
    return (
        db.query(NewsItemCluster)
        .filter(NewsItemCluster.primary_item_id.in_(news_ids))
        .order_by(NewsItemCluster.created_at.desc())
        .limit(250)
        .all()
    )


def _serialize_clusters(db: Session, clusters: list[NewsItemCluster]) -> str:
    """Текст для ИИ: группы похожих новостей."""
    if not clusters:
        return "(нет кластеров за период)"
    all_ids: set = set()
    for cl in clusters:
        all_ids.add(cl.primary_item_id)
        all_ids.update(cl.related_item_ids or [])
    items = {i.id: i for i in db.query(NewsItem).filter(NewsItem.id.in_(all_ids)).all()}
    lines: list[str] = []
    for idx, cl in enumerate(clusters, 1):
        note = f" ({cl.note})" if cl.note else ""
        lines.append(f"### Кластер {idx}{note}, порог simhash: {cl.similarity_threshold}")
        prim = items.get(cl.primary_item_id)
        pub = prim.published_at.strftime("%Y-%m-%d %H:%M") if prim and prim.published_at else "—"
        title = (prim.title or "Без заголовка") if prim else str(cl.primary_item_id)
        purl = (prim.url or "") if prim else ""
        lines.append(f"  Главная: [{pub}] [{title}]({purl})" if purl else f"  Главная: [{pub}] {title}")
        for rid in cl.related_item_ids or []:
            rel = items.get(rid)
            rp = rel.published_at.strftime("%Y-%m-%d %H:%M") if rel and rel.published_at else "—"
            rt = (rel.title or "Без заголовка") if rel else str(rid)
            ru = (rel.url or "") if rel else ""
            lines.append(f"  Похожая: [{rp}] [{rt}]({ru})" if ru else f"  Похожая: [{rp}] {rt}")
        lines.append("")
    return "\n".join(lines).strip()


def _theme_fallback_payload(theme_title: str, theme_items: list) -> dict[str, Any]:
    """Если ИИ не вернул структуру — сохранить тему списком ссылок, чтобы раздел не пропал."""
    bullets: list[dict[str, Any]] = []
    for n in sorted(
        theme_items,
        key=lambda x: (x.published_at or datetime.min.replace(tzinfo=timezone.utc)),
        reverse=True,
    )[:15]:
        t = (getattr(n, "title", None) or "Без заголовка").replace("\n", " ").strip()
        u = (getattr(n, "url", None) or "").strip()
        cites = [{"url": u, "label": "источник"}] if u else []
        bullets.append({"text": t, "citations": cites})
    return {
        "headline": theme_title,
        "lead": None,
        "paragraphs": [],
        "bullets": bullets,
        "closing": None,
    }


def _simple_news_summary_linked(items: list, *, title: str) -> str:
    """Fallback без ИИ: краткий список с Markdown-ссылками."""
    if not items:
        return f"{title}: данных за период нет."
    lines = [f"{title}: {len(items)} публикаций.", ""]
    for n in sorted(items, key=lambda x: (x.published_at or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)[:20]:
        t = (n.title or "Без заголовка").replace("\n", " ")
        u = (n.url or "").strip()
        lines.append(f"- [{t}]({u})" if u else f"- {t}")
    return "\n".join(lines)


def _load_source_entity_maps(
    db: Session, news: list
) -> tuple[dict[uuid.UUID, uuid.UUID], dict[uuid.UUID, uuid.UUID], dict[uuid.UUID, list[uuid.UUID]]]:
    """developer_id / competitor_id / region_tags с карточки источника."""
    source_ids = {n.source_id for n in news if n.source_id}
    if not source_ids:
        return {}, {}, {}
    rows = (
        db.query(Source.id, Source.developer_id, Source.competitor_id, Source.region_tags)
        .filter(Source.id.in_(source_ids))
        .all()
    )
    dev_map = {r.id: r.developer_id for r in rows if r.developer_id}
    comp_map = {r.id: r.competitor_id for r in rows if r.competitor_id}
    region_map = {r.id: list(r.region_tags or []) for r in rows if r.region_tags}
    return dev_map, comp_map, region_map


def _active_regions_by_id(db: Session) -> dict[uuid.UUID, Region]:
    return {r.id: r for r in db.query(Region).filter(Region.is_active.is_(True)).all()}


def _primary_developer_id(n: NewsItem, source_dev_map: dict[uuid.UUID, uuid.UUID]) -> uuid.UUID | None:
    if n.developer_id:
        return n.developer_id
    if n.source_id:
        return source_dev_map.get(n.source_id)
    return None


def _primary_competitor_id(n: NewsItem, source_comp_map: dict[uuid.UUID, uuid.UUID]) -> uuid.UUID | None:
    if n.competitor_id:
        return n.competitor_id
    if n.source_id:
        return source_comp_map.get(n.source_id)
    return None


def _active_competitors_by_id(db: Session) -> dict[uuid.UUID, Competitor]:
    return {c.id: c for c in db.query(Competitor).filter(Competitor.is_active.is_(True)).all()}


def _active_developers_by_id(db: Session) -> dict[uuid.UUID, Developer]:
    return {d.id: d for d in db.query(Developer).filter(Developer.is_active.is_(True)).all()}


def _is_developer_news(
    n: NewsItem,
    source_dev_map: dict[uuid.UUID, uuid.UUID],
    developers_by_id: dict[uuid.UUID, Developer],
) -> bool:
    if _primary_developer_id(n, source_dev_map):
        return True
    return bool(filter_developer_mentions(n, developers_by_id))


def _is_competitor_news(
    n: NewsItem,
    source_comp_map: dict[uuid.UUID, uuid.UUID],
    competitors_by_id: dict[uuid.UUID, Competitor],
) -> bool:
    if _primary_competitor_id(n, source_comp_map):
        return True
    return bool(filter_competitor_mentions(n, competitors_by_id))


def _developers_with_enabled_sources(db: Session, settings: ReportSectionSettings) -> dict[str, list]:
    if not settings.include_developers:
        return {}
    rows = (
        db.query(Developer.id, Developer.name)
        .join(Source, Source.developer_id == Developer.id)
        .filter(Source.enabled.is_(True), Developer.is_active.is_(True))
        .distinct()
        .all()
    )
    return {
        r.name: []
        for r in rows
        if str(r.id) not in settings.disabled_developer_ids
    }


def _competitors_with_enabled_sources(db: Session, settings: ReportSectionSettings) -> dict[str, list]:
    if not settings.include_competitors:
        return {}
    rows = (
        db.query(Competitor.id, Competitor.name)
        .join(Source, Source.competitor_id == Competitor.id)
        .filter(Source.enabled.is_(True), Competitor.is_active.is_(True))
        .distinct()
        .all()
    )
    return {
        r.name: []
        for r in rows
        if str(r.id) not in settings.disabled_competitor_ids
    }


def _news_belongs_to_competitor(
    n: NewsItem,
    competitor_id: uuid.UUID,
    source_comp_map: dict[uuid.UUID, uuid.UUID],
    competitors_by_id: dict[uuid.UUID, Competitor],
) -> bool:
    """Primary (запись или источник) — один конкурент; иначе только подтверждённые mentions в тексте."""
    pid = _primary_competitor_id(n, source_comp_map)
    if pid:
        return pid == competitor_id
    return competitor_id in filter_competitor_mentions(n, competitors_by_id)


def _group_competitor_news(
    news: list,
    competitors_map: dict[str, str],
    source_comp_map: dict[uuid.UUID, uuid.UUID],
    competitors_by_id: dict[uuid.UUID, Competitor],
) -> dict[str, list]:
    """
    Сначала primary: competitor_id на новости или competitor_id источника.
    Если primary нет — по competitor_mentions (упоминание в тексте, без ложных срабатываний в URL).
    """
    out: dict[str, list] = defaultdict(list)
    for n in news:
        pid = _primary_competitor_id(n, source_comp_map)
        if pid:
            cname = competitors_map.get(str(pid), str(pid))
            out[cname].append(n)
            continue
        for cid in filter_competitor_mentions(n, competitors_by_id):
            cname = competitors_map.get(str(cid), str(cid))
            out[cname].append(n)
    return dict(out)


def _group_developer_news(
    news: list,
    developers_map: dict[str, str],
    source_dev_map: dict[uuid.UUID, uuid.UUID],
    developers_by_id: dict[uuid.UUID, Developer],
) -> dict[str, list]:
    """
    Сначала primary: developer_id на новости или developer_id источника (канал Самолёт и т.д.).
    Если primary нет — по developer_mentions (как у конкурентов).
    """
    out: dict[str, list] = defaultdict(list)
    for n in news:
        pid = _primary_developer_id(n, source_dev_map)
        if pid:
            dname = developers_map.get(str(pid), str(pid))
            out[dname].append(n)
            continue
        for did in filter_developer_mentions(n, developers_by_id):
            dname = developers_map.get(str(did), str(did))
            out[dname].append(n)
    return dict(out)


def _group_region_news(
    news: list,
    region_map: dict[str, str],
    regions_by_id: dict[uuid.UUID, Region],
    source_region_map: dict[uuid.UUID, list[uuid.UUID]],
) -> dict[str, list]:
    out: dict[str, list] = defaultdict(list)
    for n in news:
        rids = effective_region_ids(n, regions_by_id, source_region_map)
        if rids:
            for rid in rids:
                out[region_map.get(str(rid), str(rid))].append(n)
        else:
            out["Без региона"].append(n)
    return dict(out)


def fetch_report_data(
    db: Session,
    *,
    date_from: date,
    date_to: date,
    period_month: date | None = None,
    include_news: bool = True,
    include_indicators: bool = True,
    include_regions: bool = True,
) -> dict[str, Any]:
    """Fetch raw data for report period. period_month: строгая фильтрация по месяцу."""
    dt_from = datetime.combine(date_from, datetime.min.time(), tzinfo=timezone.utc)
    dt_to = datetime.combine(date_to, datetime.max.time(), tzinfo=timezone.utc)

    news_items = []
    if include_news:
        q = db.query(NewsItem)
        if period_month is not None:
            q = q.filter(NewsItem.period_month == period_month)
        else:
            q = q.filter(
                and_(
                    NewsItem.published_at >= dt_from,
                    NewsItem.published_at <= dt_to,
                )
            )
        news_items = (
            q.order_by(NewsItem.published_at.desc().nullslast())
            .limit(MAX_NEWS_ITEMS_PER_REPORT)
            .all()
        )

    daily_indicators = []
    parsed_indicators = []
    if include_indicators:
        daily_indicators = (
            db.query(IndicatorDaily)
            .filter(
                IndicatorDaily.series == IndicatorSeries.CNY_RUB,
                IndicatorDaily.period_date >= date_from,
                IndicatorDaily.period_date <= date_to,
            )
            .order_by(IndicatorDaily.period_date.asc())
            .all()
        )
        all_parsed = (
            db.query(ParsedIndicator)
            .order_by(ParsedIndicator.indicator_name.asc(), ParsedIndicator.created_at.asc())
            .limit(5000)
            .all()
        )
        parsed_indicators = filter_parsed_indicators_for_period(all_parsed, date_from, date_to)

    indicator_telegram_posts = []
    if include_indicators:
        tg_cfg = get_indicator_telegram_config(db)
        if tg_cfg.get("include_in_report", True):
            indicator_telegram_posts = fetch_indicator_telegram_posts_for_period(
                db, date_from=date_from, date_to=date_to
            )

    regions_list = []
    if include_regions:
        regions_list = db.query(Region).filter(Region.is_active.is_(True)).order_by(Region.name).all()

    return {
        "news": news_items,
        "daily_indicators": daily_indicators,
        "parsed_indicators": parsed_indicators,
        "indicator_telegram_posts": indicator_telegram_posts,
        "regions": regions_list,
    }


def fetch_report_chart_indicators(
    db: Session,
    *,
    date_to: date,
    parsed_indicator_names: set[str],
) -> tuple[list[IndicatorDaily], list[ParsedIndicator]]:
    """Fetch historical chart context without widening the period sent to AI."""
    cny_start = date_to - timedelta(days=REPORT_CHART_CNY_HISTORY_DAYS - 1)
    daily = (
        db.query(IndicatorDaily)
        .filter(
            IndicatorDaily.series == IndicatorSeries.CNY_RUB,
            IndicatorDaily.period_date >= cny_start,
            IndicatorDaily.period_date <= date_to,
        )
        .order_by(IndicatorDaily.period_date.asc())
        .all()
    )

    names = {name.strip() for name in parsed_indicator_names if name and name.strip()}
    if not names:
        return daily, []

    cutoff = (date_to.year, date_to.month, date_to.day)
    rows = (
        db.query(ParsedIndicator)
        .filter(ParsedIndicator.indicator_name.in_(names))
        .all()
    )
    grouped: dict[str, list[ParsedIndicator]] = defaultdict(list)
    for row in rows:
        start, end = period_bounds(str(row.period or ""))
        if start == (9999, 99, 99) or end > cutoff:
            continue
        grouped[row.indicator_name].append(row)

    parsed: list[ParsedIndicator] = []
    for name in sorted(grouped):
        history = sorted(grouped[name], key=lambda row: period_sort_key(str(row.period or "")))
        parsed.extend(history)
    return daily, parsed


def get_report_data_for_pdf(
    db: Session,
    *,
    date_from: date,
    date_to: date,
    period_month: date | None = None,
    include_news: bool = True,
    include_indicators: bool = True,
    include_regions: bool = True,
    section_settings: ReportSectionSettings | None = None,
) -> dict[str, Any]:
    """
    Fetch raw data for PDF with resolved names (source, region).
    Returns structured data for pdf_builder.
    """
    raw = fetch_report_data(
        db,
        date_from=date_from,
        date_to=date_to,
        period_month=period_month,
        include_news=include_news,
        include_indicators=include_indicators,
        include_regions=include_regions,
    )
    chart_daily_indicators, chart_parsed_indicators = fetch_report_chart_indicators(
        db,
        date_to=date_to,
        parsed_indicator_names={row.indicator_name for row in raw["parsed_indicators"]},
    ) if include_indicators else ([], [])
    news = raw["news"]
    regions_list = raw["regions"]
    region_map = {str(r.id): r.name for r in regions_list}
    source_dev_map, source_comp_map, source_region_map = _load_source_entity_maps(db, news)
    competitors_by_id = _active_competitors_by_id(db)
    developers_by_id = _active_developers_by_id(db)
    regions_by_id = _active_regions_by_id(db)

    source_ids = {n.source_id for n in news if n.source_id}
    sources_map: dict[str, str] = {}
    if source_ids:
        for s in db.query(Source).filter(Source.id.in_(source_ids)).all():
            sources_map[str(s.id)] = (
                s.name or s.base_url or s.feed_url or (f"@{s.tg_channel_username}" if s.tg_channel_username else str(s.id))
            )

    competitor_ids: set[uuid.UUID] = set()
    for n in news:
        pid_c = _primary_competitor_id(n, source_comp_map)
        if pid_c:
            competitor_ids.add(pid_c)
        competitor_ids.update(n.competitor_mentions or [])
    competitor_ids.update(source_comp_map.values())
    competitors_map: dict[str, str] = {}
    if competitor_ids:
        for c in db.query(Competitor).filter(Competitor.id.in_(competitor_ids)).all():
            competitors_map[str(c.id)] = c.name or str(c.id)

    developer_ids: set[uuid.UUID] = set()
    for n in news:
        pid_d = _primary_developer_id(n, source_dev_map)
        if pid_d:
            developer_ids.add(pid_d)
        developer_ids.update(n.developer_mentions or [])
    developer_ids.update(source_dev_map.values())
    developers_map: dict[str, str] = {}
    if developer_ids:
        for d in db.query(Developer).filter(Developer.id.in_(developer_ids)).all():
            developers_map[str(d.id)] = d.name or str(d.id)

    news_by_competitor = _group_competitor_news(
        [n for n in news if _is_competitor_news(n, source_comp_map, competitors_by_id)],
        competitors_map,
        source_comp_map,
        competitors_by_id,
    )
    news_by_developer = _group_developer_news(
        [n for n in news if _is_developer_news(n, source_dev_map, developers_by_id)],
        developers_map,
        source_dev_map,
        developers_by_id,
    )
    settings = section_settings or parse_report_section_settings({})
    if not include_news:
        settings = ReportSectionSettings(
            include_news=False,
            include_indicators=settings.include_indicators,
            include_regions=False,
            include_competitors=False,
            include_developers=False,
            include_general_news=False,
            include_clusters=False,
            include_region_unassigned=False,
            disabled_competitor_ids=settings.disabled_competitor_ids,
            disabled_developer_ids=settings.disabled_developer_ids,
            disabled_region_ids=settings.disabled_region_ids,
        )

    for name, empty in _competitors_with_enabled_sources(db, settings).items():
        news_by_competitor.setdefault(name, empty)
    for name, empty in _developers_with_enabled_sources(db, settings).items():
        news_by_developer.setdefault(name, empty)

    news_by_competitor = filter_competitor_groups(news_by_competitor, competitors_map, settings)
    news_by_developer = filter_developer_groups(news_by_developer, developers_map, settings)

    news_general: list = []
    if settings.include_general_news:
        for n in news:
            if not _is_competitor_news(n, source_comp_map, competitors_by_id) and not _is_developer_news(
                n, source_dev_map, developers_by_id
            ):
                news_general.append(n)

    # Group news by region
    news_by_region: dict[str, list] = {}
    if settings.include_regions:
        for r in regions_list:
            if str(r.id) not in settings.disabled_region_ids:
                news_by_region[r.name] = []
        if settings.include_region_unassigned:
            news_by_region[REGION_UNASSIGNED_LABEL] = []
        for n in news:
            rids = effective_region_ids(n, regions_by_id, source_region_map)
            if rids:
                for rid in rids:
                    rid_s = str(rid)
                    if rid_s in settings.disabled_region_ids:
                        continue
                    rname = region_map.get(rid_s, rid_s)
                    if rname not in news_by_region:
                        news_by_region[rname] = []
                    news_by_region[rname].append(n)
            elif settings.include_region_unassigned:
                news_by_region[REGION_UNASSIGNED_LABEL].append(n)

    # Group news by channel (source)
    news_by_channel: dict[str, list] = {}
    for n in news:
        ch = sources_map.get(str(n.source_id), "Без источника") if n.source_id else "Без источника"
        if ch not in news_by_channel:
            news_by_channel[ch] = []
        news_by_channel[ch].append(n)

    return {
        "news": news,
        "news_by_competitor": news_by_competitor,
        "news_by_developer": news_by_developer,
        "news_general": news_general,
        "news_by_region": news_by_region,
        "news_by_channel": news_by_channel,
        "daily_indicators": raw["daily_indicators"],
        "parsed_indicators": raw["parsed_indicators"],
        "chart_daily_indicators": chart_daily_indicators,
        "chart_parsed_indicators": chart_parsed_indicators,
        "indicator_telegram_sections": build_indicator_telegram_sections(
            db, raw.get("indicator_telegram_posts") or []
        ),
        "regions": regions_list,
        "report_config": {},
        "period": {"date_from": str(date_from), "date_to": str(date_to)},
    }


def process_section_with_ai(
    *,
    provider: str,
    api_key: str,
    model: str,
    prompt: str,
    data: str,
    max_retries: int = 0,
    retry_base_seconds: float = 5.0,
    log_label: str = "report-section",
    cancel: threading.Event | None = None,
) -> str:
    """Process section with AI. Returns processed text or raises AIValidationError."""
    return call_provider(
        provider=provider,
        api_key=api_key,
        model=model,
        prompt=prompt,
        data=data,
        max_retries=max_retries,
        retry_base_seconds=retry_base_seconds,
        log_label=log_label,
        cancel=cancel,
    )


def _process_ai_report_section(
    *,
    provider: str,
    api_key: str,
    model: str,
    prompt: str,
    data: str,
    link_hint: bool = True,
    max_retries: int = 0,
    retry_base_seconds: float = 5.0,
    log_label: str = "report-section",
    cancel: threading.Event | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """
    ИИ с инструкцией вернуть JSON-секцию; при успешном разборе — markdown + dict для HTML/PDF.
    При ошибке парсинга — сырой ответ модели и json=None.
    """
    instructions = prompt.strip()
    if link_hint:
        instructions += _AI_LINK_INSTRUCTION
    instructions += REPORT_SECTION_JSON_INSTRUCTION
    raw = process_section_with_ai(
        provider=provider,
        api_key=api_key,
        model=model,
        prompt=instructions,
        data=data,
        max_retries=max_retries,
        retry_base_seconds=retry_base_seconds,
        log_label=log_label,
        cancel=cancel,
    )
    d = try_parse_report_section(raw)
    if d:
        md = section_dict_to_markdown(d)
        if md.strip() or d.get("headline") or d.get("lead") or d.get("paragraphs") or d.get("bullets") or d.get("closing"):
            return md, d
    return raw, None


def _parse_report_month(s: str | None) -> tuple[date, date, date | None] | None:
    """Parse 'YYYY-MM' -> (date_from, date_to, period_month). Returns None if invalid."""
    if not s or len(s) != 7 or s[4] != "-":
        return None
    try:
        y, m = int(s[:4]), int(s[5:7])
        if 1 <= m <= 12 and 2000 <= y <= 2100:
            from calendar import monthrange
            first = date(y, m, 1)
            last = date(y, m, monthrange(y, m)[1])
            return (first, last, first)
    except (ValueError, KeyError):
        pass
    return None


def _emit_progress(cb: ProgressCallback | None, event: dict[str, Any]) -> None:
    if cb:
        cb(event)


def generate_report(
    db: Session,
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    date_range_days: int | None = None,
    report_month: str | None = None,
    progress: ProgressCallback | None = None,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """
    Generate report: fetch data, process with AI per section, return processed data for PDF.
    report_month ("YYYY-MM") — приоритет: строго данные за месяц, без смешения с другими месяцами.
    cancel — кооперативная отмена (новый generate-stream / перезагрузка).
    """
    report_cfg = get_report_config(db)
    section_settings = parse_report_section_settings(report_cfg)
    period_month_val: date | None = None

    if report_month is None:
        report_month = report_cfg.get("report_month")

    if report_month:
        parsed = _parse_report_month(report_month)
        if parsed:
            date_from, date_to, period_month_val = parsed

    if date_from is None or date_to is None:
        if date_range_days is None:
            date_range_days = report_cfg.get("date_range_days", 30)
        if date_to is None:
            date_to = date.today()
        if date_from is None:
            date_from = date_to - timedelta(days=date_range_days)

    ai_cfg = get_ai_config(db)
    runtime = runtime_from_config(ai_cfg)
    ai_stats = AIProcessingStats()

    raise_if_cancelled(cancel, step="before_fetch")
    raw = fetch_report_data(
        db,
        date_from=date_from,
        date_to=date_to,
        period_month=period_month_val,
        include_news=report_cfg.get("include_news", True),
        include_indicators=report_cfg.get("include_indicators", True),
        include_regions=report_cfg.get("include_regions", True),
    )

    result: dict[str, Any] = {
        "report_config": {
            "title": report_cfg.get("title", "Аналитический отчёт"),
            "subtitle": report_cfg.get("subtitle", ""),
            "company_name": report_cfg.get("company_name", ""),
            "company_address": report_cfg.get("company_address", ""),
            "footer_text": report_cfg.get("footer_text", ""),
        },
        "period": {"date_from": str(date_from), "date_to": str(date_to)},
        "processed_news": None,
        "processed_competitors": None,
        "processed_indicators": None,
        "processed_regions": None,
        "processed_clusters": None,
        "processed_news_json": None,
        "processed_indicators_json": None,
        "indicator_telegram_sections": [],
        "processed_clusters_json": None,
        "processed_competitors_by_name": {},
        "processed_developers_by_name": {},
        "processed_regions_by_name": {},
        "processed_competitors_by_name_json": {},
        "processed_developers_by_name_json": {},
        "processed_regions_by_name_json": {},
        "processed_raw": raw,
        "ai_stats": {},
    }

    def _run_ai(
        *,
        label: str,
        title: str,
        prompt: str,
        data: str,
        link_hint: bool = True,
    ) -> tuple[str, dict[str, Any] | None]:
        raise_if_cancelled(cancel, step=label)
        if not runtime.api_key or not prompt.strip():
            _emit_progress(
                progress,
                {"type": "step_skip", "step_id": label, "title": title, "reason": "no_api_or_prompt"},
            )
            return "", None
        _emit_progress(
            progress,
            {
                "type": "step_send",
                "step_id": label,
                "title": title,
                "chars_in": len(data),
                "prompt_chars": len(prompt),
            },
        )
        pause_before_ai_call(runtime.request_delay_seconds, label=label, cancel=cancel)
        raise_if_cancelled(cancel, step=label)
        ai_stats.calls += 1
        try:
            text, payload = _process_ai_report_section(
                provider=runtime.provider,
                api_key=runtime.api_key,
                model=runtime.model,
                prompt=prompt,
                data=data,
                link_hint=link_hint,
                max_retries=runtime.max_retries,
                retry_base_seconds=runtime.retry_base_seconds,
                log_label=label,
                cancel=cancel,
            )
            ai_stats.succeeded += 1
            preview = (text or "").strip().replace("\n", " ")[:400]
            _emit_progress(
                progress,
                {
                    "type": "step_receive",
                    "step_id": label,
                    "title": title,
                    "ok": True,
                    "chars_out": len(text or ""),
                    "preview": preview,
                },
            )
            return text, payload
        except AIValidationError as e:
            ai_stats.failed += 1
            ai_stats.labels_failed.append(label)
            err = str(e)
            _emit_progress(
                progress,
                {
                    "type": "step_receive",
                    "step_id": label,
                    "title": title,
                    "ok": False,
                    "error": err,
                },
            )
            return f"[Ошибка ИИ: {err}]", None

    all_news = raw["news"]
    source_dev_map, source_comp_map, source_region_map = _load_source_entity_maps(db, all_news)
    competitors_by_id = _active_competitors_by_id(db)
    developers_by_id = _active_developers_by_id(db)
    regions_by_id = _active_regions_by_id(db)

    competitor_news = [n for n in all_news if _is_competitor_news(n, source_comp_map, competitors_by_id)]
    developer_news = [n for n in all_news if _is_developer_news(n, source_dev_map, developers_by_id)]
    general_news = [
        n
        for n in all_news
        if not _is_competitor_news(n, source_comp_map, competitors_by_id)
        and not _is_developer_news(n, source_dev_map, developers_by_id)
    ]

    competitor_names_map: dict[str, str] = {}
    c_ids: set[uuid.UUID] = set()
    for n in competitor_news:
        pid_c = _primary_competitor_id(n, source_comp_map)
        if pid_c:
            c_ids.add(pid_c)
        c_ids.update(n.competitor_mentions or [])
    c_ids.update(source_comp_map.values())
    if c_ids:
        for c in db.query(Competitor).filter(Competitor.id.in_(c_ids)).all():
            competitor_names_map[str(c.id)] = c.name or str(c.id)

    developer_names_map: dict[str, str] = {}
    d_ids: set[uuid.UUID] = set()
    for n in developer_news:
        pid_d = _primary_developer_id(n, source_dev_map)
        if pid_d:
            d_ids.add(pid_d)
        d_ids.update(n.developer_mentions or [])
    d_ids.update(source_dev_map.values())
    if d_ids:
        for d in db.query(Developer).filter(Developer.id.in_(d_ids)).all():
            developer_names_map[str(d.id)] = d.name or str(d.id)

    region_map: dict[str, str] = {}
    for r in raw.get("regions", []):
        region_map[str(r.id)] = r.name
    competitor_groups = _group_competitor_news(
        competitor_news, competitor_names_map, source_comp_map, competitors_by_id
    )
    developer_groups = _group_developer_news(
        developer_news, developer_names_map, source_dev_map, developers_by_id
    )
    for name, empty in _competitors_with_enabled_sources(db, section_settings).items():
        competitor_groups.setdefault(name, empty)
    for name, empty in _developers_with_enabled_sources(db, section_settings).items():
        developer_groups.setdefault(name, empty)
    competitor_groups = filter_competitor_groups(competitor_groups, competitor_names_map, section_settings)
    developer_groups = filter_developer_groups(developer_groups, developer_names_map, section_settings)
    region_groups = filter_region_groups(
        _group_region_news(all_news, region_map, regions_by_id, source_region_map),
        region_map,
        section_settings,
    )

    if not section_settings.include_general_news:
        general_news = []

    general_news_themes = normalize_general_news_themes(report_cfg.get("general_news_themes"))
    general_news_themed = group_general_news_by_themes(general_news, general_news_themes)

    plan_steps: list[dict[str, str]] = []
    if section_settings.include_competitors and competitor_groups and (ai_cfg.get("prompt_competitors") or "").strip() and runtime.api_key:
        for cname in sorted(competitor_groups.keys()):
            plan_steps.append({"step_id": f"competitor:{cname}", "title": f"Конкурент: {cname}"})
    if section_settings.include_developers and developer_groups:
        prompt_dev_chk = (ai_cfg.get("prompt_developers") or "").strip() or (ai_cfg.get("prompt_competitors") or "").strip()
        if prompt_dev_chk and runtime.api_key:
            for dname in sorted(developer_groups.keys()):
                plan_steps.append({"step_id": f"developer:{dname}", "title": f"Застройщик: {dname}"})
    if section_settings.include_general_news and general_news_themed and (ai_cfg.get("prompt_news") or "").strip() and runtime.api_key:
        for ti, (theme_title, theme_items) in enumerate(general_news_themed, 1):
            n_batches = len(_split_news_for_ai_batches(theme_items, AI_NEWS_DATA_BUDGET_CHARS, snippet_chars=320))
            if n_batches == 1:
                plan_steps.append({"step_id": f"news:general:{ti}", "title": f"Общие: {theme_title}"})
            else:
                for bi in range(n_batches):
                    plan_steps.append(
                        {
                            "step_id": f"news:general:{ti}:{bi + 1}",
                            "title": f"Общие: {theme_title} ({bi + 1}/{n_batches})",
                        }
                    )
    if section_settings.include_indicators and (ai_cfg.get("prompt_indicators") or "").strip() and runtime.api_key:
        plan_steps.append({"step_id": "indicators", "title": "Индикаторы"})
    if section_settings.include_regions and (ai_cfg.get("prompt_regions") or "").strip() and runtime.api_key:
        for rname in sorted(region_groups.keys()):
            if region_groups.get(rname):
                plan_steps.append({"step_id": f"region:{rname}", "title": f"Регион: {rname}"})
    if section_settings.include_clusters and all_news and (ai_cfg.get("prompt_clusters") or "").strip() and runtime.api_key:
        plan_steps.append({"step_id": "clusters", "title": "Кластеры новостей"})

    _emit_progress(
        progress,
        {
            "type": "plan",
            "total_steps": len(plan_steps),
            "steps": plan_steps,
            "provider": runtime.provider,
            "model": runtime.model,
        },
    )

    if section_settings.include_competitors and competitor_groups:
        prompt_comp = (ai_cfg.get("prompt_competitors") or "").strip()
        competitor_id_by_name = {v: uuid.UUID(k) for k, v in competitor_names_map.items()}
        for cname, items in sorted(competitor_groups.items()):
            cid = competitor_id_by_name.get(cname)
            scoped = (
                [n for n in items if _news_belongs_to_competitor(n, cid, source_comp_map, competitors_by_id)]
                if cid
                else items
            )
            entity_data = _serialize_news_for_ai(
                scoped,
                competitor_names=competitor_names_map,
                section_subject=cname,
                max_chars=AI_NEWS_DATA_BUDGET_CHARS,
            )
            if prompt_comp and runtime.api_key:
                text, payload = _run_ai(
                    label=f"competitor:{cname}",
                    title=f"Конкурент: {cname}",
                    prompt=prompt_comp,
                    data=entity_data,
                )
                result["processed_competitors_by_name"][cname] = text
                if payload is not None:
                    result["processed_competitors_by_name_json"][cname] = payload
            else:
                result["processed_competitors_by_name"][cname] = _simple_news_summary_linked(
                    scoped, title=f"Конкурент {cname}"
                )

    if section_settings.include_developers and developer_groups:
        prompt_dev = (ai_cfg.get("prompt_developers") or "").strip() or (ai_cfg.get("prompt_competitors") or "").strip()
        for dname, items in sorted(developer_groups.items()):
            entity_data = _serialize_news_for_ai(
                items,
                section_subject=dname,
                max_chars=AI_NEWS_DATA_BUDGET_CHARS,
            )
            if prompt_dev and runtime.api_key:
                text, payload = _run_ai(
                    label=f"developer:{dname}",
                    title=f"Застройщик: {dname}",
                    prompt=prompt_dev,
                    data=entity_data,
                )
                result["processed_developers_by_name"][dname] = text
                if payload is not None:
                    result["processed_developers_by_name_json"][dname] = payload
            else:
                result["processed_developers_by_name"][dname] = _simple_news_summary_linked(items, title=f"Застройщик {dname}")

    if section_settings.include_general_news and general_news_themed:
        prompt_news = (ai_cfg.get("prompt_news") or "").strip()
        if prompt_news and runtime.api_key:
            theme_results: list[tuple[str, dict[str, Any]]] = []
            fallback_texts: list[str] = []
            for ti, (theme_title, theme_items) in enumerate(general_news_themed, 1):
                batches = _split_news_for_ai_batches(
                    theme_items, AI_NEWS_DATA_BUDGET_CHARS, snippet_chars=320
                )
                batch_payloads: list[dict[str, Any]] = []
                for bi, batch in enumerate(batches, 1):
                    header = _general_news_theme_batch_header(
                        theme_title=theme_title,
                        batch_index=bi,
                        batch_total=len(batches),
                        total_in_theme=len(theme_items),
                    )
                    data_str = _serialize_news_batch(batch, snippet_chars=320, header_lines=header)
                    if len(data_str) > AI_NEWS_DATA_BUDGET_CHARS:
                        data_str = data_str[: AI_NEWS_DATA_BUDGET_CHARS - 40] + "\n\n[... обрезано ...]"
                    step_label = f"news:general:{ti}" if len(batches) == 1 else f"news:general:{ti}:{bi}"
                    step_title = f"Общие: {theme_title}" + (
                        f" ({bi}/{len(batches)})" if len(batches) > 1 else ""
                    )
                    text, payload = _run_ai(
                        label=step_label,
                        title=step_title,
                        prompt=prompt_news,
                        data=data_str,
                    )
                    if payload is not None:
                        batch_payloads.append(payload)
                    elif text and not str(text).startswith("[Ошибка ИИ"):
                        parsed = try_parse_report_section(text)
                        if parsed:
                            batch_payloads.append(parsed)
                    fallback_texts.append(text)
                merged_theme = merge_report_section_payloads(batch_payloads) if batch_payloads else {}
                if merged_theme:
                    # Даже если ИИ положил всё в subsections — flatten внутри build_general_news_section
                    theme_results.append((theme_title, merged_theme))
                elif theme_items:
                    theme_results.append((theme_title, _theme_fallback_payload(theme_title, theme_items)))
            merged = build_general_news_section(theme_results)
            if merged:
                result["processed_news_json"] = merged
                result["processed_news"] = section_dict_to_markdown(merged)
            else:
                result["processed_news"] = "\n\n".join(t for t in fallback_texts if t)
        else:
            result["processed_news"] = _simple_news_summary_linked(general_news, title="Общие новости")

    if section_settings.include_indicators:
        tg_sections = build_indicator_telegram_sections(db, raw.get("indicator_telegram_posts") or [])
        tg_cfg = get_indicator_telegram_config(db)
        if tg_sections and tg_cfg.get("ai_in_report"):
            prompt_tg = (ai_cfg.get("prompt_indicator_telegram") or ai_cfg.get("prompt_indicators") or "").strip()
            ai_by_title: dict[str, tuple[str | None, dict[str, Any] | None]] = {}
            if prompt_tg and runtime.api_key:
                for sec in tg_sections:
                    title = str(sec.get("title") or "")
                    data_tg = serialize_section_for_ai(sec)
                    text, payload = _run_ai(
                        label=f"indicator_tg:{title}",
                        title=title,
                        prompt=prompt_tg,
                        data=data_tg,
                        link_hint=False,
                    )
                    ai_by_title[title] = (text, payload)
            tg_sections = merge_ai_into_sections(tg_sections, ai_by_title)
        result["indicator_telegram_sections"] = tg_sections

        prompt_ind = (ai_cfg.get("prompt_indicators") or "").strip()
        data_str = _serialize_indicators(
            raw["daily_indicators"],
            raw["parsed_indicators"],
            date_from=date_from,
            date_to=date_to,
        )
        if prompt_ind and runtime.api_key:
            text, payload = _run_ai(
                label="indicators",
                title="Индикаторы",
                prompt=prompt_ind,
                data=data_str,
                link_hint=False,
            )
            result["processed_indicators"] = text
            if payload is not None:
                result["processed_indicators_json"] = payload
        else:
            result["processed_indicators"] = data_str

    if section_settings.include_regions:
        prompt_reg = (ai_cfg.get("prompt_regions") or "").strip()
        if prompt_reg:
            prompt_reg = f"{prompt_reg}\n\n{_REGION_SUMMARY_GUARDRAILS}"
        region_id_by_name = {v: uuid.UUID(k) for k, v in region_map.items()}
        for rname, items in sorted(region_groups.items()):
            if not items:
                continue
            rid = region_id_by_name.get(rname)
            scoped = (
                [n for n in items if rid and rid in effective_region_ids(n, regions_by_id, source_region_map)]
                if rid
                else items
            )
            if not scoped:
                continue
            entity_data = _serialize_news_for_ai(
                scoped,
                section_subject=rname,
                subject_instruction=(
                    f"Саммари относится только к региону «{rname}». "
                    "Случайное упоминание города или округа в общероссийской новости не делает её региональным событием. "
                    "Не используй такую новость как факт о регионе."
                ),
                max_chars=AI_NEWS_DATA_BUDGET_CHARS,
            )
            if prompt_reg and runtime.api_key:
                text, payload = _run_ai(
                    label=f"region:{rname}",
                    title=f"Регион: {rname}",
                    prompt=f"{prompt_reg}\n\nРегион отчёта: «{rname}».",
                    data=entity_data,
                )
                result["processed_regions_by_name"][rname] = text
                if payload is not None:
                    result["processed_regions_by_name_json"][rname] = payload
            else:
                result["processed_regions_by_name"][rname] = _simple_news_summary_linked(scoped, title=f"Регион {rname}")

    # Кластеры похожих новостей (главная новость входит в выборку отчёта)
    if section_settings.include_clusters and all_news:
        news_id_set = frozenset(n.id for n in all_news)
        clusters_list = _fetch_clusters_for_report(db, news_id_set)
        if clusters_list:
            prompt_cl = (ai_cfg.get("prompt_clusters") or "").strip()
            data_str = _serialize_clusters(db, clusters_list)
            if prompt_cl and runtime.api_key:
                text, payload = _run_ai(
                    label="clusters",
                    title="Кластеры новостей",
                    prompt=prompt_cl,
                    data=data_str,
                )
                result["processed_clusters"] = text
                if payload is not None:
                    result["processed_clusters_json"] = payload
            else:
                result["processed_clusters"] = data_str

    result["ai_stats"] = {
        **ai_stats.to_dict(),
        "request_delay_seconds": runtime.request_delay_seconds,
        "max_retries": runtime.max_retries,
    }

    # Remove raw from payload for response (optional)
    if "processed_raw" in result:
        del result["processed_raw"]

    ready = ai_stats.calls == 0 or ai_stats.succeeded > 0
    _emit_progress(
        progress,
        {
            "type": "ready",
            "ready": ready,
            "message": "Данные от ИИ получены. Можно опубликовать HTML-отчёт." if ready else "ИИ не вернул данных.",
        },
    )

    return result
