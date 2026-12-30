"""Per-query quota reservation and durable search result staging."""
import hashlib
import uuid
import httpx
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlsplit
from app.events.config import EventSourceConfig, config_data
from app.events.health import read_json
from app.events.collectors.http import EventHttp, AccessBlocked
from app.vault.operation_lock import operation_lock, OperationInProgress


def source_for_url(configs, url):
    host = (urlsplit(url).hostname or '').lower()
    matches = [c for c in configs if c.discovery_enabled and host in (c.domains or [urlsplit(c.url).hostname])]
    matches.sort(key=lambda c: host != urlsplit(c.url).hostname)
    cfg = matches[0] if matches else None
    if cfg and cfg.terms_status != 'public_read':
        raise AccessBlocked('source policy requires alternative public evidence')
    if cfg:
        if 'ir_detail_ajax.do' in url and cfg.id=='samsung_securities': return cfg
        if cfg.adapter in {'kotra', 'mofa', 'article', 'startupticker', 'friends'}:
            return cfg
        return cfg.model_copy(update={'adapter': 'article', 'detail_selector': 'main, article, body'})
    return EventSourceConfig(id='search', url=url, adapter='article', trust=1,
                             source_role='publisher', detail_selector='main, article')


def active_queries(settings, events):
    config = config_data(settings, 'coverage')
    groups = {name: list(config.get(name + '_queries', [])) for name in ('core', 'general', 'watch')}
    for event in events:
        if event.assessment_status == 'watching' and event.facts.country == 'CH' and not event.merged_into:
            facts = event.facts
            groups['watch'].append(' '.join(facts.organizers + [facts.city or '',
                str(facts.schedule_year or ''), str(facts.schedule_month or ''), 'roadshow event registration']))
    return groups


def reconcile_queries(service, ledger, stamp):
    groups = active_queries(service.settings, service.repository.load())
    active = {query_id(q): q for queries in groups.values() for q in queries}
    rows = ledger.setdefault('queries', {})
    for qid, row in rows.items():
        if qid not in active:
            row.setdefault('retired_at', stamp.isoformat())
    for qid, query in active.items():
        row = rows.setdefault(qid, {'query': query, 'activated_at': stamp.isoformat()})
        if row.pop('retired_at', None):
            row.update(activated_at=stamp.isoformat(), next_due_at=stamp.isoformat())
    return groups


def query_candidates(service, state, stamp, slot, groups=None):
    if groups is None:
        groups = active_queries(service.settings, service.repository.load())
    group = 'core' if slot < 2 else 'general' if slot == 2 else 'watch'
    preferred = set(groups[group])
    ledger = state.get('search', {}).get('queries', {})
    queries = dict.fromkeys(groups[group] + groups['core'] + groups['general'] + groups['watch'])
    ready = [q for q in queries if not ledger.get(query_id(q), {}).get('next_due_at')
             or datetime.fromisoformat(ledger[query_id(q)]['next_due_at']) <= stamp]
    max_age = timedelta(hours=config_data(service.settings, 'coverage').get('query_max_age_hours', 72))

    def rank(query):
        row = ledger.get(query_id(query), {})
        checked = row.get('last_success_at') or row.get('last_completed_at') or row.get('activated_at')
        age = stamp - datetime.fromisoformat(checked) if checked else None
        overdue = age is not None and age >= max_age - timedelta(hours=12)
        return (not overdue, checked if overdue else '', group != 'watch' and query not in preferred,
                row.get('last_reserved_at', ''))

    return sorted(ready, key=rank)


def query_id(query): return hashlib.sha256(query.encode()).hexdigest()[:20]


def search_slot(stamp):
    from zoneinfo import ZoneInfo
    local = stamp.astimezone(ZoneInfo('Europe/Zurich'))
    for hour in (20, 14, 8):
        if (local.hour, local.minute) >= (hour, 15):
            return f'{local.date()}:{hour}'
    return f'{local.date() - timedelta(days=1)}:20'


