"""Keyword scheduling and aggregate counters. Persist no posting text here."""

import json
from datetime import datetime, timezone

from app.pipeline.candidates import config
from app.vault.frontmatter import atomic_write_text


def tiers(terms):
    levels = {
        t: i
        for i, group in enumerate(config("search_keywords")["tiers"])
        for t in group
    }
    for row in config("company_watchlist"):
        for term in row["fallback_queries"]:
            levels.setdefault(term, row["priority"])
    for term in terms:
        levels.setdefault(
            term,
            4
            if any(x in term for x in ["게임", "뷰티", "화장품", "gaming", "beauty"])
            else 3,
        )
    return levels


def due(levels, history, count, now):
    """Normalized lateness plus one oldest-attempt slot even under overload."""
    hours = config("search_keywords")["hours"]

    def age(key, field):
        value = history.get(key, {}).get(field)
        return (
            (now - datetime.fromisoformat(value)).total_seconds() / 3600
            if value
            else None
        )

    def rank(k):
        elapsed = age(k, "success")
        attempted = age(k, "attempt")
        delay = hours[levels[k]]
        return (
            attempted is not None
            and (attempted < 1 or elapsed is None and attempted < delay),
            levels[k] != 0
            or (
                attempted is not None
                and attempted < delay
                and elapsed is not None
                and elapsed > attempted
            ),
            -(elapsed / delay if elapsed is not None else 1.1 + 1 / delay),
            levels[k],
            k,
        )

    ready = [
        k
        for k in levels
        if age(k, "success") is None or age(k, "success") >= hours[levels[k]]
    ]
    selected = sorted(ready, key=rank)[:count]
    if selected:
        oldest = min(
            ready, key=lambda k: (history.get(k, {}).get("attempt", ""), levels[k], k)
        )
        if oldest not in selected:
            selected[-1] = oldest
    return selected


def read(path):
    return json.loads(path.read_text(encoding="utf8")) if path.exists() else {}


def record(settings, collector, metrics, items):
    path = settings.radar_root / "_System" / "career_metrics.json"
    data = read(path)
    source = data.setdefault(metrics.source, {})
    source["last"] = {
        k: v
        for k, v in metrics.model_dump(mode="json").items()
        if k not in ("errors", "keyword_results")
    }
    source["excluded"] = getattr(collector, "exclusions", {})
    perf = source.setdefault("queries", {})
    counts = getattr(collector, "query_counts", {})
    for key in set(counts) | set(metrics.keyword_results):
        row = perf.setdefault(key, {})
        for field, value in metrics.keyword_results.get(key, {}).items():
            row[field] = row.get(field, 0) + value
        row["seen"] = row.get("seen", 0) + counts.get(key, 0)
        row["duplicate_ratio"] = (
            round(row.get("merged", 0) / row["processed"], 3)
            if row.get("processed")
            else None
        )
        if any(
            i.raw_metadata.get("keyword_query") == key
            and not i.raw_metadata.get("detail_error")
            for i in items
        ):
            row["last_api_read" if metrics.source == "saramin" else "last_detail"] = (
                datetime.now(timezone.utc).isoformat()
            )
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))
