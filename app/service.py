from __future__ import annotations

import json
import asyncio
from datetime import timedelta

from app.collectors.kofia import KofiaCollector
from app.collectors.kvca import KvcaCollector
from app.collectors.saramin import SaraminCollector
from app.collectors.vcs import VcsCollector
from app.collectors.company import CompanyCollector
from app.collectors.discovery import JobKoreaCollector, LinkareerCollector
from app.config import Settings
from app.health.metrics import append_run_log
from app.health.monitor import health_state, update_operation_state_async, update_source_state_async, write_health_note
from app.models import CareerFields
from app.models import CURRENT_PARSER_VERSION, ClassificationResult, SourceItem
from app.pipeline.update import IngestionPipeline
from app.telegram.client import TelegramClient
from app.telegram.formatter import job_alert
from app.vault.frontmatter import parse_frontmatter
from app.vault.git_sync import GitSync, git_operation
from app.vault.index import load_index
from app.vault.status import mark_alerted
from app.vault.repository import GLOBAL_VAULT_LOCK
from app.vault.operation_lock import OperationInProgress, operation_lock
from app.telegram.outbox import record_delivery, save_state, failure_receipt, delivery_is_reserved, load_state as load_delivery_state, set_delivery
from app.utils.clock import now, today
from app.utils.security import safe_exception


def can_notify(entry):
    from app.utils.clock import today
    return (entry.status == "active" and entry.user_status not in {"ignored", "unrelated"}
            and entry.application_status != "ineligible"
            and (not entry.deadline or entry.deadline >= today())
            and (not entry.suppressed_fingerprint or entry.suppressed_fingerprint != (entry.material_fingerprint or entry.fingerprint)))


def immediate_route(entry, settings):
    if not can_notify(entry):
        return None
    if not entry.fr_eu_only and entry.priority in {"A", "S"}:
        finance = entry.front_office and entry.sector in {"VC", "CVC", "PE", "IB"}
        consumer = entry.category in {"Content", "Beauty / Consumer", "Gaming / Consumer Internet"}
        if entry.classification_version or (finance or consumer) and entry.seniority in {"Intern", "Trainee"}:
            return "general"
    if settings.fr_eu_enabled and settings.fr_eu_mode == "live" and not entry.fr_eu_suppressed:
        from app.pipeline.fr_eu import eligible_entry
        if eligible_entry(entry, today(settings.timezone)):
            return "fr_eu"
    return None