async def discover(service):
    from app.events.service import write_json
    if service._network_lock.locked(): return {'deferred': True}
    async with service._network_lock:
        recovery = await service.apply_staged()
        if recovery.get('deferred') or 'event Git persistence failed' in recovery.get('errors', []):
            return recovery
        http = EventHttp(service.settings)
        successes, failures = 0, []
        search_id = uuid.uuid4().hex
        try:
            for slot in range(4):
                stamp = service.clock()
                async with operation_lock(service.settings.vault_root):
                    await service.sync()
                    path = service.repository.system / 'state.json'
                    state = read_json(path, {'sources': {}})
                    s = service.settings
                    tavily = s.event_search_provider == 'tavily'
                    if ((tavily and not s.tavily_api_key) or
                            (not tavily and (s.event_search_provider != 'brave' or not s.brave_search_api_key
                             or not s.event_search_free_verified or s.event_search_free_month != stamp.strftime('%Y-%m')))):
                        state['search_status'] = 'not_configured'
                        write_json(path, state); await service.persist('radar: Event coverage search unavailable')
                        return {'outcome': 'not_configured'}
                    ledger = state.setdefault('search', {})
                    limit = ledger.get('provider_limits', {}).get(s.event_search_provider)
                    if limit and datetime.fromisoformat(limit) > stamp:
                        return {'outcome': 'rate_limited', 'retry_at': limit}
                    current_slot = search_slot(stamp)
                    if ledger.get('slot') == current_slot and ledger.get('slot_run') != search_id:
                        return {'skipped': True, 'reason': 'slot already reserved'}
                    groups = reconcile_queries(service, ledger, stamp)
                    month, day = stamp.strftime('%Y-%m'), stamp.date().isoformat()
                    if ledger.get('month') != month: ledger.update(month=month, monthly_used=0)
                    if ledger.get('day') != day: ledger.update(day=day, daily_used=0)
                    remaining = 600 if tavily else s.event_search_free_remaining
                    budget = min(20-ledger.get('daily_used',0),600-ledger.get('monthly_used',0),remaining-ledger.get('monthly_used',0))
                    if budget <= 0:
                        state['search_status']='quota_exhausted';write_json(path,state)
                        await service.persist('radar: Event free search quota exhausted')
                        return {'outcome':'quota_exhausted','queries':successes}
                    candidates = query_candidates(service, state, stamp, slot, groups)
                    if not candidates:
                        if slot == 0:
                            write_json(path, state)
                            if not await service.persist('radar: reconcile active search queries'):
                                return {'outcome': 'git_failed'}
                        break
                    query = candidates[0]; qid=query_id(query)
                    ledger.update(slot=current_slot, slot_run=search_id)
                    ledger['daily_used']=ledger.get('daily_used',0)+1
                    ledger['monthly_used']=ledger.get('monthly_used',0)+1
                    row=ledger.setdefault('queries',{}).setdefault(qid,{})
                    row.update(query=query,last_reserved_at=stamp.isoformat(),status='reserved',
                               next_due_at=(stamp+timedelta(hours=6)).isoformat())
                    write_json(path,state)
                    if not await service.persist('radar: reserve Event query quota'): return {'outcome':'git_failed'}
                signals, errors, outcome = [], [], 'success'
                limited_until = None
                try:
                    # No hidden retries: every provider attempt needs its own reservation.
                    if tavily:
                        async with httpx.AsyncClient(timeout=s.http_timeout_seconds, follow_redirects=False) as client:
                            response = await client.post('https://api.tavily.com/search',
                                headers={'Authorization': f'Bearer {s.tavily_api_key}'},
                                json={'query':query,'search_depth':'basic','max_results':10,'auto_parameters':False})
                            response.raise_for_status()
                        rows = response.json()['results']
                    else:
                        response = await http.get('https://api.search.brave.com/res/v1/web/search?'+urlencode({'q':query,'count':10}),
                            headers={'X-Subscription-Token':s.brave_search_api_key,'Accept':'application/json'},robots=False,max_attempts=1)
                        rows = response.json().get('web',{}).get('results',[])
                    if not isinstance(rows, list):
                        raise ValueError('invalid search response')
                    for row in rows:
                        if isinstance(row, dict) and row.get('url'):
                            signals.append({'url':row['url'],'title':row.get('title',''),'snippet':(row.get('description') or row.get('content') or '')[:1500],
                                            'query':query,'reason':'search','evidence_level':'snippet'})
                    if not signals: outcome = 'empty'
                    successes += 1
                except Exception as error:
                    outcome='failed';errors=[type(error).__name__];failures.append(qid)
                    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 429:
                        retry = error.response.headers.get('Retry-After', '')
                        delay = int(retry) if retry.isdigit() else 6 * 3600
                        limited_until = (stamp + timedelta(seconds=max(60, delay))).isoformat()
                write_json(service.spool/(uuid.uuid4().hex+'.json'),{'as_of':stamp.isoformat(),'runs':[
                    {'source':'search','operation':'search','search_id':search_id,'query_id':qid,'query':query,'items':[],
                     'signals':signals,'outcome':outcome,'errors':errors, 'provider':s.event_search_provider,
                     'rate_limited_until':limited_until}]})
                result=await service.apply_staged()
                if result.get('errors') or result.get('deferred'): return result
                if limited_until: return {'outcome':'rate_limited','retry_at':limited_until}
            outcome = 'failed' if failures and not successes else 'partial' if failures else 'success'
            if not failures and not successes:
                return {'skipped': True, 'reason': 'no due queries'}
            return {'outcome': outcome, 'queries': successes, 'failed_queries': failures}
        except OperationInProgress: return {'deferred':True}
        finally: await http.close()
