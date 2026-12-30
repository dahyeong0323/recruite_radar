from dataclasses import replace
from datetime import timedelta

from app.events.coverage_discovery import query_candidates, query_id
from app.events.service import EventService, write_json
from .test_events import STAMP


def test_watch_slot_falls_back_to_unchecked_queries(settings):
    service = EventService(replace(settings, event_coverage_enabled=True))
    queries = query_candidates(service, {}, STAMP, 3)
    assert queries
    ledger = {query_id(q): {'next_due_at': (STAMP + timedelta(hours=6)).isoformat()}
              for q in queries}
    assert not query_candidates(service, {'search': {'queries': ledger}}, STAMP, 3)


def test_retired_query_does_not_degrade_coverage(settings):
    service = EventService(replace(settings, event_coverage_enabled=True))
    write_json(service.repository.system / 'state.json', {
        'search_status': 'success', 'search': {'queries': {
            'retired': {'query': 'retired query', 'status': 'failed',
                        'last_completed_at': (STAMP - timedelta(days=10)).isoformat()}}}})
    service.clock = lambda: STAMP
    assert not any('retired' in gap for gap in service.health()['coverage']['gaps'])
