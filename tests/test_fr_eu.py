import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app.models import SourceItem
from app.pipeline.classify import classify_item
from app.pipeline.candidates import config
from app.pipeline.fr_eu import evaluate_fr_eu
from app.pipeline.career import classify_v3

STAMP = datetime(2027, 1, 1, tzinfo=timezone.utc)


def posting(language="프랑스어 필수", work="프랑스 유통사 발굴 및 계약 협상", **changes):
    item = SourceItem(source="company", source_id="demo-1", source_url="https://example.org/1",
                      company_raw="㈜뷰티셀렉션", title_raw="사업개발 인턴", active=True, discovered_at=STAMP,
                      raw_metadata={"location": "서울", "application_urls": ["https://example.org/apply/1"]},
                      body_text=f"담당업무\n{work}\n지원자격\n재학생 지원 가능\n{language}")
    return item.model_copy(update=changes)


@pytest.mark.parametrize("language,expected", [
    ("프랑스어 비즈니스 협상 필수", "required"), ("français courant exigé", "required"),
    ("French required", "required"), ("불어 필수, DELF B2 우대", "required"),
    ("영어 필수, 불어 우대", "preferred"), ("불어 필수 아님, 가능자 우대", "preferred"),
    ("French is a plus", "preferred"), ("Korean and/or French preferred", "preferred"),
    ("le français serait un atout", "preferred"), ("français souhaité", "preferred"),
    ("이런 경험이 있다면 더 좋아요\n영어, 프랑스어, 독일어", "preferred"),
    ("국가별 언어 필수", "required"),
])
def test_language(language, expected):
    item = posting(language)
    result = evaluate_fr_eu(item, classify_v3(item), config("fr_eu"))
    assert (result.decision, result.language, result.eligibility) == ("match", expected, "pass")
    assert result.work_location == "서울" and result.markets == ["FR"]
    assert all(len(e.quote) <= 160 and e.source_id == item.source_id for e in result.evidence)


@pytest.mark.parametrize("work,expected", [
    ("프랑스 시장 인터뷰와 진입 타당성 검토", "FR"),
    ("제네바 고객사 발굴·협상", "CH"), ("EU 판권 계약 검토", "EU"),
    ("프랑스 고객 인터뷰로 수요 검증", "FR"),
    ("프랑스 광고 전환 분석과 개선안 도출\n경쟁사 기반 채널 전략 제안", "FR"),
    ("스위스 시장 투자검토", "CH"), ("독일 시장 가격 분석", "DE"),
])
def test_market_and_value(work, expected):
    item = posting(work=work)
    result = evaluate_fr_eu(item, classify_v3(item), config("fr_eu"))
    assert result.decision == "match" and result.markets == [expected]


@pytest.mark.parametrize("language,work,decision", [
    ("프랑스 근무 경험 우대", "EU 판권 계약 검토", "reject"),
    ("불어 불필요", "EU 판권 계약 검토", "reject"),
    ("불어 혹은 영어 가능", "EU 판권 계약 검토", "reject"),
    ("유럽 언어 택1: 영어 및 불어", "유럽 시장 투자검토", "review"),
    ("불어 필수", "아프리카 전담 투자검토", "reject"),
    ("불어 필수", "프랑스 번역 전담", "reject"),
    ("불어 필수", "프랑스 매출 입력", "reject"),
    ("불어 필수", "EMEA 시장 투자검토", "review"),
    ("불어 필수\n불어 불필요", "EU 판권 계약 검토", "review"),
    ("불어 필수", "프랑스 광고 전환 분석 후 개선안", "reject"),
])
def test_exclusions(language, work, decision):
    item = posting(language, work)
    assert evaluate_fr_eu(item, classify_v3(item), config("fr_eu")).decision == decision


@pytest.mark.parametrize("extra,expected", [("취업허가 필수", "review"), ("협약서 필요", "review"),
                                           ("졸업자만", "reject"), ("경력 3년 이상 필수", "reject")])
def test_eligibility(extra, expected):
    item = posting("불어 우대\n" + extra)
    result = evaluate_fr_eu(item, classify_v3(item), config("fr_eu"))
    assert result.decision == "match" and result.eligibility == expected


def test_mode_and_summary(settings):
    item = posting()
    baseline = classify_v3(item)
    for mode in ("off", "shadow", "live"):
        s = replace(settings, career_v3=True, fr_eu_mode=mode)
        result = asyncio.run(classify_item(item, s))
        assert result.model_dump(exclude={"fr_eu", "fr_eu_suppressed"}) == baseline.model_dump(exclude={"fr_eu", "fr_eu_suppressed"})
        assert bool(result.fr_eu) == (mode != "off")
        assert result.fr_eu_suppressed == (mode == "shadow")
    summary = posting(source="saramin", raw_metadata={"keyword_query": "프랑스어 우대"})
    assert asyncio.run(classify_item(summary, s)).fr_eu.decision == "review"
    assert not replace(s, career_v3=False).fr_eu_enabled
    with pytest.raises(ValueError):
        replace(s, fr_eu_mode="invalid")


