from __future__ import annotations
import asyncio
import json
import hashlib
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from app.events.config import sources, EventSourceConfig, validate_rules
from app.events.collectors.http import EventHttp
from app.events.collectors.official import OfficialCollector
from app.events.collectors.parsers import html_detail
from app.events.discovery import queue_signals, search_signals, normalize_blocked
from app.events.health import read_json, event_health, record_log, write_health
from app.events.lifecycle import apply_lifecycle
from app.events.merge import material_fingerprint
from app.events.models import EventSourceItem
from app.events.notification_policy import notification_eligible
from app.events.pipeline import EventPipeline
from app.events.repository import EventRepository
from app.events.outbox import load_outbox, save_outbox, send_event
from app.telegram.outbox import failure_receipt
from app.events.telegram import event_message, select_events
from app.telegram.client import TelegramClient
from app.utils.clock import now
from app.vault.frontmatter import atomic_write_text
from app.vault.operation_lock import operation_lock, OperationInProgress
from app.vault.repository import GLOBAL_VAULT_LOCK
from app.vault.git_sync import GitSync, git_operation


def write_json(path, data):
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2, default=str) + '\n')


class EventService:
    def __init__(self, settings):
        self.settings = settings
        self.repository = EventRepository(settings)
        self.pipeline = EventPipeline(settings)
        self.configs = sources(settings)
        validate_rules(settings)
        # Production spool lives on the persistent volume, outside the Git checkout.
        self.spool = (settings.project_root / '.runtime' / 'event-spool') if settings.dry_run else (
            settings.event_spool_path or settings.vault_root.parent / 'event-spool')
        if not settings.dry_run and settings.event_spool_path and (
                not self.spool.is_absolute() or self.spool.resolve().is_relative_to(settings.vault_root.resolve())):
            raise ValueError('EVENT_SPOOL_PATH must be absolute and outside the Vault checkout')
        self._health_snapshot = None
        self._network_lock = asyncio.Lock()

    def clock(self): return now('Europe/Zurich')

    def git(self):
        s = self.settings
        return GitSync(s.vault_root, branch=s.branch, radar_relative_path=s.vault_relative_path,
            dry_run=s.dry_run, git_url=s.git_url, github_token=s.github_token, ssh_deploy_key=s.ssh_deploy_key)

    async def persist(self, message):
        if self.settings.dry_run: return True
        async with GLOBAL_VAULT_LOCK:
            result = await self.git_operation(self.git().commit_and_push, message)
        return result.pushed

    async def sync(self):
        if self.settings.dry_run: return
        async with GLOBAL_VAULT_LOCK:
            result = await self.git_operation(self.git().sync_remote)
        if not result.pushed: raise RuntimeError('Event Vault sync failed')

    def health(self, *, cached=False):
        try:
            stamp = self.clock()
            if cached and self._health_snapshot and stamp - self._health_snapshot[0] < timedelta(seconds=60):
                return self._health_snapshot[1]
            data = event_health(self.repository, self.configs, stamp)
            files = list(self.spool.glob('*.json'))
            oldest = max((self.clock().timestamp() - p.stat().st_mtime for p in files), default=0)
            data['spool'] = {'pending': len(files), 'oldest_seconds': max(0, int(oldest)),
                             'quarantined': len(list((self.spool / 'quarantine').glob('*.json')))}
            if data['status'] == 'HEALTHY' and (oldest > 3600 or data['spool']['quarantined']):
                data['status'] = 'DEGRADED'
            self._health_snapshot = (stamp, data)
            return data
        except Exception as error:
            return {'status': 'FAILED', 'reason': 'invalid Event operational state: ' + type(error).__name__}

    git_operation = staticmethod(git_operation)

    async def collect_bounded(self, cfg, http, as_of, **kwargs):
        collector = OfficialCollector(cfg, http)
        try:
            async with asyncio.timeout(min(cfg.timeout_seconds, 45)):
                return await collector.collect(as_of, **kwargs)
        except TimeoutError:
            batch = collector.result
            batch.outcome = 'partial' if batch.items else 'failed'
            batch.errors.append('source time budget exhausted')
            collector.defer_links()
            batch.complete = False
            batch.cursor = getattr(collector, 'current_url', cfg.url)
            return batch

    async def collect_due(self, *, force=False, source=None, suppress_alerts=False):
        if self._network_lock.locked(): return {'deferred': True, 'reason': 'event discovery already running'}
        async with self._network_lock:
            recovery = await self.apply_staged()
            if recovery.get('deferred') or 'event Git persistence failed' in recovery.get('errors', []):
                return recovery
            state = read_json(self.repository.system / 'state.json', {'sources': {}})
            queue = read_json(self.repository.system / 'discovery_queue.json', {'signals': {}})
            as_of, runs = self.clock(), []
            http = EventHttp(self.settings)
            try:
                async def collect_one(cfg, cursor):
                    return await self.collect_bounded(cfg, http, as_of, **({'cursor': cursor} if cursor else {}))
                due_configs = []
                for cfg in self.configs:
                    if not cfg.enabled or source and cfg.id != source: continue
                    row = state.get('sources', {}).get(cfg.id, {})
                    due = datetime.fromisoformat(row['next_due_at']) if row.get('next_due_at') else None
                    if due and due > as_of and not force: continue
                    due_configs.append((cfg, row))
                batches = await asyncio.gather(*(collect_one(cfg, None) for cfg, _ in due_configs), return_exceptions=True)
                for (cfg, row), batch in zip(due_configs, batches):
                    if isinstance(batch, BaseException):
                        runs.append({'source': cfg.id, 'items': [], 'signals': [], 'outcome': 'failed',
                                     'errors': [type(batch).__name__], 'complete': False})
                        continue
                    # Always scan the head so a long historical backlog cannot hide new events.
                    head = {'outcome': batch.outcome, 'complete': batch.complete, 'cursor': batch.cursor}
                    history = None
                    if row.get('cursor') and batch.outcome == 'blocked':
                        batch.cursor = row['cursor']
                    if row.get('cursor') and row['cursor'] != cfg.url and batch.outcome != 'blocked':
                        try:
                            backlog = await self.collect_bounded(cfg, http, as_of, cursor=row['cursor'])
                        except Exception as error:
                            from app.events.collectors.official import Collection
                            backlog = Collection(outcome='failed', complete=False, cursor=row['cursor'],
                                                 errors=[type(error).__name__])
                        history = {'outcome': backlog.outcome, 'complete': backlog.complete, 'cursor': backlog.cursor}
                        batch.items.extend(backlog.items); batch.signals.extend(backlog.signals)
                        batch.errors.extend(backlog.errors); batch.pages += backlog.pages; batch.details += backlog.details
                        batch.cursor = backlog.cursor or head['cursor']
                        batch.complete = batch.complete and backlog.complete
                        severity = ['empty', 'success', 'partial', 'failed', 'structural_drift', 'blocked']
                        batch.outcome = max(batch.outcome, backlog.outcome, key=severity.index)
                    runs.append({'source': cfg.id, 'items': [i.model_dump(mode='json') for i in batch.items],
                                 'signals': batch.signals, 'outcome': batch.outcome, 'errors': batch.errors,
                                 'cursor': batch.cursor, 'complete': batch.complete, 'head': head, 'backlog': history,
                                 'pages': batch.pages, 'details': batch.details})
                # Queue processing does not depend on the periodic list scan.
                pending = [(key, signal) for key, signal in queue.get('signals', {}).items()
                           if signal.get('state') == 'pending' and (not source or signal['source'] == source)
                           and datetime.fromisoformat(signal['next_retry_at']) <= as_of]
                if self.settings.event_coverage_enabled:
                    # Reserve five oldest general candidates; fifteen strategic
                    # candidates compete by importance and age.
                    old = sorted(pending, key=lambda kv: kv[1].get('discovered_at', ''))
                    from app.events.collectors.coverage import ACTION
                    import re
                    ranked = sorted(old, key=lambda kv: (not bool(re.search(ACTION, kv[1].get('title','')+' '+kv[1].get('snippet',''), re.I)), kv[1].get('discovered_at','')))
                    first = old[:5]
                    pending = first + [kv for kv in ranked if kv[0] not in {k for k,_ in first}][:15]
                async def process_signal(key, signal):
                    if self.settings.event_coverage_enabled:
                        try:
                            from app.events.coverage_discovery import source_for_url
                            cfg = source_for_url(self.configs, signal['url'])
                        except Exception as error:
                            return ({'source':signal['source'],'items':[],'queue_key':key,'signals':[],
                                         'outcome':'blocked','errors':[type(error).__name__]})
                    else:
                        cfg = None
                    cfg = cfg or next((c for c in self.configs if c.id == signal['source']), None)
                    if cfg is None:
                        from urllib.parse import urlsplit
                        cfg = next((c for c in self.configs if c.enabled and urlsplit(c.url).hostname == urlsplit(signal['url']).hostname), None)
                    if cfg is None:
                        cfg = EventSourceConfig(id='search', url=signal['url'], adapter='html', trust=1, detail_selector='main, article')
                    try:
                        async with asyncio.timeout(30):
                            html = (await http.get(signal['url'])).text
                        if cfg.adapter == 'samsung_ir':
                            from app.events.collectors.samsung import ir_items
                            items = ir_items(json.loads(html),cfg,signal['url'],as_of)
                        else:
                            items = html_detail(html, cfg, signal['url'], as_of, signal.get('source_id'))
                        return ({'source': cfg.id, 'items': [i.model_dump(mode='json') for i in items], 'queue_key': key,
                                     'signals': [], 'outcome': 'success' if items else 'unparsed' if self.settings.event_coverage_enabled else 'rejected', 'errors': []})
                    except Exception as error:
                        from app.events.collectors.http import AccessBlocked
                        from app.events.collectors.parsers import StructuralDrift
                        outcome = 'blocked' if isinstance(error, AccessBlocked) else 'unparsed' if isinstance(error, StructuralDrift) else 'failed'
                        return ({'source': cfg.id, 'items': [], 'queue_key': key, 'signals': [], 'outcome': outcome, 'errors': [type(error).__name__]})
                slots = asyncio.Semaphore(4)
                async def limited_signal(key, signal):
                    async with slots:
                        return await process_signal(key, signal)
                processed = await asyncio.gather(*(limited_signal(k, v) for k, v in pending[:20]), return_exceptions=True)
                runs.extend(r for r in processed if isinstance(r, dict))
            finally:
                await http.close()
            if runs:
                write_json(self.spool / (uuid.uuid4().hex + '.json'), {'as_of': as_of.isoformat(), 'runs': runs, 'suppress_alerts': suppress_alerts})
            result = await self.apply_staged()
            for field in ('errors', 'source_failures'):
                if recovery.get(field):
                    result.setdefault(field, []).extend(recovery[field])
            return {**result, 'sources_collected': len(runs)}

    def _stages(self, result):
        stages = []
        for path in self.spool.glob('*.json'):
            try:
                raw = path.read_bytes()
                stage = json.loads(raw)
                stamp = datetime.fromisoformat(stage['as_of'])
                if stamp.tzinfo is None or not isinstance(stage['runs'], list):
                    raise ValueError('invalid stage')
                if not isinstance(stage.get('suppress_alerts', False), bool):
                    raise ValueError('invalid suppression flag')
                runs = stage['runs']
                stage_id = path.stem + ':' + hashlib.sha256(raw).hexdigest()
                stages.append((stamp, path, stage_id, runs, stage.get('suppress_alerts', False)))
            except (ValueError, KeyError, TypeError, OverflowError) as error:
                self._quarantine(path)
                result['errors'].append({'stage': path.name, 'error': type(error).__name__})
        return sorted(stages)

    @staticmethod
    def _validate_run(run):
        if not all(isinstance(run[k], str) for k in ('source', 'outcome')):
            raise ValueError('invalid source or outcome')
        if not all(isinstance(run[k], list) for k in ('items', 'errors')) or not isinstance(run.get('signals', []), list):
            raise ValueError('invalid run')
        if not all(isinstance(s['url'], str) for s in run.get('signals', [])):
            raise ValueError('invalid signal')
        if run.get('operation') == 'search':
            if not isinstance(run['query_id'], str) or not isinstance(run['query'], str):
                raise ValueError('invalid search')
            if run['outcome'] not in ('success', 'empty', 'failed'):
                raise ValueError('invalid search outcome')
        return [EventSourceItem.model_validate(i) for i in run['items']]

    def _quarantine(self, path):
        target = self.spool / 'quarantine' / (uuid.uuid4().hex + '-' + path.name)
        target.parent.mkdir(parents=True, exist_ok=True)
        path.rename(target)

    async def _apply_run(self, run, items, run_id, stamp, suppress_alerts, state, queue, result):
        if not run.get('queue_key') and run['outcome'] in {'failed', 'blocked', 'structural_drift'}:
            result['source_failures'].append({'source': run['source'], 'outcome': run['outcome'], 'errors': run['errors']})
        metrics = await self.pipeline.ingest(items, suppress_alerts=suppress_alerts, rebuild=False)
        result['created'] += metrics['created']; result['updated'] += metrics['updated']
        result['errors'].extend(metrics['errors'])
        if metrics['errors']:
            return False
        if run_id not in queue.get('applied_runs', {}):
            queue_signals(queue['signals'], run.get('signals', []), run['source'], stamp)
        if run.get('operation') == 'search':
            row = state.setdefault('search', {}).setdefault('queries', {}).setdefault(run['query_id'], {})
            attempts = row.get('failures',0)+1 if run['outcome']=='failed' else 0
            row.update(query=run['query'], status=run['outcome'], failures=attempts,
                       last_completed_at=stamp.isoformat(),
                       next_due_at=(stamp+timedelta(hours=6 if not attempts else 6 if attempts==1 else 24 if attempts==2 else 72)).isoformat())
            search = state['search']
            if run['outcome'] != 'failed':
                row['last_success_at'] = stamp.isoformat()
                search['last_success_at'] = stamp.isoformat()
            if run.get('signals'):
                row['last_nonempty_at'] = search['last_nonempty_at'] = stamp.isoformat()
            batch = search.get('last_run', {})
            if batch.get('id') != run.get('search_id') or not batch:
                batch = search['last_run'] = {'id': run.get('search_id'), 'success': 0, 'empty': 0, 'failed': 0}
            batch[run['outcome']] += 1
            if run.get('rate_limited_until'):
                search.setdefault('provider_limits', {})[run['provider']] = run['rate_limited_until']
            if run.get('provider'):
                providers = search.setdefault('provider_attempts', {})
                providers[run['provider']] = providers.get(run['provider'], 0) + 1
            state['search_status'] = ('partial' if batch['failed'] and (batch['success'] or batch['empty'])
                                      else 'failed' if batch['failed'] else 'success' if batch['success'] else 'empty')
            record_log(self.repository, {'operation':'search','query_id':run['query_id'],
                'signals':len(run.get('signals',[])),'outcome':run['outcome'],'run_id':run_id},stamp)
            return True
        if run.get('queue_key'):
            if run_id in queue.get('applied_runs', {}): return True
            signal = queue['signals'][run['queue_key']]
            if signal.get('state') == 'blocked' and run['outcome'] != 'blocked':
                return True
            signal['attempts'] += 1
            signal['outcome'] = run['outcome']
            signal['last_attempt_at'] = stamp.isoformat()
            signal['last_errors'] = run['errors']
            if run['outcome'] == 'success':
                signal.pop('assessment_reason', None)
            signal['state'] = 'resolved' if run['outcome'] == 'success' else 'rejected' if run['outcome'] == 'rejected' else 'pending'
            signal['next_retry_at'] = (stamp + timedelta(hours=min(168, 2 ** min(8, signal['attempts'])))).isoformat()
            if run['outcome'] == 'blocked' or self.settings.event_coverage_enabled and run['outcome'] != 'success':
                signal['outcome'] = run['outcome']
                signal['assessment_reason'] = ', '.join(run['errors']) or 'No supported event claim; awaiting alternative evidence'
                age = stamp - datetime.fromisoformat(signal['discovered_at'])
                signal['state'] = ('blocked' if run['outcome'] == 'blocked' else
                    'stale' if age > timedelta(days=90) or signal['attempts'] >= 3 else 'pending')
                signal['next_retry_at'] = (stamp+timedelta(hours=6 if signal['attempts']==1 else 24 if signal['attempts']==2 else 72)).isoformat()
            return True
        cfg = next((c for c in self.configs if c.id == run['source']), None)
        if run.get('operation') == 'refresh':
            if run.get('refresh_key'):
                refresh = state.setdefault('refresh_items', {}).setdefault(run['refresh_key'], {})
                failures = 0 if run['outcome'] == 'success' else refresh.get('failures', 0) + 1
                refresh.update(last_checked_at=stamp.isoformat(), failures=failures, outcome=run['outcome'],
                               next_retry_at=(stamp + timedelta(hours=min(72, 2 ** min(failures, 7)))).isoformat())
                if not failures:
                    refresh['last_success_at'] = stamp.isoformat()
            state.setdefault('refresh', {})[run['source']] = {
                'last_checked_at': stamp.isoformat(), 'outcome': run['outcome'],
                'errors': run['errors'], 'details': run.get('details', 0)}
            record_log(self.repository, {**run, 'items': len(run['items']), 'metrics': metrics, 'run_id': run_id}, stamp, self.settings.secrets)
            return True
        row = state.setdefault('sources', {}).setdefault(run['source'], {})
        if row.get('last_checked_at') and datetime.fromisoformat(row['last_checked_at']) > stamp:
            return True
        row.update(outcome=run['outcome'], last_checked_at=stamp.isoformat(), errors=run['errors'],
                   pages=run.get('pages', 0), details=run.get('details', 0))
        if 'head' in run:
            row.update(head=run['head'], backlog=run.get('backlog'), complete=run['complete'])
            row['cursor'] = run['cursor']
            if run['head']['outcome'] in {'success', 'empty'}:
                row['last_head_success_at'] = stamp.isoformat()
        if run['outcome'] in {'success', 'empty', 'partial'}:
            row['consecutive_failures'] = 0
            if run['outcome'] != 'partial' and run.get('complete', True):
                row['last_success_at'] = stamp.isoformat()
            row['cursor'] = run.get('cursor')
            row['next_due_at'] = (stamp + timedelta(hours=cfg.interval_hours if cfg else 24)).isoformat()
        else:
            row['consecutive_failures'] = row.get('consecutive_failures', 0) + 1
            row['next_due_at'] = (stamp + timedelta(hours=1)).isoformat()
        if metrics['ambiguous']:
            state.setdefault('dedupe_review', []).extend(metrics['ambiguous'])
        record_log(self.repository, {**run, 'items': len(run['items']), 'metrics': metrics, 'run_id': run_id}, stamp, self.settings.secrets)
        return True

    async def apply_staged(self):
        try:
            async with operation_lock(self.settings.vault_root, timeout=120):
                await self.sync()
                result = {'created': 0, 'updated': 0, 'errors': [], 'source_failures': []}
                stages = self._stages(result)
                state_path = self.repository.system / 'state.json'
                queue_path = self.repository.system / 'discovery_queue.json'
                state = read_json(state_path, {'sources': {}})
                queue = read_json(queue_path, {'signals': {}})
                normalize_blocked(queue['signals'])
                active = {stage_id for _, _, stage_id, _, _ in stages}
                for data in (state, queue):
                    data['applied_runs'] = {k: v for k, v in data.get('applied_runs', {}).items()
                                            if k.rsplit(':', 1)[0] in active}
                failures = state.setdefault('stage_failures', {})
                for key in list(failures):
                    if key not in active:
                        del failures[key]
                consumed = []
                for stamp, path, stage_id, runs, suppress in stages:
                    failed = canonical_error = False
                    for index, run in enumerate(runs):
                        run_id = f'{stage_id}:{index}'
                        if run_id in state['applied_runs']:
                            continue
                        await asyncio.sleep(0)
                        try:
                            items = self._validate_run(run)
                            ok = await self._apply_run(run, items, run_id, stamp, suppress, state, queue, result)
                        except (ValueError, KeyError, TypeError, OverflowError, RuntimeError) as error:
                            result['errors'].append({'stage': path.name, 'error': type(error).__name__})
                            ok = False
                        if not ok:
                            canonical_error |= bool(getattr(self.pipeline.repository, 'errors', []))
                            failed = True
                            continue
                        # The queue and its receipt share a single atomic write. A restart
                        # between queue and state can then replay only the state transition.
                        if run.get('queue_key') or run.get('signals'):
                            queue['applied_runs'][run_id] = stamp.isoformat()
                            write_json(queue_path, queue)
                        state['applied_runs'][run_id] = stamp.isoformat()
                        write_json(state_path, state)
                    if failed:
                        failures[stage_id] = failures.get(stage_id, 0) + 1
                        if failures[stage_id] >= 3 and not canonical_error:
                            self._quarantine(path)
                        continue
                    failures.pop(stage_id, None)
                    consumed.append(path)
                if any(run.get('items') for _, _, _, runs, _ in stages for run in runs if isinstance(run, dict)):
                    async with GLOBAL_VAULT_LOCK:
                        await asyncio.to_thread(self.repository.rebuild)
                write_json(queue_path, queue)
                state.pop('git_failed', None)
                write_json(state_path, state)
                write_health(self.repository, self.health())
                if not await self.persist('radar: persist Event batches and discovery progress'):
                    self._health_snapshot = None
                    state['git_failed'] = True
                    write_json(state_path, state)
                    result['errors'].append('event Git persistence failed')
                    return result
                for path in consumed:
                    path.unlink(missing_ok=True)
                self._health_snapshot = None
                return result
        except OperationInProgress:
            return {'deferred': True, 'reason': 'Vault busy; staged Event batch retained'}

    async def discover_search(self):
        if self.settings.event_coverage_enabled:
            from app.events.coverage_discovery import discover
            return await discover(self)
        # Quota ledger reservations are persisted before API requests, including crashes.
        try:
            async with operation_lock(self.settings.vault_root):
                await self.sync()
                state = read_json(self.repository.system / 'state.json', {'sources': {}})
                if not self.settings.brave_search_api_key or not self.settings.event_search_free_verified:
                    state['search_status'] = 'not_configured'
                    write_json(self.repository.system / 'state.json', state)
                    await self.persist('radar: record Event search availability')
                    return {'outcome': 'not_configured'}
                # Reserve a four-query window ahead of any network operation.
                stamp = self.clock()
                ledger = state.setdefault('search', {})
                if ledger.get('month') != stamp.strftime('%Y-%m'): ledger.update(month=stamp.strftime('%Y-%m'), monthly_used=0)
                if ledger.get('day') != stamp.date().isoformat(): ledger.update(day=stamp.date().isoformat(), daily_used=0)
                old = dict(ledger)
                reserve = max(0, min(4, 20-ledger.get('daily_used', 0), 600-ledger.get('monthly_used', 0), self.settings.event_search_free_remaining-ledger.get('monthly_used', 0)))
                ledger['daily_used'] = ledger.get('daily_used', 0) + reserve
                ledger['monthly_used'] = ledger.get('monthly_used', 0) + reserve
                ledger['query_cursor'] = ledger.get('query_cursor', 0) + reserve
                write_json(self.repository.system / 'state.json', state)
                if not await self.persist('radar: reserve free Event search quota'): return {'outcome': 'git_failed'}
            if not reserve: return {'outcome': 'quota_exhausted'}
            http = EventHttp(self.settings)
            try:
                temp = {'search': old}
                signals, outcome = await search_signals(self.settings, http, temp, stamp)
            finally: await http.close()
            async with operation_lock(self.settings.vault_root):
                await self.sync()
                state = read_json(self.repository.system / 'state.json', {'sources': {}})
                queue = read_json(self.repository.system / 'discovery_queue.json', {'signals': {}})
                queue_signals(queue['signals'], signals, 'search', stamp)
                state['search_status'] = outcome
                write_json(self.repository.system / 'state.json', state)
                write_json(self.repository.system / 'discovery_queue.json', queue)
                await self.persist('radar: persist Event search signals')
            return {'outcome': outcome, 'signals': len(signals)}
        except OperationInProgress: return {'deferred': True}

    async def refresh_events(self):
        as_of = self.clock()
        selected = []
        state = read_json(self.repository.system / 'state.json', {})
        refresh = state.get('refresh_items', {})
        priorities = {}
        for event in self.repository.load():
            f = event.facts
            if event.merged_into or f.event_status in {'completed', 'cancelled'}: continue
            urgent = bool(f.start_date and 0 <= (f.start_date - as_of.date()).days <= 14 or f.registration_deadline and 0 <= (f.registration_deadline-as_of).days <= 7)
            for observation in event.observations:
                key = (observation.source, observation.source_id)
                record = refresh.get(':'.join(key), {})
                priorities[key] = (not urgent, record.get('last_checked_at', ''), observation.discovered_at)
            if (not self.settings.event_coverage_enabled or event.assessment_status not in {'watching','stale'}) and event.last_verified_at and as_of-event.last_verified_at < timedelta(hours=6 if urgent else 24): continue
            if self.settings.event_coverage_enabled and event.assessment_status in {'watching','stale'}:
                if event.assessment_status == 'stale' and event.user_status not in {'interested','registered'}: continue
                if event.next_verification_at and event.next_verification_at > as_of: continue
                selected.extend(event.observations)
            else:
                selected.extend(o for o in event.observations if o.trust >= 3)
        selected = list({(o.source, o.source_id): o for o in selected}.values())
        selected.sort(key=lambda o: priorities[o.source, o.source_id])
        selected = [o for o in selected if not refresh.get(o.source + ':' + o.source_id, {}).get('next_retry_at')
                    or datetime.fromisoformat(refresh[o.source + ':' + o.source_id]['next_retry_at']) <= as_of]
        runs, http = [], EventHttp(self.settings)
        try:
            for o in selected[:20]:
                cfg = next((c for c in self.configs if c.id == o.source and c.enabled), None)
                if self.settings.event_coverage_enabled and cfg is None:
                    from app.events.coverage_discovery import source_for_url
                    try: cfg = source_for_url(self.configs, o.source_url)
                    except Exception: continue
                if not cfg: continue
                if cfg.adapter == 'friends': batch = await self.collect_bounded(cfg, http, as_of)
                else: batch = await self.collect_bounded(cfg, http, as_of, detail_urls=[o.source_url])
                runs.append({'source': cfg.id, 'items': [i.model_dump(mode='json') for i in batch.items],
                             'signals': batch.signals, 'outcome': batch.outcome, 'errors': batch.errors,
                             'operation': 'refresh', 'refresh_key': o.source + ':' + o.source_id, 'details': batch.details})
        finally: await http.close()
        if runs: write_json(self.spool / (uuid.uuid4().hex + '.json'), {'as_of': as_of.isoformat(), 'runs': runs})
        return await self.apply_staged()

    async def advance_lifecycle(self):
        try:
            async with operation_lock(self.settings.vault_root):
                await self.sync()
                stamp = self.clock()
                changed = False
                for event in await asyncio.to_thread(self.repository.load):
                    await asyncio.sleep(0)
                    old = event.material_fingerprint
                    event.facts = apply_lifecycle(event.facts, stamp)
                    old_assessment = event.assessment_status
                    if self.settings.event_coverage_enabled:
                        from app.events.watch import assess
                        event = assess(event, stamp)
                    event.material_fingerprint = material_fingerprint(event)
                    if old != event.material_fingerprint or old_assessment != event.assessment_status:
                        event.changes.append({'at': stamp.isoformat(), 'change': 'lifecycle advanced'})
                        await self.repository.upsert(event)
                        changed = True
                if changed:
                    async with GLOBAL_VAULT_LOCK:
                        await asyncio.to_thread(self.repository.rebuild)
                    await self.persist('radar: advance Event lifecycle')
        except OperationInProgress: return {'deferred': True}

    async def dispatch_outbox(self):
        if self.settings.dry_run or not self.settings.telegram_bot_token or not self.settings.telegram_chat_id: return {'sent': 0}
        try:
            async with operation_lock(self.settings.vault_root):
                await self.sync()
                return await self._dispatch_unlocked()
        except OperationInProgress: return {'deferred': True}

    async def _dispatch_unlocked(self):
        path = self.repository.system / 'notification_outbox.json'
        data, sent = load_outbox(path), 0
        client = TelegramClient(self.settings.telegram_bot_token)
        try:
            for event in self.repository.load():
                if event.merged_into or event.user_status == 'ignored': continue
                for key, intent in event.notification_intents.items():
                    row = data['deliveries'].get(key, {})
                    if row.get('state') == 'sending':
                        row['state'] = 'delivery_unknown'; data['deliveries'][key] = row
                        save_outbox(path, data); await self.persist('radar: mark interrupted Event delivery uncertain'); continue
                    if row.get('state') in {'delivered', 'delivery_unknown', 'rejected'}: continue
                    if not notification_eligible(event, self.settings, intent['kind']): continue
                    if intent['fingerprint'] != event.material_fingerprint: continue
                    if row.get('next_retry_at') and datetime.fromisoformat(row['next_retry_at']) > self.clock(): continue
                    text, markup = event_message(event, intent['kind'])
                    attempts = row.get('attempts', 0) + 1
                    data['deliveries'][key] = {'attempts': attempts, 'state': 'sending', 'updated_at': self.clock().isoformat(), 'fingerprint': intent['fingerprint']}
                    save_outbox(path, data)
                    if not await self.persist('radar: reserve Event Telegram delivery'):
                        data['deliveries'][key].update(state='reservation_failed', attempts=attempts - 1)
                        save_outbox(path, data)
                        return {'sent': sent, 'error': 'reservation push failed'}
                    try:
                        message_id = await send_event(client, self.settings.telegram_chat_id, text, markup)
                        data['deliveries'][key].update(state='delivered', message_id=message_id)
                        sent += 1
                    except Exception as error:
                        data['deliveries'][key].update(failure_receipt(error, attempts, self.clock()),
                                                       error=type(error).__name__)
                    save_outbox(path, data)
                    if not await self.persist('radar: persist Event Telegram receipt'): return {'sent': sent, 'error': 'receipt push failed'}
            write_health(self.repository, self.health())
            await self.persist('radar: update Event delivery health')
        finally: await client.close()
        return {'sent': sent}

    async def send_digest(self):
        return await self._add_scheduled_intents(digest=True)

    async def send_reminders(self):
        return await self._add_scheduled_intents(digest=False)

    async def _add_scheduled_intents(self, *, digest):
        try:
            async with operation_lock(self.settings.vault_root):
                await self.sync()
                stamp = self.clock()
                for event in select_events('/events', self.repository.load()):
                    if event.user_status == 'ignored' or event.verification_status == 'pending': continue
                    kinds = []
                    if digest and event.evaluation.priority == 'B':
                        # One digest inclusion per meaningful version, rather than daily repetition.
                        kinds.append('digest')
                    if not digest and event.user_status in {'interested', 'registered'}:
                        for name, day in [('event', event.facts.start_date), ('registration', event.facts.registration_deadline.date() if event.facts.registration_deadline else None)]:
                            if day and (day-stamp.date()).days in {1, 7}: kinds.append(f'reminder_{name}_{day}_{(day-stamp.date()).days}')
                    for kind in kinds:
                        if not notification_eligible(event, self.settings, kind): continue
                        key = f'{event.event_id}:{kind}:{event.material_fingerprint}'
                        event.notification_intents.setdefault(key, {'kind': kind, 'fingerprint': event.material_fingerprint, 'created_at': stamp.isoformat()})
                    if kinds: await self.repository.upsert(event)
                if await self.persist('radar: persist Event digest and reminder intents') and not self.settings.dry_run:
                    return await self._dispatch_unlocked()
        except OperationInProgress: return {'deferred': True}

    async def set_user_status(self, event_id, status):
        async with operation_lock(self.settings.vault_root):
            await self.sync()
            event = next((e for e in self.repository.load() if e.event_id == event_id), None)
            if not event: raise ValueError('unknown event')
            event.user_status = status
            event.user_status_history.append({'at': self.clock().isoformat(), 'status': status})
            await self.repository.upsert(event)
            async with GLOBAL_VAULT_LOCK: self.repository.rebuild()
            if not await self.persist('radar: update Event user status'): raise RuntimeError('Event status Git push failed')

    async def merge_events(self, from_id, into_id):
        if from_id == into_id: raise ValueError('cannot merge an Event into itself')
        async with operation_lock(self.settings.vault_root):
            await self.sync()
            events = self.repository.load()
            source = next((e for e in events if e.event_id == from_id and not e.merged_into), None)
            target = next((e for e in events if e.event_id == into_id and not e.merged_into), None)
            if not source or not target: raise ValueError('both active canonical Event IDs are required')
            from app.events.merge import merge_observations
            from app.events.score import evaluate
            for observation in source.observations: target = merge_observations(target, observation)
            target.facts = apply_lifecycle(target.facts, self.clock())
            target.evaluation = evaluate(target, self.settings)
            target.material_fingerprint = material_fingerprint(target)
            target.changes.append({'at': self.clock().isoformat(), 'change': f'merged {from_id}; its user notes and status history remain in the alias note'})
            source.merged_into = into_id
            await self.repository.upsert(target); await self.repository.upsert(source)
            async with GLOBAL_VAULT_LOCK: self.repository.rebuild()
            if not await self.persist('radar: merge reviewed duplicate Events'): raise RuntimeError('Event merge persistence failed')
            return {'merged': from_id, 'canonical': into_id}

    async def handle_command(self, client, chat_id, command):
        if command == '/events_status':
            data = self.health(cached=True)
            coverage = data.get('coverage', {})
            summary = {k: v for k, v in data.items() if k not in ('sources', 'coverage')}
            summary['coverage'] = {k: len(v) if isinstance(v, list) else v for k, v in coverage.items()}
            await client.send_message(chat_id, json.dumps(summary, ensure_ascii=False, indent=2))
            details = json.dumps({'sources': data.get('sources', []), 'coverage': coverage}, ensure_ascii=False, indent=2)
            for start in range(0, len(details), 3500):
                await client.send_message(chat_id, details[start:start + 3500])
            return
        rows = sorted(select_events(command, self.repository.load()), key=lambda e: (str(e.facts.start_date or '9999'), -e.evaluation.overall_score))[:8]
        if not rows: await client.send_message(chat_id, '🇨🇭 [EVENT] 해당 행사가 없습니다.')
        for event in rows:
            text, markup = event_message(event)
            await client.send_message(chat_id, text, reply_markup=markup)

    async def catch_up_search(self):
        """Recover a missed search slot after deployment without spending on every restart."""
        if not self.settings.event_coverage_enabled:
            return {'skipped': True}
        state = read_json(self.repository.system / 'state.json', {'sources': {}})
        stamp = self.clock()
        ledger = state.get('search', {})
        from app.events.coverage_discovery import search_slot
        if ledger.get('slot') == search_slot(stamp):
            return {'skipped': True, 'reason': 'slot already reserved'}
        # Older ledgers lack the slot identifier. Respect completed reservations
        # while allowing failed queries to yield to other due work.
        if 'slot' not in ledger:
            for row in ledger.get('queries', {}).values():
                if row.get('status') == 'failed' or not row.get('last_reserved_at'):
                    continue
                try:
                    if stamp - datetime.fromisoformat(row['last_reserved_at']) < timedelta(hours=6):
                        return {'skipped': True, 'reason': 'recent search reservation'}
                except (ValueError, TypeError):
                    continue
        return await self.discover_search()

    async def catch_up(self):
        """Isolate recovery steps so an unavailable collector cannot block delivery."""
        import logging
        from app.utils.security import safe_exception
        steps = [self.apply_staged, self.collect_due, self.catch_up_search,
                 self.advance_lifecycle, self.send_reminders]
        if (self.clock().hour, self.clock().minute) >= (18, 30):
            steps.append(self.send_digest)
        steps.append(self.dispatch_outbox)
        for step in steps:
            try:
                for attempt in range(12):
                    result = await step()
                    if not isinstance(result, dict) or not result.get('deferred'):
                        break
                    await asyncio.sleep(5)
            except Exception as error:
                logging.getLogger(__name__).error(safe_exception('Event catch-up', error, self.settings.secrets))

    async def repair_records(self, *, apply=True):
        from app.events.repair import repair_records
        try:
            async with operation_lock(self.settings.vault_root):
                await self.sync()
                async with GLOBAL_VAULT_LOCK:
                    result = repair_records(self.repository, self.configs, self.clock(), apply=apply)
                if apply and result['processed'] and not await self.persist('radar: repair Event dates and lifecycle from saved evidence'):
                    raise RuntimeError('Event audit repair persistence failed')
                return result
        except OperationInProgress:
            return {'deferred': True}
