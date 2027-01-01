from __future__ import annotations

import json
import threading
from datetime import datetime, timezone, timedelta
from app.keyword_plan import tiers, select_keywords
from app.pipeline.candidates import config
from pathlib import Path
from typing import Any

from app.collectors.base import CollectorBase, CollectorError
from app.models import SourceItem
from app.utils.clock import today
from app.utils.dates import parse_datetime_text
from app.utils.security import safe_exception
from app.utils.text import clean_text
from app.vault.frontmatter import atomic_write_text
from app.content_watchlist import content_company_for, saramin_content_keywords
from app.collectors.company import is_target_posting


SARAMIN_KEYWORDS = [
    "인턴", "투자", "투자심사", "심사역", "벤처캐피탈", "VC", "PE", "PEF", "IB", "기업금융",
    "M&A", "IPO", "ECM", "DCM", "인수금융", "구조화금융", "대체투자", "PF", "Research", "RA",
]
VALID_SORTS = {"pd", "ud"}
_USAGE_LOCK = threading.Lock()


class SaraminQuotaExceeded(CollectorError):
    pass


class ApiUsageLedger:
    def __init__(self, path: Path, *, timezone_name: str, limit: int) -> None:
        self.path = path
        self.timezone_name = timezone_name
        self.limit = limit

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"days": {}, "keyword_cursor": 0}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data,dict) or not isinstance(data.get("days"),dict):
                raise CollectorError("invalid Saramin quota ledger")
            return data
        except (OSError, json.JSONDecodeError) as exc:
            raise CollectorError("unreadable Saramin quota ledger") from exc

    def reserve(self) -> int:
        """Persist a quota reservation immediately before an HTTP attempt."""
        with _USAGE_LOCK:
            data = self._read()
            day = today(self.timezone_name).isoformat()
            days = data.setdefault("days", {})
            used = int(days.get(day, 0))
            if used >= self.limit:
                raise SaraminQuotaExceeded(f"Saramin daily safety ceiling reached ({used}/{self.limit})")
            days[day] = used + 1
            data["updated_at"] = datetime.now(timezone.utc).isoformat()
            atomic_write_text(self.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            return used + 1

    def keyword_window(self, keywords: list[str], count: int, *, cursor_key: str = "keyword_cursor") -> list[str]:
        with _USAGE_LOCK:
            data = self._read()
            if not keywords:
                return []
            count = max(1, min(count, len(keywords)))
            cursor = int(data.get(cursor_key, 0)) % len(keywords)
            selected = [keywords[(cursor + offset) % len(keywords)] for offset in range(count)]
            data[cursor_key] = (cursor + count) % len(keywords)
            atomic_write_text(self.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            return selected

    def query_state(self, keyword: str, stream: str, fallback_min: str | None) -> dict[str, Any]:
        with _USAGE_LOCK:
            data = self._read()
            key = f"{stream}:{keyword}"
            continuation = (data.get("continuations") or {}).get(key)
            if isinstance(continuation, dict):
                return dict(continuation)
            keyword_watermarks = (data.get("watermarks") or {}).get(keyword) or {}
            watermark = keyword_watermarks.get(stream) if stream in keyword_watermarks else fallback_min
            return {"page": 0, "minimum": watermark, "maximum": datetime.now(timezone.utc).isoformat()}

    def initialize_watermarks(self, keywords: list[str], fallbacks: dict[str, str | None]) -> None:
        """Give every keyword its own baseline before rotating query windows."""
        with _USAGE_LOCK:
            data = self._read()
            watermarks = data.setdefault("watermarks", {})
            changed = False
            for keyword in keywords:
                row = watermarks.setdefault(keyword, {})
                for stream, fallback in fallbacks.items():
                    if stream not in row:
                        row[stream] = fallback
                        changed = True
            if changed:
                data["updated_at"] = datetime.now(timezone.utc).isoformat()
                atomic_write_text(self.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    def save_query_progress(self, keyword: str, stream: str, state: dict[str, Any], *, complete: bool) -> None:
        with _USAGE_LOCK:
            data = self._read()
            key = f"{stream}:{keyword}"
            continuations = data.setdefault("continuations", {})
            if complete:
                data.setdefault("watermarks", {}).setdefault(keyword, {})[stream] = state["maximum"]
                continuations.pop(key, None)
            else:
                continuations[key] = state
            data["updated_at"] = datetime.now(timezone.utc).isoformat()
            atomic_write_text(self.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _dig(mapping: Any, *keys: str, default=None):
    current = mapping
    for key in keys:
        if not isinstance(current, dict):
            return default
        current = current.get(key, default)
    return current


def _as_list(value: Any) -> list[dict]:
    if value is None:
        return []
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return [value] if isinstance(value, dict) else []


def _timestamp(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).astimezone()
    except (TypeError, ValueError, OSError):
        return parse_datetime_text(str(value))


class SaraminCollector(CollectorBase):
    source = "saramin"

    def __init__(self, settings, client=None, keywords: list[str] | None = None) -> None:
        super().__init__(settings, client)
        self.api_url = settings.saramin_api_url
        self.access_key = settings.saramin_access_key
        self.keywords = list(dict.fromkeys(keywords or SARAMIN_KEYWORDS))
        self.content_keywords = saramin_content_keywords(settings.project_root) if keywords is None else []
        self.ledger = ApiUsageLedger(
            settings.radar_root / "_System" / "api_usage.json",
            timezone_name=settings.timezone,
            limit=settings.saramin_daily_limit,
        )

        self.reserve_attempt = self.ledger.reserve
        self.planned = settings.career_v3 and keywords is None
        self.fr_keywords = []
        self.pages_scanned = self.postings_scanned = self.detail_fetches = 0
        self.progress = []
        self.attempts = {}
        if self.planned:
            self.levels = tiers([*self.keywords,*self.content_keywords])
            if settings.fr_eu_enabled:
                from app.keyword_plan import fr_terms
                self.fr_keywords = fr_terms(self.levels)
                self.levels.update(dict.fromkeys(self.fr_keywords, 3))
                self.keywords.extend(self.fr_keywords)
            self.ledger.limit = min(470,settings.saramin_daily_limit)
            self.ledger.limit -= min(self.ledger.limit//10,config("search_keywords")["reserve"])
            self.reserve_attempt = self._reserve

    def _reserve(self):
        if self.remaining <= 0:
            raise SaraminQuotaExceeded("per-run budget exhausted")
        self.remaining -= 1
        self.ledger.reserve()

    def commit_cursor(self):
        # A failed batch or Git write leaves all old query windows replayable.
        if not self.planned:
            return
        for key,stream,state,complete in self.progress:
            self.ledger.save_query_progress(key,stream,state,complete=complete)
        with _USAGE_LOCK:
            data = self.ledger._read()
            for key,row in self.attempts.items():
                data.setdefault("schedule",{}).setdefault(key,{}).update(row)
            atomic_write_text(self.ledger.path,json.dumps(data,ensure_ascii=False,indent=2))

    @staticmethod
    def _job_list(payload: dict) -> list[dict]:
        root = payload.get("job-search", payload)
        jobs = root.get("jobs", {}) if isinstance(root, dict) else {}
        return _as_list(jobs.get("job") if isinstance(jobs, dict) else jobs)

    def _source_item(self, job: dict, keyword: str) -> SourceItem | None:
        job_id = str(job.get("id", "")).strip()
        if not job_id:
            return None
        position = job.get("position", {}) if isinstance(job.get("position"), dict) else {}
        company = job.get("company", {}) if isinstance(job.get("company"), dict) else {}
        title = clean_text(position.get("title") or job.get("name") or "")
        if not title:
            return None
        url = str(job.get("url") or f"https://www.saramin.co.kr/zf_user/jobs/view?rec_idx={job_id}")
        location = _dig(position, "location", "name") or _dig(position, "location")
        job_type = clean_text(_dig(position, "job-type", "name"))
        experience = clean_text(_dig(position, "experience-level", "name"))
        education = clean_text(_dig(position, "required-education-level", "name"))
        body_parts = [
            title,
            clean_text(_dig(position, "job-code", "name")),
            job_type,
            experience,
            education,
            clean_text(job.get("keyword")),
        ]
        raw_company = clean_text(_dig(company, "detail", "name") or company.get("name")) or None
        content_company = content_company_for(raw_company, self.settings.project_root)
        fr_candidate = False
        if self.settings.fr_eu_enabled:
            from app.pipeline.fr_eu import candidate
            fr_candidate = candidate(title, raw_company, f"{job_type} {experience}")
            if keyword in self.fr_keywords and not fr_candidate:
                return None
        if not fr_candidate and (content_company or self.planned) and not is_target_posting(title, f"{job_type} {experience}") and (
            not self.planned or not is_target_posting(title, clean_text(_dig(position,"job-code","name"))+" "+experience)
        ):
            return None
        return SourceItem(
            source="saramin", source_id=job_id, source_url=url,
            company_raw=str(content_company["company"]) if content_company else raw_company,
            title_raw=title,
            posted_at=_timestamp(job.get("posting-timestamp") or job.get("posting-date")),
            deadline=_timestamp(job.get("expiration-timestamp") or job.get("expiration-date")),
            application_start=_timestamp(job.get("opening-timestamp")),
            active=str(job.get("active", "1")) == "1",
            body_text="\n".join(part for part in body_parts if part), attachments=[],
            discovered_at=datetime.now().astimezone(),
            raw_metadata={
                "keyword_query": keyword, "api_job": job, "location": location,
                **({"detail_complete": False, "detail_source": "saramin_summary",
                    "fr_eu_only": keyword in self.fr_keywords or fr_candidate and not is_target_posting(title, f"{job_type} {experience}")}
                   if self.settings.fr_eu_enabled else {}),
                "employment_type": job_type or None, "experience_level": experience or None,
                **({"category": "Content"} if content_company else {}),
                "company_id": content_company.get("id") if content_company else None,
                "official_source": False,
            },
        )

    @staticmethod
    def _total(payload: dict) -> int | None:
        root = payload.get("job-search", payload)
        jobs = root.get("jobs", {}) if isinstance(root, dict) else {}
        try:
            return int(jobs.get("total"))
        except (AttributeError, TypeError, ValueError):
            return None

    async def _collect_stream(
        self, *, keyword: str, max_pages: int, filter_name: str | None, filter_value: str | None,
        filter_max: str | None, start_page: int,
        known_ids: set[str], refresh_ids: set[str], results: dict[str, SourceItem],
    ) -> tuple[bool, int]:
        sort = "ud" if filter_name == "updated_min" else "pd"
        if sort not in VALID_SORTS:
            raise CollectorError("unsupported Saramin sort mode")
        scanned = 0
        for page_index in range(start_page, start_page + max_pages):
            params: dict[str, str | int] = {
                "access-key": self.access_key or "", "keywords": keyword, "start": page_index,
                "count": 100, "sort": sort, "fields": "posting-date expiration-date",
            }
            if filter_name and filter_value:
                params[filter_name] = filter_value
            if filter_name and filter_max:
                params[filter_name.replace("_min", "_max")] = filter_max
            payload = await self.get_json(self.api_url, params=params)
            error_payload = payload.get("result") if isinstance(payload.get("result"), dict) else payload
            if error_payload.get("code") not in (None, "", 0, "0"):
                raise CollectorError(f"Saramin API error {error_payload.get('code')}: {clean_text(error_payload.get('message'))}")
            if "job-search" not in payload and "jobs" not in payload:
                raise CollectorError("Saramin response did not contain a jobs result")
            jobs = self._job_list(payload)
            self.pages_scanned += 1
            self.postings_scanned += len(jobs)
            self.query_counts[keyword] = self.query_counts.get(keyword,0)+len(jobs)
            if not jobs:
                return True, page_index + 1
            scanned += len(jobs)
            for job in jobs:
                item = self._source_item(job, keyword)
                if not item:
                    self.exclusions["malformed_or_non_candidate"] = self.exclusions.get("malformed_or_non_candidate",0)+1
                if item and (filter_name == "updated_min" or item.source_id not in known_ids or item.source_id in refresh_ids):
                    if self.planned and item.posted_at and not self.ledger_baseline.get(keyword) and item.posted_at.timestamp() < (datetime.now(timezone.utc)-timedelta(hours=config("search_keywords")["initial_alert_hours"])).timestamp():
                        item.raw_metadata["historical"] = True
                    if self.settings.fr_eu_enabled and item.raw_metadata.get("fr_eu_only"):
                        from app.keyword_plan import mark_fr_query
                        mark_fr_query(item, keyword not in self.ledger_baseline or not item.posted_at)
                    results.setdefault(item.source_id,item)
            total = self._total(payload)
            if total is not None and (page_index + 1) * 100 >= total:
                return True, page_index + 1
        return False, start_page + max_pages

    async def collect(
        self, *, known_ids: set[str] | None = None, refresh_ids: set[str] | None = None,
        overlap_start: datetime | None = None, max_pages: int = 2,
        published_min: str | None = None, updated_min: str | None = None,
    ) -> list[SourceItem]:
        del overlap_start
        if not self.access_key:
            raise CollectorError("SARAMIN_ACCESS_KEY is not configured")
        known_ids, refresh_ids = known_ids or set(), refresh_ids or set()
        results: dict[str, SourceItem] = {}
        successful_queries = 0
        if self.planned:
            current = datetime.now(timezone.utc)
            initial = (current-timedelta(days=config("search_keywords")["backfill_days"])).isoformat()
            streams = [("published_min",initial),("updated_min",initial)]
            self.ledger.initialize_watermarks(list(self.levels),dict(streams))
            data = self.ledger._read()
            total = self.ledger.limit
            self.ledger_baseline = {k:v["success"] for k,v in data.get("schedule",{}).items() if v.get("success")}
            used = data["days"].get(today(self.settings.timezone).isoformat(),0)
            self.remaining = min(max(0,total-used),max(2,total//12))
            size = self.settings.saramin_keywords_per_run+self.settings.saramin_content_keywords_per_run
            keywords = select_keywords(self, self.levels, data.get("schedule", {}), min(size, self.remaining // 2), current)
            self.fr_search_count = len(keywords)
            if self.remaining<2:
                raise SaraminQuotaExceeded("daily safety reserve reached")
            stamp = current.isoformat()
            if not keywords:
                return []
        else:
            self.ledger.initialize_watermarks(
                [*self.keywords, *self.content_keywords], {"published_min": published_min, "updated_min": updated_min}
            )
            streams = [("published_min", published_min), ("updated_min", updated_min)] if published_min and updated_min else [
                ("published_min", published_min) if published_min else ("updated_min", updated_min) if updated_min else ("published_min", None)
            ]
            successful_queries = 0
            finance_keywords = self.ledger.keyword_window(self.keywords, self.settings.saramin_keywords_per_run)
            content_keywords = self.ledger.keyword_window(
                self.content_keywords, self.settings.saramin_content_keywords_per_run,
                cursor_key="content_keyword_cursor",
            ) if self.content_keywords else []
            keywords = list(dict.fromkeys([*finance_keywords, *content_keywords]))
        for keyword in keywords:
            all_complete = True
            for filter_name, filter_value in streams:
                if self.planned:
                    if not self.remaining:
                        all_complete = False
                        break
                    self.attempts[keyword] = {"attempt":stamp}
                stream_name = filter_name
                query = self.ledger.query_state(keyword, stream_name, filter_value)
                try:
                    complete, next_page = await self._collect_stream(
                        keyword=keyword, max_pages=max_pages, filter_name=filter_name, filter_value=query.get("minimum"),
                        filter_max=query.get("maximum"), start_page=int(query.get("page", 0)),
                        known_ids=known_ids, refresh_ids=refresh_ids, results=results,
                    )
                    query["page"] = next_page
                    if self.planned:
                        self.progress.append((keyword,stream_name,query,complete))
                    else:
                        self.ledger.save_query_progress(keyword, stream_name, query, complete=complete)
                    successful_queries += 1
                    if not complete:
                        all_complete = False
                    if not complete and not self.planned:
                        self.errors.append(f"saramin {stream_name}:{keyword}: result set continues at page {next_page}")
                except Exception as error:
                    all_complete = False
                    self.errors.append(safe_exception(f"saramin {stream_name}:{keyword}", error, self.settings.secrets))
            if self.planned and all_complete:
                self.attempts[keyword]["success"] = stamp
        if successful_queries == 0 and self.errors:
            raise CollectorError("all Saramin query streams failed")
        return list(results.values())