def test_separate_roles_and_intro():
    item = posting(body_text="회사 소개\n파리 본사\n직무: 사업개발 인턴\n담당업무\n국내 전담 투자검토\n직무: 번역 인턴\n필수요건\n불어 필수")
    result = evaluate_fr_eu(item, classify_v3(item), config("fr_eu"))
    assert result.decision == "reject" and not result.markets


def test_ninehire_collection(settings):
    from pathlib import Path
    import httpx
    from app.collectors.company import CompanyCollector
    company = {**config("fr_eu")["employers"][0], "collector": "ninehire", "id": "beautyselection"}
    html = Path("tests/fixtures/fr_eu/ninehire.html").read_text(encoding="utf8")
    def responder(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /")
        if request.url.path == "/careers":
            return httpx.Response(200, text='<a href="/job_posting/one?utm_source=ad">프랑스 사업개발 인턴</a>'
                                  '<a href="/job_posting/two">사업개발 인턴</a>'
                                  '<a href="/job_posting/three">인재풀 인턴</a>')
        return httpx.Response(200, text=html if request.url.path.endswith("one") else "<main></main>")

    async def run():
        s = replace(settings, career_v3=True, fr_eu_mode="shadow")
        async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as client:
            collector = CompanyCollector(s, client, [company])
            first, pending = await collector.collect()
            assert first.source_id == "beautyselection:one" and first.source_url.endswith("/one")
            assert first.raw_metadata["application_urls"][-1].endswith("/apply/one")
            assert first.raw_metadata["location"] == "서울" and first.deadline.year == 2030
            assert first.raw_metadata["historical"] and first.active is True
            result = await classify_item(first, s)
            assert result.fr_eu.language == "preferred" and result.fr_eu.decision == "match"
            assert pending.active is None and not pending.raw_metadata["detail_complete"]
            assert (await classify_item(pending, s)).fr_eu.decision == "review"
            assert collector.detail_failures == 1
    asyncio.run(run())


def test_spare_slot_only(settings):
    from app.collectors.discovery import LinkareerCollector
    from app.collectors.saramin import SaraminCollector
    from app.keyword_plan import select_keywords, tiers
    s = replace(settings, career_v3=True, fr_eu_mode="shadow")
    for collector in (LinkareerCollector(s), SaraminCollector(s)):
        if isinstance(collector, LinkareerCollector):
            terms = collector._keywords()
            levels = {k: tiers(terms)[k] for k in terms}
        else:
            levels = collector.levels
        assert set(collector.fr_keywords) == set(config("fr_eu")["keywords"])
        assert select_keywords(collector, levels, {}, 2, STAMP)[0] not in collector.fr_keywords
        assert collector.fr_budget_delay == 1
        history = {k: {"success": STAMP.isoformat()} for k in levels if k not in collector.fr_keywords}
        selected = select_keywords(collector, levels, history, 4, STAMP)
        assert len(selected) == 1 and selected[0] in collector.fr_keywords
    assert not LinkareerCollector(replace(s, fr_eu_mode="off")).fr_keywords


def service(settings, mode, monkeypatch):
    from app.service import RadarService
    from app import service as service_module
    s = replace(settings, career_v3=True, fr_eu_mode=mode, dry_run=False, telegram_bot_token="mock", telegram_chat_id="1")
    radar = RadarService(s)
    radar._persist = AsyncMock(return_value=True)
    client = AsyncMock()
    client.send_message.return_value = {"ok": True, "result": {"message_id": 10}}
    monkeypatch.setattr(service_module, "TelegramClient", lambda _: client)
    return radar, client


def test_vault_roundtrip_and_delivery(settings, monkeypatch):
    from app.vault.index import load_index, rebuild_index
    from app.telegram.commands import select_entries, handle_command
    from app.vault.note_writer import read_note
    radar, client = service(settings, "live", monkeypatch)
    item = posting()
    async def run():
        metrics = await radar.pipeline.ingest([item])
        assert not metrics.errors and metrics.fr_eu_counts["match"] == 1
        entries = load_index(settings.index_path)
        assert entries == rebuild_index(settings.radar_root)
        entry = entries[0]
        assert entry.fr_eu.decision == "match" and entry.priority == classify_v3(item).priority
        assert select_entries("/france", entries) == entries
        assert not select_entries("/fr_review", entries)
        await handle_command(client, "1", "/france@bot", entries, "HEALTHY", fr_eu_enabled=True)
        assert "불어 필수" in client.send_message.call_args.args[1]
        client.reset_mock()
        assert await radar._send_immediate_alerts([item]) == 1
        text = client.send_message.call_args.args[1]
        assert "[불어 필수 · 프랑스]" in text and "서울" in text and "유통사" in text
        assert await radar._send_immediate_alerts([item]) == 0
        changed = posting("불어 우대")
        assert not (await radar.pipeline.ingest([changed])).errors
        new = load_index(settings.index_path)[0]
        assert new.fr_eu.language == "preferred" and new.material_fingerprint == entry.material_fingerprint
        assert await radar._send_immediate_alerts([changed]) == 0
        await radar._send_digest_unlocked()
        assert client.send_message.await_count == 1
        assert read_note(settings.vault_root / entry.file_path)[0]["telegram_alerted_at"]
        assert not (await radar.pipeline.ingest([posting("영어 필수")])).errors
        assert load_index(settings.index_path)[0].fr_eu.decision == "reject"
    asyncio.run(run())


@pytest.mark.parametrize("mode,initial", [("shadow", False), ("live", True)])
def test_no_replay_or_digest(settings, monkeypatch, mode, initial):
    from app.vault.index import load_index
    radar, client = service(settings, mode, monkeypatch)
    item = posting(title_raw="VC 투자심사 인턴")
    item.raw_metadata.update(fr_eu_only=True, fr_eu_initial=initial)
    async def run():
        assert not (await radar.pipeline.ingest([item])).errors
        entry = load_index(settings.index_path)[0]
        assert entry.priority == "S" and entry.fr_eu_suppressed
        assert await radar._send_immediate_alerts([item]) == 0
        await radar._send_digest_unlocked()
        live = replace(radar.settings, fr_eu_mode="live")
        from app.service import RadarService
        fresh = RadarService(live)
        fresh._persist = radar._persist
        item.raw_metadata["fr_eu_initial"] = False
        await fresh.pipeline.ingest([item])
        assert await fresh._send_immediate_alerts([item]) == 0
        await fresh._send_digest_unlocked()
        assert not client.send_message.called
    asyncio.run(run())


def test_summary_to_official_and_back(settings, monkeypatch):
    from app.vault.index import load_index
    radar, client = service(settings, "live", monkeypatch)
    summary = posting(source="saramin", source_id="71", source_url="https://example.org/s",
                      body_text="프랑스어 우대", title_raw="사업개발 인턴")
    summary.raw_metadata.update(fr_eu_only=True, detail_complete=False)
    official = posting()
    official.raw_metadata["fr_eu_only"] = True
    async def run():
        for item in (summary, official, summary, official):
            assert not (await radar.pipeline.ingest([item])).errors
            await radar._send_immediate_alerts([item])
        entries = load_index(settings.index_path)
        assert len(entries) == 1 and entries[0].fr_eu.decision == "match"
        assert entries[0].detail_complete and entries[0].source_urls[0] == official.source_url
        assert client.send_message.await_count == 1
    asyncio.run(run())


@pytest.mark.parametrize("status", ["applied", "ignored", "unrelated", "waiting", "rejected"])
def test_latest_status_blocks_delivery(settings, monkeypatch, status):
    from app.vault.index import load_index
    from app.vault.frontmatter import parse_frontmatter, render_frontmatter
    radar, client = service(settings, "live", monkeypatch)
    item = posting()
    item.raw_metadata["fr_eu_only"] = True
    asyncio.run(radar.pipeline.ingest([item]))
    path = settings.vault_root / load_index(settings.index_path)[0].file_path
    metadata, body = parse_frontmatter(path.read_text(encoding="utf8"))
    metadata["user_status"] = status
    path.write_text(render_frontmatter(metadata) + body, encoding="utf8")
    assert asyncio.run(radar._send_immediate_alerts([item])) == 0
    assert not client.send_message.called


def test_existing_alert_and_off_mode(settings, monkeypatch):
    from app.vault.index import load_index
    radar, client = service(settings, "live", monkeypatch)
    item = posting(title_raw="VC 투자심사 인턴")
    async def run():
        await radar.pipeline.ingest([item])
        entry = load_index(settings.index_path)[0]
        assert entry.priority == "S"
        assert await radar._send_immediate_alerts([item]) == 1
        assert await radar._send_immediate_alerts([item]) == 0
        radar.pipeline.settings = replace(radar.settings, fr_eu_mode="off")
        await radar.pipeline.ingest([item])
        assert load_index(settings.index_path)[0].fr_eu == entry.fr_eu
        assert client.send_message.await_count == 1
    asyncio.run(run())


def test_reassessment_uses_current_source(settings):
    from app.vault.job_fit_audit import reevaluate_fit
    from app.pipeline.update import IngestionPipeline
    s = replace(settings, career_v3=True, fr_eu_mode="shadow")
    pipeline = IngestionPipeline(s)
    asyncio.run(pipeline.ingest([posting(), posting("영어 필수")]))
    report = reevaluate_fit(settings.radar_root, v3=True, include_unchanged=True, fr_eu_mode="shadow")
    assert report["rows"][0]["fr_eu"]["decision"] == "reject"


def test_unverified_company_and_review_command(settings):
    from app.pipeline.update import IngestionPipeline
    from app.telegram.commands import select_entries
    from app.vault.index import load_index
    s = replace(settings, career_v3=True, fr_eu_mode="shadow")
    item = posting(company_raw="신규 회사")
    asyncio.run(IngestionPipeline(s).ingest([item]))
    entries = load_index(settings.index_path)
    assert not select_entries("/france", entries)
    assert select_entries("/fr_review", entries) == entries
    assert entries[0].fr_eu.reasons == ["unverified_employer"]


def test_spare_linkareer_detail(settings):
    from app.collectors.discovery import LinkareerCollector
    from tests.test_discovery_collectors import linkareer_list, linkareer_detail
    s = replace(settings, career_v3=True, fr_eu_mode="shadow", discovery_max_details=1)
    collector = LinkareerCollector(s)
    collector._check_robots = AsyncMock()
    keyword = "프랑스 사업개발"
    collector._keyword_window = lambda: [keyword]
    collector._keywords()
    collector.initial_queries = {keyword}
    def page(text):
        return text.replace("새로운벤처캐피탈", "뷰티셀렉션").replace("투자전략 인턴", "프랑스 사업개발 인턴")
    collector._list_page = AsyncMock(return_value=page(linkareer_list(ids=(101, 102), keyword=keyword)))
    collector.get_text = AsyncMock(return_value=page(linkareer_detail()).replace(
        "투자 시장 조사 및 포트폴리오 분석을 담당합니다.", "담당업무<br>프랑스 유통사 발굴 및 협상<br>지원자격<br>불어 우대"))
    item, = asyncio.run(collector.collect())
    assert item.raw_metadata["fr_eu_initial"] and item.raw_metadata["detail_complete"]
    assert collector.detail_fetches == 1 and keyword in collector.resume
    assert asyncio.run(classify_item(item, s)).fr_eu.decision == "match"


def test_saramin_summary_cannot_confirm_language(settings):
    from app.collectors.saramin import SaraminCollector
    s = replace(settings, career_v3=True, fr_eu_mode="live")
    collector = SaraminCollector(s)
    job = {"id": "7", "company": {"name": "뷰티셀렉션"}, "position": {"title": "프랑스 사업개발 인턴"},
           "keyword": "프랑스어 필수, 유통사 발굴 및 협상, 재학생 지원 가능"}
    item = collector._source_item(job, "프랑스어 인턴")
    assert not item.raw_metadata["detail_complete"]
    assert asyncio.run(classify_item(item, s)).fr_eu.decision == "review"


def test_review_no_alert_and_no_cross_job_merge(settings, monkeypatch):
    from app.vault.index import load_index
    radar, client = service(settings, "live", monkeypatch)
    first = posting("프랑스어 우대\n협약서 필요")
    second = posting("불어 필수", source_id="two", source_url="https://example.org/2",
                     raw_metadata={"application_urls": ["https://example.org/apply/2"]})
    first.raw_metadata["fr_eu_only"] = True
    second.raw_metadata["fr_eu_only"] = True
    async def run():
        await radar.pipeline.ingest([first, second])
        assert len(load_index(settings.index_path)) == 2
        assert await radar._send_immediate_alerts([first, second]) == 1
        assert client.send_message.await_count == 1
    asyncio.run(run())


def test_disallowed_ninehire_listing(settings):
    from app.collectors.company import CompanyCollector
    from app.collectors.base import CollectorError
    import httpx
    requests = []
    def respond(request):
        requests.append(request.url.path)
        return httpx.Response(200, text="User-agent: *\nDisallow: /")
    company = {**config("fr_eu")["employers"][0], "id": "beautyselection", "collector": "ninehire"}
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            collector = CompanyCollector(replace(settings, career_v3=True, fr_eu_mode="shadow"), client, [company])
            with pytest.raises(CollectorError):
                await collector.collect()
    asyncio.run(run())
    assert requests == ["/robots.txt"]