class RadarService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.pipeline = IngestionPipeline(settings)

    def _known_ids(self, source: str) -> set[str]:
        entries = load_index(self.settings.index_path)
        known: set[str] = set()
        for entry in entries:
            if (
                not entry.detail_complete
                or (entry.parser_version < CURRENT_PARSER_VERSION and entry.status == "active")
                or entry.classification_status == "classification_pending"
            ):
                continue
            if entry.source_ids.get(source):
                known.add(entry.source_ids[source])
            known.update(entry.source_id_history.get(source, []))
        return known

    def _git(self) -> GitSync:
        return GitSync(
            self.settings.vault_root, branch=self.settings.branch,
            radar_relative_path=self.settings.vault_relative_path, dry_run=self.settings.dry_run,
            git_url=self.settings.git_url, github_token=self.settings.github_token,
            ssh_deploy_key=self.settings.ssh_deploy_key,
        )

    async def _persist(self, message: str) -> bool:
        if self.settings.dry_run:
            return True
        async with GLOBAL_VAULT_LOCK:
            result = await git_operation(self._git().commit_and_push, message)
        return result.pushed

    def _collector(self, source: str):
        return {"kvca": KvcaCollector, "vcs": VcsCollector, "kofia": KofiaCollector, "saramin": SaraminCollector,
                "company": CompanyCollector, "linkareer": LinkareerCollector, "jobkorea": JobKoreaCollector}[source](self.settings)

    def _refresh_ids(self, source: str) -> set[str]:
        entries = load_index(self.settings.index_path)
        selected = [
            entry for entry in entries
            if entry.status == "closed" and entry.deadline and 0 <= (today(self.settings.timezone) - entry.deadline).days <= 30
            or not entry.detail_complete
            or entry.classification_status == "classification_pending"
            or (
                entry.status == "active"
                and (
                    entry.category == "Content"
                    or
                    entry.parser_version < CURRENT_PARSER_VERSION
                    or entry.priority in {"S", "A", "B"}
                )
            )
            or entry.user_status in {"interested", "will_apply", "applied"}
        ]
        return {entry.source_ids.get(source) for entry in selected if entry.source_ids.get(source)}

    @staticmethod
    def _entry_for_item(entries, item: SourceItem):
        return next((entry for entry in entries if entry.source_ids.get(item.source) == item.source_id), None)

    def _last_success(self, source: str) -> str | None:
        if not self.settings.state_path.exists():
            return None
        data = json.loads(self.settings.state_path.read_text(encoding="utf-8"))
        return (data.get("sources", {}).get(source) or {}).get("last_success_at")

    def _health_state(self) -> str:
        try:
            pending = sum(1 for entry in load_index(self.settings.index_path) if entry.classification_status == "classification_pending")
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pending = 1
        return health_state(
            self.settings.state_path,
            enabled_sources=self.settings.enabled_sources,
            index_errors_path=self.settings.radar_root / "_System" / "index_errors.json",
            pending_classifications=pending,
        )

    async def collect_source(self, source: str, *, refresh: bool = False) -> dict:
        try:
            collector = self._collector(source)
            # Reject an already busy vault before starting network work.
            async with operation_lock(self.settings.vault_root):
                pass
            async with collector:
                refresh_ids = self._refresh_ids(source) if refresh else set()
                kwargs = {
                    "known_ids": self._known_ids(source),
                    "refresh_ids": refresh_ids,
                    "overlap_start": None if refresh else now(self.settings.timezone) - timedelta(days=7),
                }
                if source == "saramin":
                    kwargs["published_min"] = self._last_success(source)
                    kwargs["updated_min"] = self._last_success(source)
                elif refresh and refresh_ids:
                    kwargs["refresh_only"] = True
                    kwargs["max_pages"] = None
                items = [] if refresh and not refresh_ids else await collector.collect(**kwargs)
            async with operation_lock(self.settings.vault_root, timeout=120):
                return await self._collect_source_unlocked(source, refresh=refresh, prepared=(collector, items))
        except Exception as error:
            await update_source_state_async(self.settings.state_path, source, success=False,
                                            run_kind="refresh" if refresh else "collection")
            return {"source": source, "error": safe_exception(source, error, self.settings.secrets)}

    async def _collect_source_unlocked(self, source: str, *, refresh: bool = False, prepared=None) -> dict:
        collector, items = prepared if prepared is not None else (self._collector(source), [])
        try:
            if not self.settings.dry_run:
                async with GLOBAL_VAULT_LOCK:
                    sync_result = await git_operation(self._git().sync_remote)
                if not sync_result.pushed:
                    raise RuntimeError(sync_result.message)
            self.fr_sent = 0
            metrics = await self.pipeline.ingest(items, source=source)
            metrics.list_items_seen = len(items)
            metrics.new_source_items = len(items)
            metrics.detail_fetches = getattr(collector, "detail_fetches", len(items))
            metrics.pages_scanned = getattr(collector, "pages_scanned", 0)
            metrics.postings_scanned = getattr(collector, "postings_scanned", len(items))
            metrics.detail_failures = getattr(collector, "detail_failures", 0)
            ingestion_failed = bool(metrics.errors)
            metrics.errors.extend(getattr(collector, "errors", []))
            if self.settings.career_v3:
                from app.keyword_plan import record
                try:
                    record(self.settings,collector,metrics,items)
                except (OSError,ValueError,TypeError):
                    metrics.errors.append("career metrics unavailable")
            newest = max((item.posted_at for item in items if item.posted_at), default=None)
            batch_persisted = await self._persist(f"radar: persist {source} recruiting batch")
            if batch_persisted and not ingestion_failed and hasattr(collector, "commit_cursor"):
                collector.commit_cursor()
            await update_operation_state_async(self.settings.state_path, "git", success=batch_persisted)
            durable = not metrics.errors and batch_persisted
            await update_source_state_async(
                self.settings.state_path, source, success=durable,
                seen_ids=[item.source_id for item in items] if durable else None,
                newest_timestamp=newest if durable else None,
                run_kind="refresh" if refresh else "collection",
                discovery_stats={
                    "pages_scanned": metrics.pages_scanned, "postings_scanned": metrics.postings_scanned,
                    "new_postings_found": len(items), "detail_failures": metrics.detail_failures,
                    "structural_drift": getattr(collector, "structural_drift", False),
                    "blocked": getattr(collector, "blocked", False),
                } if source in {"linkareer", "jobkorea"} else None,
            )
            state_persisted = await self._persist(f"radar: record {source} collection state")
            await update_operation_state_async(self.settings.state_path, "git", success=state_persisted)
            if not state_persisted:
                metrics.errors.append("git: source state push failed")
            health_notes: list[str] = []
            if batch_persisted:
                try:
                    metrics.telegram_sent = await self._send_immediate_alerts(items)
                    if metrics.telegram_sent and self.settings.telegram_bot_token and self.settings.telegram_chat_id:
                        await update_operation_state_async(self.settings.state_path, "telegram", success=True)
                except Exception as error:  # Telegram failure must not discard collected jobs
                    metrics.errors.append(safe_exception("telegram", error, self.settings.secrets))
                    health_notes.append("Telegram delivery failed; jobs were preserved.")
                    await update_operation_state_async(self.settings.state_path, "telegram", success=False)
            elif not batch_persisted:
                health_notes.append("Telegram alerts skipped because the recruiting batch was not durably persisted.")
            if getattr(collector, "errors", []):
                health_notes.append(f"{source}: {len(collector.errors)} detail page(s) fell back to list metadata.")
            if metrics.errors:
                health_notes.append(f"{source}: partial run; watermark preserved.")
            if self.settings.fr_eu_enabled:
                from app.keyword_plan import record_fr_eu
                try:
                    record_fr_eu(self.settings, collector, metrics, self.fr_sent)
                except (OSError, ValueError, TypeError):
                    metrics.errors.append("FR/EU metrics unavailable")
            append_run_log(self.settings.radar_root, metrics, secrets=self.settings.secrets)
            write_health_note(
                self.settings.radar_root,
                state="DEGRADED" if health_notes else self._health_state(),
                source_rows=self._health_rows(),
                notes=health_notes,
                secrets=self.settings.secrets,
            )
            final_persisted = await self._persist(f"radar: finalize {source} health")
            if not final_persisted:
                await update_operation_state_async(self.settings.state_path, "git", success=False)
                metrics.errors.append("git: final health push failed")
            return metrics.model_dump(mode="json")
        except Exception as error:  # source isolation is intentional
            await update_source_state_async(self.settings.state_path, source, success=False, run_kind="refresh" if refresh else "collection",
                discovery_stats={"pages_scanned": getattr(collector, "pages_scanned", 0),
                                 "postings_scanned": getattr(collector, "postings_scanned", 0),
                                 "new_postings_found": 0, "detail_failures": getattr(collector, "detail_failures", 0),
                                 "structural_drift": getattr(collector, "structural_drift", False),
                                 "blocked": getattr(collector, "blocked", False)} if source in {"linkareer", "jobkorea"} else None)
            safe = safe_exception(source, error, self.settings.secrets)
            write_health_note(self.settings.radar_root, state=self._health_state(), source_rows=self._health_rows(), notes=[safe], secrets=self.settings.secrets)
            await self._persist(f"radar: record {source} failure")
            return {"source": source, "error": safe}

    async def collect_all(self, *, refresh: bool = False) -> list[dict]:
        results = []
        for source in self.settings.enabled_sources:
            results.append(await self.collect_source(source, refresh=refresh))
        return results

    def _health_rows(self) -> list[dict]:
        if not self.settings.state_path.exists():
            return []
        data = json.loads(self.settings.state_path.read_text(encoding="utf-8"))
        return [{"source": source, **row} for source, row in data.get("sources", {}).items()]

    async def refresh_active(self) -> list[dict]:
        return await self.collect_all(refresh=True)

    async def backfill(self, source: str, from_date) -> dict:
        try:
            async with operation_lock(self.settings.vault_root):
                return await self._backfill_unlocked(source, from_date)
        except OperationInProgress as error:
            return {"source": source, "error": safe_exception(source, error, self.settings.secrets)}

    async def _backfill_unlocked(self, source: str, from_date) -> dict:
        if not self.settings.dry_run:
            async with GLOBAL_VAULT_LOCK:
                sync_result = self._git().sync_remote()
            if not sync_result.pushed:
                return {"source": source, "error": sync_result.message}
        collector = self._collector(source)
        async with collector:
            kwargs = {"known_ids": set(), "refresh_ids": set(), "max_pages": 100}
            if source == "kofia":
                kwargs["backfill"] = True
            items = await collector.collect(**kwargs)
        selected = [item for item in items if not item.posted_at or item.posted_at.date() >= from_date]
        selected = [item.model_copy(update={"raw_metadata": {**item.raw_metadata, "historical": True}}) for item in selected]
        metrics = await self.pipeline.ingest(selected, source=f"backfill:{source}")
        append_run_log(self.settings.radar_root, metrics, secrets=self.settings.secrets)
        if not await self._persist(f"radar: backfill {source} recruiting posts"):
            metrics.errors.append("git: backfill push failed")
        return metrics.model_dump(mode="json")

    async def _send_immediate_alerts(self, items: list[SourceItem]) -> int:
        if self.settings.dry_run or not self.settings.telegram_bot_token or not self.settings.telegram_chat_id:
            return 0
        entries = load_index(self.settings.index_path)
        client = TelegramClient(self.settings.telegram_bot_token)
        outbox_path = self.settings.radar_root / "_System" / "notification_outbox.json"
        sent: set[str] = set()
        try:
            incoming = {(item.source, item.source_id): item for item in items}
            failures = 0
            for entry in sorted(entries, key=lambda e: (e.priority != "S", -e.relevance_score,
                                                       e.fr_eu.language != "required" if e.fr_eu else True)
                                if self.settings.fr_eu_enabled else (e.priority != "S",)):
                route = immediate_route(entry, self.settings)
                if entry.id in sent:
                    continue
                if not route:
                    if entry.fr_eu:
                        previous = load_delivery_state(outbox_path)["jobs"].get(entry.id, {})
                        if previous.get("route") == "fr_eu" and previous.get("state") in {"failed", "reservation_failed"}:
                            set_delivery(outbox_path, entry.id, "cancelled", fingerprint=previous.get("fingerprint"), route="fr_eu")
                            await self._persist("radar: cancel no longer eligible FR/EU alert")
                    continue
                if incoming and entry.classification_version and not any(
                        (source, sid) in incoming for source, sid in entry.source_ids.items() if sid):
                    continue
                delivery = load_delivery_state(outbox_path).get("jobs", {}).get(entry.id) or {}
                alert_fingerprint = entry.material_fingerprint or entry.fingerprint
                delivered_current = delivery.get("state") == "delivered" and delivery.get("fingerprint") == alert_fingerprint
                if delivery.get("state") == "sending":
                    set_delivery(outbox_path, entry.id, "delivery_unknown", fingerprint=delivery.get("fingerprint"))
                    await self._persist("radar: mark interrupted Telegram delivery uncertain")
                    continue
                if delivered_current or delivery.get("state") != "delivered" and delivery_is_reserved(delivery, as_of=now()):
                    continue
                frontmatter, body = parse_frontmatter((self.settings.vault_root / entry.file_path).read_text(encoding="utf-8"))
                if route == "fr_eu":
                    from app.vault.index import _entry_from_note
                    latest = _entry_from_note(self.settings.vault_root / entry.file_path, self.settings.radar_root)
                    if not latest or immediate_route(latest, self.settings) != route or latest.fr_eu != entry.fr_eu:
                        continue
                    if frontmatter.get("telegram_alerted_at") or delivery.get("state") == "delivered":
                        continue
                recorded_fingerprint = frontmatter.get("telegram_alert_fingerprint")
                if frontmatter.get("telegram_alerted_at") and (not recorded_fingerprint or recorded_fingerprint == alert_fingerprint):
                    continue
                primary = str(frontmatter.get("source_primary") or next((key for key, value in entry.source_ids.items() if value), "company"))
                source_id = str(entry.source_ids.get(primary) or entry.id)
                item = incoming.get((primary, source_id))
                source_text = body.split("## Source Text", 1)[1] if "## Source Text" in body else body
                if item is None:
                    item = SourceItem(
                        source=primary, source_id=source_id,
                        source_url=(frontmatter.get("source_urls") or ["https://invalid.local"])[0],
                        company_raw=frontmatter.get("company"), title_raw=entry.title,
                        deadline=entry.deadline, start_date=entry.start_date, end_date=entry.end_date, body_text=source_text,
                        discovered_at=entry.updated_at or now(), active=True,
                        raw_metadata={"category": entry.category, "location": frontmatter.get("location")},
                    )
                source_item = SourceItem(
                    source=item.source,
                    source_id=item.source_id,
                    source_url=(frontmatter.get("source_urls") or [item.source_url])[0],
                    company_raw=frontmatter.get("company"),
                    title_raw=frontmatter.get("title", item.title_raw),
                    deadline=entry.deadline,
                    start_date=entry.start_date,
                    end_date=entry.end_date,
                    body_text=item.body_text,
                    discovered_at=item.discovered_at,
                    active=True,
                    raw_metadata={**item.raw_metadata, "category": entry.category, "location": frontmatter.get("location")},
                )
                classification = ClassificationResult(
                    **{key: frontmatter[key] for key in CareerFields.model_fields if key in frontmatter},
                    category=frontmatter.get("category", "Finance"),
                    content_subcategory=frontmatter.get("content_subcategory"),
                    sector=frontmatter.get("sector", "Unknown"),
                    subsector=frontmatter.get("subsector"),
                    role_family=frontmatter.get("role_family", "Other"),
                    seniority=frontmatter.get("seniority", "Unknown"),
                    front_office=bool(frontmatter.get("front_office")),
                    priority=entry.priority,
                    relevance_score=int(frontmatter.get("relevance_score", 0)),
                    actionability_score=int(frontmatter.get("actionability_score", 0)),
                    job_fit_score=frontmatter.get("job_fit_score"),
                    application_status=frontmatter.get("application_status"),
                    application_checks=list(frontmatter.get("application_checks") or []),
                    classification_confidence=float(frontmatter.get("classification_confidence", 0)),
                    student_eligible=frontmatter.get("student_eligible"),
                    student_eligibility=frontmatter.get("student_eligibility"),
                    graduation_requirement=frontmatter.get("graduation_requirement"),
                    internship_duration=frontmatter.get("internship_duration"),
                    duration_min_weeks=frontmatter.get("duration_min_weeks"),
                    duration_max_weeks=frontmatter.get("duration_max_weeks"),
                    summer_fit=frontmatter.get("summer_fit", "UNKNOWN"),
                    summer_fit_reason=frontmatter.get("summer_fit_reason"),
                    required_skills=frontmatter.get("required_skills") or [],
                    preferred_skills=frontmatter.get("preferred_skills") or [],
                    conversion_possible=frontmatter.get("conversion_possible"),
                )
                if not self.settings.fr_eu_enabled or self.settings.fr_eu_mode != "live" or entry.fr_eu_suppressed:
                    classification.fr_eu = None
                text, markup = job_alert(entry.id, source_item, classification)
                attempts = delivery.get("attempts", 0) + 1 if delivery.get("fingerprint") == alert_fingerprint else 1
                set_delivery(outbox_path, entry.id, "sending", fingerprint=alert_fingerprint, attempts=attempts, route=route)
                if not await self._persist("radar: reserve Telegram alert"):
                    set_delivery(outbox_path, entry.id, "reservation_failed", fingerprint=alert_fingerprint, attempts=attempts - 1, route=route)
                    raise RuntimeError("could not durably reserve Telegram alert")
                try:
                    receipt = await client.send_message(self.settings.telegram_chat_id, text, reply_markup=markup)
                    message_id = receipt.get("result", {}).get("message_id")
                    if type(message_id) is not int or message_id <= 0:
                        raise ValueError("Telegram receipt missing")
                except Exception as error:
                    set_delivery(outbox_path, entry.id, fingerprint=alert_fingerprint, route=route,
                                 detail=safe_exception("Telegram", error, self.settings.secrets),
                                 **failure_receipt(error, attempts, now()))
                    if not await self._persist("radar: record failed Telegram alert"):
                        raise RuntimeError("Telegram failure receipt push failed")
                    failures += 1
                    continue
                set_delivery(outbox_path, entry.id, "delivered", fingerprint=alert_fingerprint, message_id=message_id, route=route)
                if classification.fr_eu and classification.fr_eu.decision == "match":
                    self.fr_sent = getattr(self, "fr_sent", 0) + 1
                await mark_alerted(self.settings.radar_root, entry.id, fingerprint=alert_fingerprint)
                if not await self._persist("radar: record delivered Telegram alert"):
                    raise RuntimeError("Telegram delivered but delivery receipt push failed")
                sent.add(entry.id)
        finally:
            await client.close()
        if failures:
            raise RuntimeError(f"{failures} Telegram alerts failed")
        return len(sent)

    async def send_digest(self) -> None:
        try:
            async with operation_lock(self.settings.vault_root):
                if not self.settings.dry_run and self.settings.git_url:
                    async with GLOBAL_VAULT_LOCK:
                        synced = self._git().sync_remote()
                    if not synced.pushed:
                        await update_operation_state_async(self.settings.state_path, "git", success=False)
                        raise RuntimeError(synced.message)
                await self._send_digest_unlocked()
        except OperationInProgress:
            return
        except Exception:
            await update_operation_state_async(self.settings.state_path, "telegram", success=False)
            await self._persist("radar: record digest failure")
            raise

    async def _send_digest_unlocked(self) -> None:
        if self.settings.dry_run or not self.settings.telegram_bot_token or not self.settings.telegram_chat_id:
            return
        entries = load_index(self.settings.index_path)
        if self._migrate_legacy_digest_state(entries):
            if not await self._persist("radar: migrate digest delivery fingerprints"):
                raise RuntimeError("could not persist digest fingerprint migration")
        digest_path = self.settings.radar_root / "_System" / "digest_state.json"
        digest_state = load_delivery_state(digest_path)["jobs"]
        immediate_state = load_delivery_state(self.settings.radar_root / "_System" / "notification_outbox.json").get("jobs", {})
        selected = [
            entry for entry in entries
            if can_notify(entry) and entry.priority == "B" and not entry.fr_eu_only
            and not (entry.fr_eu and self._scheduled_reserved(immediate_state, entry.id, entry))
            and not self._scheduled_reserved(digest_state, entry.id, entry)
        ]
        pending_a = []
        for entry in entries:
            if not can_notify(entry) or entry.priority not in {"S","A"} or entry.fr_eu_only:
                continue
            frontmatter, _ = parse_frontmatter((self.settings.vault_root / entry.file_path).read_text(encoding="utf-8"))
            if (not frontmatter.get("telegram_alerted_at") and not delivery_is_reserved(immediate_state.get(entry.id) or {})
                    and not self._scheduled_reserved(digest_state, entry.id, entry)):
                pending_a.append(entry)
        if not selected and not pending_a:
            return
        client = TelegramClient(self.settings.telegram_bot_token)
        try:
            lines = []
            for entry in pending_a + selected:
                label = "[LINKAREER] " if entry.source_ids.get("linkareer") else ""
                label += "[CONTENT] " if entry.category == "Content" else ""
                extra = entry.relevance_score if entry.priority == "B" else entry.summer_fit if entry.category == "Content" else entry.sector
                line = f"{label}{entry.priority} | {entry.company or 'Unknown'} — {entry.title} | {entry.deadline or '마감 미상'} | {extra}"
                lines.append((entry.id, entry, line))
            title = f"📡 Korea Finance & Content Recruiting Radar — Daily Digest\nB {len(selected)}개 · A 알림대기 {len(pending_a)}개"
            await self._send_chunks(client, digest_path, title, lines)
            await update_operation_state_async(self.settings.state_path, "telegram", success=True)
            if not await self._persist("radar: record digest health"):
                raise RuntimeError("could not persist digest health")
        finally:
            await client.close()

    @staticmethod
    def _scheduled_reserved(rows, key, entry):
        row = rows.get(key, {})
        return delivery_is_reserved(row) and (row.get("state") != "delivered" or
            row.get("fingerprint") == (entry.material_fingerprint or entry.fingerprint))

    async def _send_chunks(self, client, path, title, lines):
        data = load_delivery_state(path)
        chunks, current, records = [], title, []
        for key, entry, line in lines:
            line = line[:3200]
            if len(current) + len(line) + 1 > 3500:
                chunks.append((current, records))
                current, records = title, []
            current += "\n" + line
            records.append((key, entry.material_fingerprint or entry.fingerprint))
        if records:
            chunks.append((current, records))
        for text, records in chunks:
            attempts = max(data["jobs"].get(key, {}).get("attempts", 0) for key, _ in records) + 1
            for key, fingerprint in records:
                record_delivery(data, key, "sending", fingerprint=fingerprint, attempts=attempts)
            save_state(path, data)
            if not await self._persist("radar: reserve Telegram message chunk"):
                for key, fingerprint in records:
                    record_delivery(data, key, "reservation_failed", fingerprint=fingerprint, attempts=attempts - 1)
                save_state(path, data)
                raise RuntimeError("chunk reservation failed")
            try:
                receipt = await client.send_message(self.settings.telegram_chat_id, text)
                message_id = receipt.get("result", {}).get("message_id")
                if type(message_id) is not int or message_id <= 0:
                    raise ValueError("Telegram receipt missing")
            except Exception as error:
                for key, fingerprint in records:
                    record_delivery(data, key, fingerprint=fingerprint, **failure_receipt(error, attempts, now()))
                save_state(path, data)
                await self._persist("radar: record Telegram chunk failure")
                raise
            for key, fingerprint in records:
                record_delivery(data, key, "delivered", fingerprint=fingerprint, message_id=message_id)
            save_state(path, data)
            if not await self._persist("radar: record Telegram chunk receipt"):
                raise RuntimeError("chunk receipt push failed")

    def _migrate_legacy_digest_state(self, entries) -> bool:
        digest_path = self.settings.radar_root / "_System" / "digest_state.json"
        jobs = load_delivery_state(digest_path).get("jobs", {})
        changed = False
        for entry in entries:
            row = jobs.get(entry.id) or {}
            stored = str(row.get("fingerprint") or "")
            if stored and stored.startswith(f"{entry.fingerprint}:"):
                set_delivery(digest_path, entry.id, "delivered", fingerprint=entry.material_fingerprint or entry.fingerprint)
                changed = True
        return changed

    async def send_deadline_reminders(self) -> None:
        try:
            async with operation_lock(self.settings.vault_root):
                if not self.settings.dry_run and self.settings.git_url:
                    async with GLOBAL_VAULT_LOCK:
                        synced = self._git().sync_remote()
                    if not synced.pushed:
                        await update_operation_state_async(self.settings.state_path, "git", success=False)
                        raise RuntimeError(synced.message)
                await self._send_deadline_reminders_unlocked()
        except OperationInProgress:
            return
        except Exception:
            await update_operation_state_async(self.settings.state_path, "telegram", success=False)
            await self._persist("radar: record reminder failure")
            raise

    async def _send_deadline_reminders_unlocked(self) -> None:
        if self.settings.dry_run or not self.settings.telegram_bot_token or not self.settings.telegram_chat_id:
            return
        entries = load_index(self.settings.index_path)
        reminder_path = self.settings.radar_root / "_System" / "reminder_state.json"
        reminder_state = load_delivery_state(reminder_path).get("jobs", {})
        current_day = today(self.settings.timezone)
        due = [entry for entry in entries if can_notify(entry) and not entry.fr_eu_only and entry.user_status in {"interested", "will_apply"} and entry.deadline]
        due = [entry for entry in due if (entry.deadline - current_day).days in {1, 3}]
        due = [entry for entry in due if not delivery_is_reserved(
            reminder_state.get(f"{entry.id}:{current_day.isoformat()}:{(entry.deadline - current_day).days}", {}))]
        if not due:
            return
        client = TelegramClient(self.settings.telegram_bot_token)
        try:
            lines = []
            for entry in due:
                days = (entry.deadline - current_day).days
                key = f"{entry.id}:{current_day.isoformat()}:{days}"
                lines.append((key, entry, f"{entry.title} — D-{days}"))
            await self._send_chunks(client, reminder_path, "⏰ 마감 알림", lines)
            await update_operation_state_async(self.settings.state_path, "telegram", success=True)
            if not await self._persist("radar: record reminder health"):
                raise RuntimeError("could not persist reminder health")
        finally:
            await client.close()
