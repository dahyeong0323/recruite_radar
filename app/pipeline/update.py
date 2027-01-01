from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

from app.config import Settings
from app.models import CareerFields
from app.models import IndexEntry, RunMetrics, SourceItem
from app.pipeline.classify import classify_item
from app.pipeline.dedupe import DedupeDecision, canonical_id, decide, semantic_duplicate_judge
from app.pipeline.extract import enrich_source_item
from app.vault.index import rebuild_index
from app.vault.note_writer import read_note
from app.vault.repository import VaultRepository
from app.utils.clock import now


class IngestionPipeline:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.repository = VaultRepository(settings.radar_root)

    def _entries(self) -> list[IndexEntry]:
        return rebuild_index(self.settings.radar_root)

    def _existing_metadata(self, entry: IndexEntry) -> dict:
        path = self.settings.vault_root / entry.file_path
        metadata, _ = read_note(path)
        metadata["_file_path"] = entry.file_path
        return metadata

    @staticmethod
    def _material_change(existing: dict, item: SourceItem, classification) -> str:
        changes: list[str] = []
        old_deadline = existing.get("deadline")
        new_deadline = item.deadline.date().isoformat() if item.deadline else old_deadline
        if new_deadline and old_deadline and new_deadline != old_deadline:
            changes.append(f"deadline {old_deadline} → {new_deadline}")
        for key, new_value in (("seniority", classification.seniority), ("front_office", classification.front_office), ("conversion_possible", classification.conversion_possible)):
            old_value = existing.get(key)
            if old_value is not None and new_value is not None and old_value != new_value:
                changes.append(f"{key} {old_value} → {new_value}")
        return "; ".join(changes) or f"refreshed from {item.source}:{item.source_id}"

    async def ingest(self, items: list[SourceItem], *, source: str | None = None) -> RunMetrics:
        started = now(self.settings.timezone)
        metrics = RunMetrics(run_id=f"run-{uuid.uuid4().hex[:12]}", started_at=started, source=source)
        entries = self._entries()
        for raw_item in items:
            item = enrich_source_item(raw_item)
            if self.settings.fr_eu_enabled:
                from app.pipeline.fr_eu import FRENCH, markets
                from app.pipeline.candidates import has, config
                relevant = (item.raw_metadata.get("fr_eu_only") or has(FRENCH, item.body_text + " " + item.title_raw)
                            or markets(item.title_raw, config("fr_eu")))
                if relevant:
                    item = item.model_copy(update={"raw_metadata": {**item.raw_metadata, "fr_eu_enabled": True}})
            decision = decide(item, entries)
            if decision.action == "ambiguous":
                target = next((entry for entry in entries if entry.id == decision.canonical_id), None)
                if target and semantic_duplicate_judge(item, target):
                    decision = decision.__class__("merge", decision.canonical_id, decision.similarity, "semantic duplicate judge accepted")
                else:
                    decision = decision.__class__("create", reason="semantic duplicate judge rejected")
            try:
                classification = await classify_item(item, self.settings)
                if self.settings.fr_eu_enabled and classification.fr_eu:
                    counts = metrics.fr_eu_counts
                    assessment = classification.fr_eu
                    key = assessment.decision if assessment.eligibility == "pass" else assessment.eligibility
                    if assessment.decision == "reject":
                        key = "reject"
                    counts[key] = counts.get(key, 0) + 1
                    if key == "match":
                        kind = "overlap" if classification.priority in ("S", "A") else "additional"
                        counts[kind] = counts.get(kind, 0) + 1
                    for reason in assessment.reasons:
                        counts[reason] = counts.get(reason, 0) + 1
                if classification.status == "classification_pending":
                    metrics.classification_failures += 1
                if classification.sector == "Irrelevant":
                    metrics.irrelevant_seen += 1
                if decision.action == "create":
                    path, metadata = await self.repository.upsert_job(
                        item,
                        classification,
                        job_id=canonical_id(item),
                        change=f"created from {item.source}:{item.source_id}",
                        rebuild=False,
                    )
                    metrics.canonical_jobs_created += 1
                else:
                    entry = next((candidate for candidate in entries if candidate.id == decision.canonical_id), None)
                    if entry is None:
                        raise RuntimeError(f"dedupe target not found: {decision.canonical_id}")
                    existing_metadata = self._existing_metadata(entry)
                    path, metadata = await self.repository.upsert_job(
                        item,
                        classification,
                        job_id=entry.id,
                        existing_metadata=existing_metadata,
                        change=f"{self._material_change(existing_metadata, item, classification)} ({decision.reason})",
                        rebuild=False,
                    )
                    metrics.duplicates_merged += 1 if decision.action == "merge" else 0
                    metrics.canonical_jobs_updated += 1
                query = item.raw_metadata.get("keyword_query")
                if query:
                    row = metrics.keyword_results.setdefault(query,dict(new=0,valid=0,top=0,merged=0,processed=0))
                    row["processed"] += 1
                    row["merged"] += int(decision.action=="merge")
                    row["new"] += int(decision.action=="create")
                    row["valid"] += int(classification.seniority not in {"Experienced","Senior"} and classification.primary_function not in {"Other",None})
                    row["top"] += int(classification.priority in {"S","A"})
                entry = IndexEntry(
                    **{key: metadata[key] for key in CareerFields.model_fields if key in metadata},
                    suppressed_fingerprint=metadata.get("suppressed_fingerprint"),
                    id=str(metadata["id"]), file_path=path.relative_to(self.settings.vault_root).as_posix(),
                    source_ids=metadata.get("source_ids") or {}, source_id_history=metadata.get("source_id_history") or {},
                    detail_complete=bool(metadata.get("detail_complete", True)), fingerprint=str(metadata.get("fingerprint") or ""),
                    parser_version=int(metadata.get("parser_version") or 0),
                    material_fingerprint=str(metadata.get("material_fingerprint") or ""),
                    company=metadata.get("company"), title=str(metadata.get("title") or item.title_raw),
                    category=str(metadata.get("category") or "Finance"),
                    content_subcategory=metadata.get("content_subcategory"),
                    sector=str(metadata.get("sector") or "Unknown"), role_family=str(metadata.get("role_family") or "Other"),
                    front_office=bool(metadata.get("front_office")),
                    department=metadata.get("department"), seniority=str(metadata.get("seniority") or "Unknown"),
                    priority=str(metadata.get("priority") or "Archive"), relevance_score=int(metadata.get("relevance_score") or 0),
                    actionability_score=int(metadata.get("actionability_score") or 0), status=str(metadata.get("status") or "active"),
                    user_status=str(metadata.get("user_status") or "unreviewed"), deadline=metadata.get("deadline"),
                    posted_at=metadata.get("posted_at"), updated_at=metadata.get("last_checked_at"),
                    start_date=metadata.get("start_date"), end_date=metadata.get("end_date"),
                    internship_duration=metadata.get("internship_duration"),
                    application_status=metadata.get("application_status"),
                    job_fit_score=metadata.get("job_fit_score"),
                    student_eligible=metadata.get("student_eligible"),
                    graduation_requirement=metadata.get("graduation_requirement"),
                    summer_fit=str(metadata.get("summer_fit") or "UNKNOWN"),
                    source_urls=list(metadata.get("source_urls") or []),
                    application_urls=list(metadata.get("application_urls") or []),
                    classification_status=str(metadata.get("classification_status") or "classified"),
                )
                entries = [candidate for candidate in entries if candidate.id != entry.id] + [entry]
            except Exception as error:  # noqa: BLE001 - preserve each item and continue the batch
                from app.utils.security import safe_exception
                metrics.errors.append(safe_exception(f"{item.source}:{item.source_id}", error, self.settings.secrets))
        await self.repository.rebuild()
        metrics.finished_at = now(self.settings.timezone)
        return metrics
