from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from datetime import date

from app.config import load_settings
from app.health.monitor import health_state, write_health_note
from app.models import SourceItem
from app.pipeline.update import IngestionPipeline
from app.service import RadarService
from app.vault.dashboard import write_dashboards
from app.vault.index import rebuild_index
from app.vault.classification_audit import audit_active_misclassification
from app.vault.git_sync import GitSync, ensure_vault_checkout
from app.vault.operation_lock import operation_lock


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Korea Finance and Content Recruiting Radar")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("bootstrap-vault")
    rebuild = sub.add_parser("rebuild-index")
    rebuild.add_argument("--project-root", type=Path)
    audit = sub.add_parser("audit-classification")
    audit.add_argument("--apply", action="store_true")
    audit.add_argument("--project-root", type=Path)
    for command in ("audit-filters","audit-coverage","preview-ranking","explain-job","source-health","keyword-performance"):
        report = sub.add_parser(command)
        if command == "explain-job":
            report.add_argument("job_id")
    fit = sub.add_parser("reevaluate-fit")
    fit.add_argument("--apply", action="store_true")
    fit.add_argument("--notify", action="store_true")
    fit.add_argument("--project-root", type=Path)
    fixture = sub.add_parser("ingest-fixtures")
    fixture.add_argument("--fixture", type=Path, required=True)
    fixture.add_argument("--project-root", type=Path)
    collect = sub.add_parser("collect")
    collect.add_argument("--source", choices=["kvca", "vcs", "kofia", "saramin", "company", "linkareer", "jobkorea"], required=True)
    collect.add_argument("--project-root", type=Path)
    backfill = sub.add_parser("backfill")
    backfill.add_argument("--source", choices=["kvca", "vcs", "kofia"], required=True)
    backfill.add_argument("--from", dest="from_date", type=date.fromisoformat, required=True)
    backfill.add_argument("--project-root", type=Path)
    health = sub.add_parser("health")
    health.add_argument("--project-root", type=Path)
    for name in ("collect-all", "refresh-active", "digest", "deadline", "preview-content"):
        scheduled = sub.add_parser(name)
        scheduled.add_argument("--project-root", type=Path)
    events = sub.add_parser("events")
    events.add_argument("action", choices=["collect", "refresh", "search", "lifecycle", "outbox", "digest", "reminders", "preview", "health", "rebuild", "migrate", "repair", "ingest", "resend", "merge"])
    events.add_argument("--project-root", type=Path)
    events.add_argument("--source")
    events.add_argument("--fixture", type=Path)
    events.add_argument("--force", action="store_true")
    events.add_argument("--backfill", action="store_true")
    events.add_argument("--apply", action="store_true")
    events.add_argument("--delivery-key")
    events.add_argument("--from-id")
    events.add_argument("--into-id")
    return parser


def bootstrap(settings) -> None:
    root = settings.radar_root
    for directory in (root, root / "Jobs", root / "_System", root / "config"):
        directory.mkdir(parents=True, exist_ok=True)
    state_path = root / "_System" / "state.json"
    if not state_path.exists():
        state_path.write_text(json.dumps({"sources": {}, "updated_at": None}, indent=2) + "\n", encoding="utf-8")
    health_path = root / "_System" / "Health.md"
    if not health_path.exists():
        write_health_note(root, state="DEGRADED", source_rows=[], notes=["아직 collector가 한 번도 성공하지 않았습니다."])
    entries = rebuild_index(root)
    write_dashboards(root, entries)
    config_readme = root / "config" / "README.md"
    if not config_readme.exists():
        config_readme.write_text("# Recruiting Radar configuration\n\nPrivate candidate preferences and aliases belong here. Never store secrets.\n", encoding="utf-8")


def load_fixture(path: Path) -> list[SourceItem]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    return [SourceItem.model_validate(row) for row in rows]


def _git(settings) -> GitSync:
    return GitSync(
        settings.vault_root,
        branch=settings.branch,
        radar_relative_path=settings.vault_relative_path,
        dry_run=settings.dry_run,
        git_url=settings.git_url,
        github_token=settings.github_token,
        ssh_deploy_key=settings.ssh_deploy_key,
    )


def _persist_cli(settings, message: str) -> None:
    if settings.dry_run:
        return
    result = _git(settings).commit_and_push(message)
    if not result.pushed:
        raise RuntimeError(result.message)


