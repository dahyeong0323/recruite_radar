"""Keyword scheduling and aggregate counters. Persist no posting text here."""

import json
from datetime import datetime, timezone

from app.pipeline.candidates import config
from app.vault.frontmatter import atomic_write_text


def fr_terms(terms):
    from app.utils.text import clean_text
    def key(text):
        return "".join(clean_text(text).casefold().split())
    existing = {key(t) for t in terms}
    added = []
    for term in config("fr_eu")["keywords"]:
        if key(term) not in existing:
            added.append(term)
            existing.add(key(term))
    return added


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


def select_keywords(collector, levels, history, count, now, pending=()):
    extra = getattr(collector, "fr_keywords", ())
    regular = {k: v for k, v in levels.items() if k not in extra and k not in pending}
    selected = [k for k in pending if k in levels and k not in extra]
    selected.extend(due(regular, history, count, now))
    selected = selected[:count]
    if extra:
        eligible = {k: levels[k] for k in extra if k in levels}
        candidates = due(eligible, history, 1, now)
        if candidates:
            if len(selected) < count:
                selected.append(next((k for k in pending if k in eligible), candidates[0]))
            else:
                collector.fr_budget_delay = 1
    return selected


def mark_fr_query(item, initial):
    item.raw_metadata.update(fr_eu_only=True, fr_eu_initial=initial)
    if initial:
        item.raw_metadata["historical"] = True


def read(path):
    return json.loads(path.read_text(encoding="utf8")) if path.exists() else {}


def record(settings, collector, metrics, items):
    path = settings.radar_root / "_System" / "career_metrics.json"
    data = read(path)
    source = data.setdefault(metrics.source, {})
    source["last"] = {
        k: v
        for k, v in metrics.model_dump(mode="json").items()
        if k not in ("errors", "keyword_results", "fr_eu_counts")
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


def record_fr_eu(settings, collector, metrics, sent):
    path = settings.radar_root / "_System" / "fr_eu_metrics.json"
    data = read(path)
    source = data.setdefault(metrics.source, {})
    counters = {
        "searches": getattr(collector, "fr_search_count", 0),
        "detail_success": max(0, metrics.detail_fetches - metrics.detail_failures),
        "detail_failed": metrics.detail_failures,
        "budget_delay": getattr(collector, "fr_budget_delay", 0),
        "sent": sent,
        "source_errors": len(metrics.errors),
        **metrics.fr_eu_counts,
    }
    source["last"] = counters
    source["updated_at"] = metrics.started_at.isoformat()
    totals = source.setdefault("totals", {})
    for key, value in counters.items():
        totals[key] = totals.get(key, 0) + value
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))
