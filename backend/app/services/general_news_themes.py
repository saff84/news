"""Тематические подразделы в блоке «Общие новости» отчёта."""

from __future__ import annotations

from typing import Any

from app.parsers.keyword_filter import parse_keyword_list


def default_general_news_themes() -> list[dict[str, Any]]:
    # Без голого «ставк»/«жиль» — иначе почти всё уезжает в первую тему.
    return [
        {
            "title": "Ипотека и ставка",
            "keywords": ["ипотек", "ипотеч", "ключев", "цб", "центробанк", "рефинанс", "ключевая ставка"],
        },
        {
            "title": "Ввод жилья и строительство",
            "keywords": ["ввод жилья", "введен", "росстат", "млн м", "млн кв", "строительн", "сдан ", "сдача"],
        },
        {
            "title": "Законодательство и регулирование",
            "keywords": ["закон", "госдум", "минстрой", "регулир", "норматив", "постановлен"],
        },
        {
            "title": "Рынок и цены",
            "keywords": [
                "цена",
                "цены",
                "ценов",
                "стоимост",
                "продаж",
                "спрос",
                "предложен",
                "рынок",
                "новостро",
                "девелоп",
                "аренд",
            ],
        },
        {
            "title": "Госпрограммы и субсидии",
            "keywords": ["семейн", "льгот", "субсид", "господдерж", "dom.rf", "дом.рф", "госпрограмм"],
        },
        {"title": "Прочее", "keywords": []},
    ]


def normalize_general_news_themes(raw: object) -> list[dict[str, Any]]:
    if isinstance(raw, list) and raw:
        themes: list[dict[str, Any]] = []
        for g in raw:
            if not isinstance(g, dict):
                continue
            title = str(g.get("title") or "").strip()
            if not title:
                continue
            themes.append({"title": title, "keywords": parse_keyword_list(g.get("keywords"))})
        if themes:
            if not any(not t["keywords"] for t in themes):
                themes.append({"title": "Прочее", "keywords": []})
            return themes
    return default_general_news_themes()


def _text_haystack(item: Any) -> str:
    return f"{getattr(item, 'title', '') or ''} {getattr(item, 'snippet', '') or ''}".lower()


def _keyword_score(haystack: str, keywords: list[str]) -> int:
    """Число совпадений; длинные ключи весят больше (предпочтительнее точные фразы)."""
    score = 0
    for kw in keywords:
        if not kw:
            continue
        if kw in haystack:
            score += 2 if len(kw) >= 6 else 1
    return score


def group_general_news_by_themes(
    items: list,
    themes: list[dict[str, Any]],
) -> list[tuple[str, list]]:
    """Разнести общие новости по темам (лучший score по ключам; без ключей — «Прочее»)."""
    if not items:
        return []
    normalized = normalize_general_news_themes(themes)
    buckets: dict[str, list] = {t["title"]: [] for t in normalized}
    catch_all = next((t["title"] for t in reversed(normalized) if not t["keywords"]), "Прочее")

    for n in items:
        haystack = _text_haystack(n)
        best_title: str | None = None
        best_score = 0
        for t in normalized:
            kws = t.get("keywords") or []
            if not kws:
                continue
            score = _keyword_score(haystack, kws)
            if score > best_score:
                best_score = score
                best_title = t["title"]
        if best_title and best_score > 0:
            buckets[best_title].append(n)
        else:
            buckets.setdefault(catch_all, []).append(n)

    return [(t["title"], buckets[t["title"]]) for t in normalized if buckets.get(t["title"])]
