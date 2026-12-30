from datetime import datetime, timedelta
import json
from app.vault.frontmatter import atomic_write_text


def read_json(path, default):
    if not path.exists(): return default
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict): raise ValueError('event operational state must be a mapping')
    return data


def event_health(repository, configs, as_of):
    try:
        state = read_json(repository.system / 'state.json', {'sources': {}})
        outbox = read_json(repository.system / 'notification_outbox.json', {'deliveries': {}})
        diagnostics = read_json(repository.system / 'index_errors.json', {'count': 0})
        queue = read_json(repository.system / 'discovery_queue.json', {'signals': {}})
    except (ValueError, OSError): return {'status': 'FAILED', 'reason': 'malformed event operational state'}
    status, rows = 'HEALTHY', []
    for cfg in configs:
        row = dict(state.get('sources', {}).get(cfg.id, {}))
        row.update(source=cfg.id, enabled=cfg.enabled, validation_status=cfg.validation_status)
        if not cfg.enabled:
            row['outcome'] = 'disabled'; rows.append(row); continue
        try:
            last = datetime.fromisoformat(row['last_success_at'])
            age = as_of - last
        except (KeyError, ValueError, TypeError): age = None
        if row.get('consecutive_failures', 0) >= 3 or age and age > timedelta(hours=cfg.interval_hours * 4): status = 'FAILED'
        elif status != 'FAILED' and (age is None or age > timedelta(hours=cfg.interval_hours * 2) or row.get('outcome') in {'partial', 'blocked', 'failed', 'structural_drift'}): status = 'DEGRADED'
        rows.append(row)
    unknown = sum(row.get('state') == 'delivery_unknown' for row in outbox.get('deliveries', {}).values())
    delivery_failures = sum(row.get('state') in {'failed', 'rejected'} for row in outbox.get('deliveries', {}).values())
    pending = sum(row.get('state') == 'pending' for row in queue.get('signals', {}).values())
    if status != 'FAILED' and (unknown or delivery_failures or diagnostics.get('count') or state.get('git_failed') or state.get('telegram_failed')): status = 'DEGRADED'
    coverage = {'status': 'DISABLED', 'gaps': []}
    if repository.settings.event_coverage_enabled:
        from app.events.config import config_data
        prefs = config_data(repository.settings,'coverage')
        required = prefs.get('required_organizations',[])
        search_on = state.get('search_status') in {'success','partial'} and bool(state.get('search', {}).get('last_nonempty_at'))
        gaps = []
        for source in required:
            cfg = next((c for c in configs if c.id == source),None)
            if not cfg or not cfg.enabled and not search_on:
                gaps.append(source + ': no working collector or search discovery')
        if not search_on:
            gaps.append('search: ' + state.get('search_status','not_configured'))
        elif state.get('search_status') == 'partial':
            gaps.append('search: partial')
        queries = state.get('search',{}).get('queries',{})
        from app.events.coverage_discovery import active_queries, query_id
        events = repository.load()
        groups = active_queries(repository.settings, events)
        configured = {query_id(q) for values in groups.values() for q in values}
        missing, overdue = [], []
        hours = prefs.get('query_max_age_hours', 72)
        for qid in sorted(configured):
            row = queries.get(qid, {})
            if row.get('status') in {'failed','reserved'}: gaps.append('query ' + qid + ': ' + row['status'])
            checked = row.get('last_success_at') or (row.get('last_completed_at') if row.get('status') == 'success' else None)
            if not checked:
                missing.append(qid)
            elif as_of - datetime.fromisoformat(checked) >= timedelta(hours=hours):
                overdue.append(qid)
        if missing: gaps.append(f'{len(missing)} active queries without successful coverage')
        if overdue: gaps.append(f'{len(overdue)} active queries overdue')
        # Three scheduled windows of four requests per Zurich day.
        daily = min(20, 12)
        if repository.settings.event_search_provider == 'brave' and repository.settings.event_search_free_verified:
            daily = min(daily, repository.settings.event_search_free_remaining / 30)
        capacity = daily * hours / 24
        shortfall = max(0, len(configured) - capacity)
        if shortfall: gaps.append(f'search budget shortfall: {shortfall:g} queries per coverage window')
        stale = sum(e.assessment_status == 'stale' and e.user_status in {'interested','registered'} for e in events)
        if stale: gaps.append(f'{stale} stale Watch records')
        blocked = sum(s.get('state') == 'blocked' or s.get('outcome') == 'blocked' and s.get('state') == 'pending'
                      for s in queue.get('signals',{}).values())
        if blocked: gaps.append(f'{blocked} blocked discovery signals')
        coverage = {'status':'DEGRADED' if gaps else 'HEALTHY','gaps':gaps,
                    'validation_pending':[c.id for c in configs if c.required_coverage and not c.enabled],
                    'stale_watch':stale,'blocked_signals':blocked, 'missing_queries': missing,
                    'overdue_queries': overdue, 'retired_queries': len(set(queries) - configured),
                    'budget_shortfall': shortfall, 'last_run':state.get('search', {}).get('last_run', {})}
    if status == 'HEALTHY' and coverage['status'] == 'DEGRADED':
        status = 'DEGRADED'
    return {'status': status, 'coverage': coverage, 'sources': rows, 'delivery_unknown': unknown, 'queue_pending': pending,
            'delivery_failures': delivery_failures, 'search': state.get('search_status', 'not_configured'), 'index_errors': diagnostics.get('count', 0)}


def record_log(repository, data, as_of, secrets=()):
    from app.utils.security import redact
    path = repository.system / 'Logs' / (as_of.strftime('%Y-%m-%d') + '.jsonl')
    existing = path.read_text(encoding='utf-8') if path.exists() else ''
    if data.get('run_id') and any(json.loads(line).get('run_id') == data['run_id'] for line in existing.splitlines() if line):
        return
    atomic_write_text(path, existing + redact(json.dumps(data, ensure_ascii=False, default=str), secrets) + '\n')


def write_health(repository, data):
    lines = ['# Swiss Korea Event Radar Health', '', f'- State: **{data["status"]}**',
             f'- Uncertain deliveries: {data.get("delivery_unknown", 0)}', f'- Pending discovery: {data.get("queue_pending", 0)}',
             f'- Search: {data.get("search", "not_configured")}', '', '| Source | Enabled | Outcome | Last success |', '|---|---|---|---|']
    if 'spool' in data:
        spool = data['spool']
        lines.append(f"\n- Staged: {spool['pending']} / Oldest seconds: {spool['oldest_seconds']} / Quarantined: {spool['quarantined']}")
    lines[5:5] = [f'- Coverage: {data.get("coverage",{}).get("status","DISABLED")}',
                  *['- Coverage gap: '+g for g in data.get('coverage',{}).get('gaps',[])]]
    lines.extend(f'| {r["source"]} | {r["enabled"]} | {r.get("outcome", "never")} | {r.get("last_success_at", "never")} |' for r in data.get('sources', []))
    atomic_write_text(repository.system / 'Health.md', '\n'.join(lines) + '\n')