async def run(args) -> int:
    settings = load_settings(getattr(args, "project_root", None))
    if args.command == "events":
        from app.events.cli import run_events
        return await run_events(settings, args)
    if args.command in ("audit-filters","audit-coverage","preview-ranking","explain-job","source-health","keyword-performance"):
        from app.career_audit import report
        print(json.dumps(report(settings,args),ensure_ascii=False,indent=2,default=str))
        return 0
    if args.command == "reevaluate-fit":
        if settings.career_v3 and args.notify:
            raise ValueError("V3 reassessment never sends notifications")
        from app.vault.job_fit_audit import reevaluate_fit
        from app.career_audit import safe
        if not args.apply:
            result = reevaluate_fit(settings.radar_root, v3=settings.career_v3, fr_eu_mode=settings.fr_eu_mode)
            print(json.dumps(safe(result),ensure_ascii=False,indent=2))
            return 0
        async with operation_lock(settings.vault_root):
            if not settings.dry_run:
                ensure_vault_checkout(settings)
            result = reevaluate_fit(settings.radar_root, apply=args.apply, v3=settings.career_v3, fr_eu_mode=settings.fr_eu_mode)
            if args.apply:
                entries = rebuild_index(settings.radar_root)
                write_dashboards(settings.radar_root, entries)
                _persist_cli(settings, "radar: separate career fit from application eligibility")
                if args.notify:
                    result['telegram_sent'] = await RadarService(settings)._send_immediate_alerts([])
                    _persist_cli(settings, "radar: persist fit reassessment alerts")
        print(json.dumps(safe(result), ensure_ascii=False, indent=2))
        return 0
    if args.command == "bootstrap-vault":
        async with operation_lock(settings.vault_root):
            if not settings.dry_run:
                ensure_vault_checkout(settings)
            bootstrap(settings)
            _persist_cli(settings, "radar: bootstrap Vault structure")
        print(settings.radar_root)
        return 0
    if settings.dry_run:
        bootstrap(settings)
    elif args.command in {"collect", "backfill", "collect-all", "refresh-active", "digest", "deadline"}:
        # Protect checkout recovery from concurrent scheduler/callback Git work.
        async with operation_lock(settings.vault_root, timeout=120):
            await asyncio.to_thread(ensure_vault_checkout, settings)
    if args.command == "rebuild-index":
        async with operation_lock(settings.vault_root):
            if not settings.dry_run:
                ensure_vault_checkout(settings)
            entries = rebuild_index(settings.radar_root)
            write_dashboards(settings.radar_root, entries)
            _persist_cli(settings, "radar: rebuild index and dashboards")
        print(f"rebuilt {len(entries)} jobs")
        return 0
    if args.command == "audit-classification":
        async with operation_lock(settings.vault_root):
            if not settings.dry_run:
                ensure_vault_checkout(settings)
            rows = audit_active_misclassification(settings.radar_root, apply=args.apply)
            if args.apply and rows:
                entries = rebuild_index(settings.radar_root)
                write_dashboards(settings.radar_root, entries)
                _persist_cli(settings, "radar: correct source-conflicting intern alerts")
        print(json.dumps({"apply": args.apply, "corrected": len(rows), "rows": rows}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "ingest-fixtures":
        async with operation_lock(settings.vault_root):
            if not settings.dry_run:
                ensure_vault_checkout(settings)
            metrics = await IngestionPipeline(settings).ingest(load_fixture(args.fixture))
            _persist_cli(settings, "radar: ingest fixture batch")
        print(metrics.model_dump_json(indent=2))
        return 0
    if args.command == "collect":
        result = await RadarService(settings).collect_source(args.source)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "backfill":
        result = await RadarService(settings).backfill(args.source, args.from_date)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "health":
        print(health_state(settings.state_path))
        return 0
    service = RadarService(settings)
    if args.command == "preview-content":
        from app.collectors.company import CompanyCollector
        from app.pipeline.classify import classify_item
        from app.telegram.formatter import job_alert
        previews = []
        collector = CompanyCollector(settings)
        async with collector:
            items = await collector.collect(max_pages=10)
        for item in items:
            classification = await classify_item(item, settings)
            text, _ = job_alert("PREVIEW", item, classification)
            previews.append(text)
        print("\n\n---\n\n".join(previews))
        return 0
    if args.command == "collect-all":
        results = await service.collect_all()
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return int(any(row.get("error") or row.get("errors") for row in results))
    if args.command == "refresh-active":
        print(json.dumps(await service.refresh_active(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "digest":
        await service.send_digest()
        return 0
    if args.command == "deadline":
        await service.send_deadline_reminders()
        return 0
    return 1


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = _parser().parse_args()
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
