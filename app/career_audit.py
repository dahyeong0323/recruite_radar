"""Read-only V3 projections. Never connect to Telegram, Git, or a paid API."""

import re
from collections import Counter
from datetime import datetime, timezone

from app.collectors.saramin import SaraminCollector
from app.config import ALL_SOURCES
from app.content_watchlist import load_content_watchlist
from app.keyword_plan import read
from app.pipeline.candidates import config
from app.vault.job_fit_audit import reevaluate_fit


def safe(value):
    if isinstance(value, str):
        return re.sub(
            r"[\w.+-]+@[\w.-]+|\b0\d{1,2}[- ]?\d{3,4}[- ]?\d{4}\b|https?://\S+",
            "[redacted]",
            value,
        )
    if isinstance(value, dict):
        return {k: safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [safe(v) for v in value]
    return value


def report(settings, args):
    system = settings.radar_root / "_System"
    stats = read(system / "career_metrics.json")
    if args.command in {"audit-filters", "preview-ranking", "explain-job"}:
        result = reevaluate_fit(settings.radar_root, v3=True, include_unchanged=True, fr_eu_mode=settings.fr_eu_mode if settings.fr_eu_enabled else "off")
        rows = sorted(result["rows"], key=lambda r: -r["job_fit_score"])
        if args.command == "explain-job":
            return safe(
                next(
                    (r for r in rows if r["id"] == args.job_id), {"error": "not found"}
                )
            )
        if args.command == "preview-ranking":
            return safe(
                [
                    {k: v for k, v in r.items() if k not in ("why", "negative")}
                    for r in rows
                ]
            )
        return {
            "sample": len(rows),
            "skipped": len(result["skipped"]),
            "seniority": Counter(r["seniority"] for r in rows),
            "priorities": Counter(r["priority"] for r in rows),
            "eligibility": Counter(r["application_status"] for r in rows),
            "T1": sum("T1" in r["tracks"] for r in rows),
            "runs": {
                k: {f: v for f, v in row.items() if f != "queries"}
                for k, row in stats.items()
            },
        }
    if args.command == "keyword-performance":
        from dataclasses import replace

        collector = SaraminCollector(replace(settings, career_v3=True))
        usage = read(collector.ledger.path)
        now = datetime.now(timezone.utc)
        hours = config("search_keywords")["hours"]
        schedule = {}
        for key, tier in collector.levels.items():
            status = usage.get("schedule", {}).get(key, {})
            last = status.get("success")
            age = (
                (now - datetime.fromisoformat(last)).total_seconds() / 3600
                if last
                else None
            )
            schedule[key] = {
                **status,
                "tier": tier,
                "target_hours": hours[tier],
                "overdue": age is None or age > hours[tier],
                "watermarks": usage.get("watermarks", {}).get(key),
            }
        return {
            "mode": "v3" if settings.career_v3 else "v3 preview",
            "days": usage.get("days", {}),
            "schedule": schedule,
            "continuations": usage.get("continuations", {}),
            "performance": {k: v.get("queries", {}) for k, v in stats.items()},
        }
    states = read(settings.state_path).get("sources", {})
    sources = {}
    for name in ALL_SOURCES:
        status = "configured" if name in settings.enabled_sources else "disabled"
        if status == "configured" and (
            name == "jobkorea"
            and not settings.jobkorea_licensed_access
            or name == "saramin"
            and not settings.saramin_access_key
        ):
            status = "blocked_or_missing_key"
        state = states.get(name, {})
        sources[name] = {
            "status": status,
            **{
                k: state.get(k)
                for k in (
                    "last_success_at",
                    "consecutive_failures",
                    "blocked",
                    "structural_drift",
                )
            },
        }
    if args.command == "source-health":
        return sources
    return {
        "sources": sources,
        "official_registry": [
            {k: r.get(k) for k in ("id", "enabled", "collector", "source_status")}
            for r in load_content_watchlist(settings.project_root)
        ],
        "candidates": config("company_watchlist"),
    }
