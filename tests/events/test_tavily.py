import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
from datetime import timedelta

from app.events.coverage_discovery import discover
from app.events.health import read_json
from app.events.service import EventService
from .test_events import STAMP


def test_tavily_reserves_before_request_and_preserves_signals(settings, monkeypatch):
    async def run():
        service = EventService(replace(settings, event_coverage_enabled=True,
                                       event_search_provider='tavily', tavily_api_key='test-key'))
        service.clock = lambda: STAMP
        calls = []

        async def post(url, **kwargs):
            ledger = read_json(service.repository.system / 'state.json', {})['search']
            calls.append(ledger['monthly_used'])
            assert url == 'https://api.tavily.com/search'
            assert kwargs['json']['search_depth'] == 'basic'
            if len(calls) == 2:
                raise httpx.ReadTimeout('network error')
            return httpx.Response(200, request=httpx.Request('POST', url), json={'results': [
                {'url': 'https://en.sedaily.com/one', 'title': 'Roadshow', 'content': 'snippet'}]})

        client = AsyncMock()
        client.__aenter__.return_value.post.side_effect = post
        http = AsyncMock()
        monkeypatch.setattr('app.events.coverage_discovery.EventHttp', lambda _: http)
        monkeypatch.setattr('app.events.coverage_discovery.httpx.AsyncClient', lambda **kwargs: client)
        result = await discover(service)
        assert result['outcome'] == 'partial'
        assert calls == [1, 2, 3, 4]
        state = read_json(service.repository.system / 'state.json', {})
        assert state['search']['monthly_used'] == 4
        assert any(row['status'] == 'failed' for row in state['search']['queries'].values())
        signals = read_json(service.repository.system / 'discovery_queue.json', {})['signals']
        assert next(iter(signals.values()))['snippet'] == 'snippet'
        assert not service.repository.load()

    asyncio.run(run())


def test_tavily_missing_key_stops_before_network(settings, monkeypatch):
    service = EventService(replace(settings, event_coverage_enabled=True,
                                   event_search_provider='tavily', tavily_api_key=None))
    service.clock = lambda: STAMP
    http = AsyncMock()
    monkeypatch.setattr('app.events.coverage_discovery.EventHttp', lambda _: http)
    assert asyncio.run(discover(service))['outcome'] == 'not_configured'
    http.get.assert_not_called()


def test_search_catchup_respects_recent_reservations(settings, monkeypatch):
    service = EventService(replace(settings, event_coverage_enabled=True,
                                   event_search_provider='tavily', tavily_api_key='test-key'))
    service.clock = lambda: STAMP
    search = AsyncMock(return_value={'outcome': 'success'})
    monkeypatch.setattr(service, 'discover_search', search)
    assert asyncio.run(service.catch_up_search())['outcome'] == 'success'
    from app.events.service import write_json
    write_json(service.repository.system / 'state.json', {'search': {'queries': {
        'one': {'last_reserved_at': (STAMP - timedelta(hours=1)).isoformat()}}}})
    assert asyncio.run(service.catch_up_search())['skipped']
    assert search.await_count == 1
    write_json(service.repository.system / 'state.json', {'search': {'queries': {
        'one': {'last_reserved_at': (STAMP - timedelta(hours=7)).isoformat()}}}})
    assert asyncio.run(service.catch_up_search())['outcome'] == 'success'
    assert search.await_count == 2


def test_rate_limit_stops_other_slots_after_restart(settings, monkeypatch):
    s = replace(settings, event_coverage_enabled=True, event_search_provider='tavily', tavily_api_key='test-key')
    client = AsyncMock()
    post = client.__aenter__.return_value.post
    post.return_value = httpx.Response(429, headers={'Retry-After': '3600'}, request=httpx.Request('POST', 'https://example.com'))
    monkeypatch.setattr('app.events.coverage_discovery.httpx.AsyncClient', lambda **kwargs: client)
    monkeypatch.setattr('app.events.coverage_discovery.EventHttp', lambda _: AsyncMock())
    for minute in [0, 10]:
        service = EventService(s)
        service.clock = lambda: STAMP + timedelta(minutes=minute)
        assert asyncio.run(discover(service))['outcome'] == 'rate_limited'
    assert post.await_count == 1
    ledger = read_json(service.repository.system / 'state.json', {})['search']
    assert ledger['daily_used'] == ledger['provider_attempts']['tavily'] == 1
