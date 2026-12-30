import pytest

from app.collectors.company import is_target_posting
from app.pipeline.discovery import is_junior_title


@pytest.mark.parametrize(
    "title",
    "신입 신입사원 신입/경력 신입·경력 경력무관 경력불문 주니어 사원급 조사역 연구원 어시스턴트 계약직 Trainee Junior Analyst Associate RA채용 IB인턴 신입공채 공채".split(),
)
def test_retrieve(title):
    assert is_target_posting(title)
    assert is_junior_title(title)


@pytest.mark.parametrize(
    "title",
    [
        "International Sales",
        "Internal Audit",
        "Internet",
        "Internal Audit Senior Manager",
        "인턴 경험 우대 경력직",
        "투자팀 경력 7년 필수",
    ],
)
def test_exclude(title):
    assert not is_junior_title(title)
    assert not is_target_posting(title)


import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx

from app.collectors.saramin import SaraminCollector
from app.keyword_plan import due
from app.models import ClassificationResult, SourceItem
from app.pipeline.career import classify_v3
from app.pipeline.review import review
from app.service import RadarService, can_notify
from app.telegram.formatter import job_alert
from app.vault.index import rebuild_index
from app.vault.job_fit_audit import reevaluate_fit


def sample(title, body="", **kw):
    return SourceItem(
        source="company",
        source_id="example",
        source_url="https://example.org/job",
        title_raw=title,
        body_text=body,
        discovered_at=datetime.now(timezone.utc),
        **kw,
    )


@pytest.mark.parametrize(
    "title,score",
    [
        ("콘텐츠 VC 투자심사 인턴", 95),
        ("문화펀드 투자본부 신입", 95),
        ("IP 라이선싱 신입", 85),
        ("스튜디오 사업기획 인턴", 75),
        ("영화 투자배급 인턴", 88),
        ("웹툰 해외판권 사업 신입", 85),
        ("콘텐츠 수급 계약직 경력무관", 85),
        ("글로벌 콘텐츠 사업개발 인턴", 80),
        ("전략투자팀 신입", 92),
        ("[PE] Investment Analyst Intern", 90),
        ("[VC] 투자팀 신입", 90),
        ("IB인턴", 85),
        ("증권사 리서치 RA", 82),
        ("FAS Valuation Intern", 82),
        ("투자팀 신입 및 경력", 90),
        ("경영기획 신입", 75),
        ("M&A팀 신입", 85),
        ("콘텐츠 마케팅 전략 인턴", 50),
        ("퍼포먼스 마케팅", 40),
        ("SNS 운영", 25),
        ("단순 사무보조", 20),
        ("사업지원", 55),
        ("FP&A", 65),
        ("기업금융", 72),
        ("자산운용", 78),
        ("콘텐츠 사업전략 인턴", 83),
        ("CJ ENM 전략투자 신입", 92),
    ],
)
def test_scores(title, score):
    c = classify_v3(sample(title))
    assert c.career_fit_score == score
    assert c.evidence_lines and c.evidence_lines[0] in title
    assert ClassificationResult.model_validate(c.model_dump()) == c


@pytest.mark.parametrize(
    "title",
    [
        "International Sales 경력 5년",
        "Internal Audit Senior Manager",
        "Regulatory Affairs RA",
        "Process Engineer",
        "네트워크 IP 엔지니어",
        "SNS 콘텐츠 업로드 인턴",
        "투자상품 전화 영업",
        "단순 영상 편집",
        "인플루언서 마케팅 운영",
        "투자유치 경험이 있는 회사의 백엔드 개발자",
        "인턴 경험 우대 경력직",
        "글로벌 고객센터 운영",
        "Video Conference VC",
        "IP Network",
        "소프트웨어 개발",
        "포트폴리오 제출",
        "디자인 트렌드 리서치",
        "PR 리서치",
        "영화사 사무보조",
    ],
)
def test_low(title):
    assert classify_v3(
        sample(title, "회사 소개\n투자유치 성공\n우대사항\n투자심사 경험")
    ).priority not in ("S", "A")


@pytest.mark.parametrize(
    "title,body,expected",
    [
        ("투자심사 신입", "경력 3년 이상 우대", "New Graduate"),
        ("채용", "경력무관", "Junior"),
        ("투자팀 경력 7년 필수", "", "Experienced"),
        ("투자팀 신입 또는 경력 2년", "", "Mixed"),
        ("투자팀 인턴 및 경력 심사역", "", "Mixed"),
        ("리서치", "경력 0~3년", "Junior"),
        ("Analyst", "", "Unknown"),
        ("계약직", "", "Unknown"),
        ("공채", "인턴 경험 우대", "Unknown"),
        ("콘텐츠 사업기획 신입", "우대사항\n경력 3년 이상", "New Graduate"),
        ("채용", "필수 요건\n경력 3년 이상 필수", "Experienced"),
    ],
)
def test_rank(title, body, expected):
    assert classify_v3(sample(title, body)).seniority == expected


def test_dimensions():
    c = classify_v3(sample("콘텐츠 전문 VC 투자심사 인턴"))
    assert c.career_tracks == ["T1", "T2"] and c.industry_tags == ["Content", "Finance"]
    assert c.employer_type == "VC" and c.investment_exposure


def test_requirements(monkeypatch):
    from app.pipeline import eligibility
    original = eligibility.config
    monkeypatch.setattr(eligibility, "config", lambda name: {
        **original(name), "graduation_month": "2030-06"
    })
    c = classify_v3(
        sample(
            "졸업예정자 대상 정규직 공채", "지원 자격\n2027년 2월 졸업예정자\n주 5일"
        )
    )
    assert (
        c.weekly_days == 5
        and c.graduation_cutoff == "2027-02"
        and c.application_status == "ineligible"
    )


def test_europe():
    a = sample("IP 라이선싱 신입", "회사소개\n유럽 사업")
    b = sample("IP 라이선싱 신입", "담당 업무\n프랑스 판권 협상")
    assert (
        classify_v3(a).career_fit_score == 85 and classify_v3(b).career_fit_score > 85
    )


def test_crossyear():
    c = classify_v3(
        sample(
            "IP 사업 인턴",
            "3개월",
            start_date=date(2026, 12, 1),
            end_date=date(2027, 2, 1),
        )
    )
    assert c.summer_fit == "LOW"


def test_saramin(settings):
    c = SaraminCollector(settings)
    i = c._source_item({"id": "1", "position": {"title": "웹툰 해외판권 신입"}}, "IB")
    assert classify_v3(i).category == "Content"
    assert (
        classify_v3(i).career_tracks == classify_v3(sample(i.title_raw)).career_tracks
    )


@pytest.mark.parametrize("blocked", [True, False])
def test_pipeline(settings, blocked):
    s = replace(settings, career_v3=True)
    i = sample(
        "콘텐츠 VC 투자심사 신입",
        "담당 업무\n투자심사\n지원 자격\n"
        + ("재학생 지원 불가" if blocked else "자격 미정"),
    )
    pipeline = RadarService(s).pipeline
    for _ in range(2):
        assert not asyncio.run(pipeline.ingest([i])).errors
    (e,) = rebuild_index(s.radar_root)
    assert e.priority == "S" and can_notify(e) != blocked
    text, markup = job_alert(e.id, i, classify_v3(i))
    assert "S 95" in text and "T1/T2" in text and "지원 완료" in str(markup)


def test_reclassify(settings):
    i = sample("콘텐츠 VC 투자심사 신입", "담당 업무\n투자심사")
    assert not asyncio.run(RadarService(settings).pipeline.ingest([i])).errors
    p = next((settings.radar_root / "Jobs").rglob("*.md"))
    p.write_text(
        p.read_text(encoding="utf8").replace("unreviewed", "interested"),
        encoding="utf8",
    )
    before = p.read_bytes()
    assert (
        reevaluate_fit(settings.radar_root, v3=True)["changed"] == 1
        and before == p.read_bytes()
    )
    reevaluate_fit(settings.radar_root, v3=True, apply=True)
    (e,) = rebuild_index(settings.radar_root)
    assert e.user_status == "interested" and not can_notify(e) and e.priority == "S"
    assert not reevaluate_fit(settings.radar_root, v3=True)["changed"]


def test_schedule():
    now = datetime.now(timezone.utc)
    assert due(
        {"old": 4, "new": 0},
        {"old": {"success": (now - timedelta(hours=80)).isoformat()}},
        2,
        now,
    ) == ["new", "old"]


def test_budget(settings):
    c = SaraminCollector(replace(settings, career_v3=True, saramin_daily_limit=12))
    c.get_json = AsyncMock(return_value={"jobs": {"total": 0, "job": []}})
    asyncio.run(c.collect())
    state = c.ledger._read()
    assert all(x in state["watermarks"] for x in c.content_keywords)
    assert "schedule" not in state
    c.commit_cursor()
    assert c.ledger._read()["schedule"]


def test_review_failure(settings, monkeypatch):
    s = replace(
        settings,
        dry_run=False,
        career_llm=True,
        openai_api_key="mock",
        openai_model_classifier="mock",
    )
    i = sample("콘텐츠 VC 투자심사 인턴", "담당 업무\n투자심사")
    c = classify_v3(i)
    mock = AsyncMock(side_effect=httpx.TimeoutException("timeout"))
    monkeypatch.setattr(httpx.AsyncClient, "post", mock)
    assert asyncio.run(review(i, c, s)) == c and mock.await_count == 1


def test_failed_retries_are_counted(settings):
    async def run():
        mock = httpx.MockTransport(lambda req: httpx.Response(503))
        async with httpx.AsyncClient(transport=mock) as client:
            c = SaraminCollector(
                replace(settings, http_retries=2), client=client, keywords=["IB"]
            )
            from app.collectors.base import CollectorError

            with pytest.raises(CollectorError):
                await c.collect()
            assert sum(c.ledger._read()["days"].values()) == 2

    asyncio.run(run())


def test_routing_unregistered(settings):
    from app.pipeline.classify import classify_item

    c = asyncio.run(classify_item(sample("웹툰 콘텐츠 인턴"), settings))
    assert c.category == "Content"


def test_terms_unchanged_inside_company(monkeypatch):
    import app.content_watchlist as w

    monkeypatch.setattr(
        w, "load_content_watchlist", lambda root: [{"company": "Coincide"}]
    )
    assert w.content_company_for("Coincide Inc.") is not None
    assert w.content_company_for("ide") is None


def test_no_experience_bonus():
    c = classify_v3(
        sample("사업기획 신입", "회사소개\n프랑스 사업\n우대 조건\n경력 3년 이상")
    )
    assert c.career_fit_score == 75 and c.experience_min == 0


def test_resume_same_keyword(settings):
    from app.collectors.base import ListEntry
    from app.collectors.discovery import LinkareerCollector

    async def run():
        s = replace(settings, linkareer_keywords_per_run=1, discovery_max_details=1)
        ids = []
        for _ in range(2):
            c = LinkareerCollector(s)
            c._check_robots = AsyncMock()
            c._list_page = AsyncMock(return_value="")
            c.get_text = AsyncMock(return_value="")
            c.parse_list = lambda *args: (
                [
                    ListEntry(str(i), "VC 투자심사 인턴", "https://example.org", "")
                    for i in range(2)
                ],
                2,
            )
            c.parse_detail = lambda html, e: sample(e.title).model_copy(
                update={"source_id": e.source_id}
            )
            ids.extend(i.source_id for i in await c.collect())
            c.commit_cursor()
        assert ids == ["0", "1"]

    asyncio.run(run())


def test_review_grounding_and_cache(settings, monkeypatch):
    import json

    s = replace(
        settings,
        dry_run=False,
        career_llm=True,
        openai_api_key="mock",
        openai_model_classifier="mock",
    )
    i = sample("콘텐츠 VC 투자심사 인턴", "담당 업무\n투자심사")
    c = classify_v3(i)

    def response(line):
        return httpx.Response(
            200,
            request=httpx.Request("POST", "https://example.org"),
            json={
                "output": [
                    {
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps({"duties": [line]}),
                            }
                        ]
                    }
                ]
            },
        )

    mock = AsyncMock(side_effect=[response("허위 조건"), response("투자심사")])
    monkeypatch.setattr(httpx.AsyncClient, "post", mock)
    assert not asyncio.run(review(i, c, s)).review_evidence
    for _ in range(2):
        assert asyncio.run(review(i, c, s)).review_evidence == ["투자심사"]
    assert mock.await_count == 2


def test_s_alert_once(settings, monkeypatch):
    from unittest.mock import Mock

    import app.service as service

    s = replace(settings, career_v3=True)
    i = sample("콘텐츠 VC 투자심사 신입", "담당업무\n투자심사")
    asyncio.run(RadarService(s).pipeline.ingest([i]))
    client = AsyncMock()
    client.send_message.return_value = {"ok": True, "result": {"message_id": 1}}
    monkeypatch.setattr(service, "TelegramClient", Mock(return_value=client))
    s = replace(s, dry_run=False, telegram_chat_id="mock", telegram_bot_token="mock")
    instance = RadarService(s)
    instance._persist = AsyncMock(return_value=True)
    assert asyncio.run(instance._send_immediate_alerts([])) == 1
    assert asyncio.run(instance._send_immediate_alerts([i])) == 0
    assert client.send_message.await_count == 1


def test_new_search_has_backfill(settings):
    s = replace(settings, career_v3=True)
    c = SaraminCollector(s)
    c.levels = {"new": 0}
    c.get_json = AsyncMock(return_value={"jobs": {"total": 0, "job": []}})
    asyncio.run(c.collect(published_min=datetime.now(timezone.utc).isoformat()))
    baseline = datetime.fromisoformat(
        c.ledger._read()["watermarks"]["new"]["published_min"]
    )
    assert (datetime.now(timezone.utc) - baseline).days == 14
    c.commit_cursor()
    c2 = SaraminCollector(s)
    c2.levels = {"second": 1, "new": 0}
    c2.get_json = c.get_json
    asyncio.run(c2.collect())
    assert set(c2.attempts) == {"second"}


def test_asset_research_is_not_asset_management():
    c = classify_v3(
        sample(
            "콘텐츠 마케팅 인턴",
            "담당 업무\n보험·재보험, 자산운용, 금융교육 등 금융 산업 리서치",
        )
    )
    assert c.primary_function != "Asset Management" and c.priority not in {"S", "A"}


def test_french_language():
    c = classify_v3(sample("경영기획 신입", "필수 요건\n프랑스어 능통자"))
    assert c.career_fit_score == 79 and c.language_requirements


def test_duties_first():
    c = classify_v3(
        sample("투자심사 인턴", "담당 업무\nSNS 운영\n우대사항\n경력 3년 이상")
    )
    assert c.primary_function == "Marketing Operations" and c.seniority == "Intern"


def test_reclassification_email_opt_out(settings):
    i = sample("콘텐츠 VC 투자심사 인턴", "담당업무\n투자심사")
    p = RadarService(settings).pipeline
    assert not asyncio.run(p.ingest([i])).errors
    reevaluate_fit(settings.radar_root, v3=True, apply=True)
    v3 = RadarService(replace(settings, career_v3=True)).pipeline
    assert not asyncio.run(v3.ingest([i])).errors
    (e,) = rebuild_index(settings.radar_root)
    assert not can_notify(e)


@pytest.mark.parametrize("title", [
    "[교보자산운용] 연금WM 디지털마케팅(사원~대리급) 채용공고",
    "[피데스자산운용] 투자운용본부(마케팅인력) 채용(채용연계형인턴)",
    "퍼시픽자산운용(운용본부 펀드회계팀)채용 공고의 건",
    "[파인밸류자산운용] 준법감시인 채용공고",
])
def test_asset_manager_company_is_not_role(title):
    c = classify_v3(sample(title, company_raw="퍼시픽자산운용"))
    assert c.priority not in {"S", "A"}


def test_asset_manager_actual_research():
    c = classify_v3(sample("[한국투자증권] 리서치본부 인턴 모집 공고", company_raw="한국투자증권"))
    assert c.priority == "A"


def test_sales_execution_priority_over_incidental_planning():
    item = sample("아티스트 파트너십 영업 (일본 현지채용)",
                  "담당 업무\n]\n파트너십 영업 업무\n신규 아티스트 영입을 위한 영업 업무\n커뮤니티 운영 전략 기획 수립 및 실행")
    c = classify_v3(item)
    assert c.priority == "B" and c.role_family == "Sales"
    assert c.duty_lines[0] == "파트너십 영업 업무"
    assert "Planning" in c.secondary_functions


def test_business_development_with_sales_support():
    c = classify_v3(sample("글로벌 콘텐츠 사업개발 인턴", "담당 업무\n사업개발\n영업 업무 지원"))
    assert c.priority == "A"


def test_overseas_multi_team_business_development():
    c = classify_v3(sample("[미국] 자동차 부품기업 IT / 회계 / 사업개발팀 신입"))
    assert c.priority == "B" and c.career_fit_score == 55
    assert "해외 근무지" in c.application_checks and "T3" not in c.career_tracks


def test_domestic_content_business_development():
    c = classify_v3(sample("글로벌 콘텐츠 사업개발 신입", raw_metadata={"location":"서울"}))
    assert c.priority == "A" and c.career_fit_score == 80


@pytest.mark.parametrize("body", ["관련 업무 5년 이상", "경력 3년 이상 필수, 영어 우대",
                                 "영어 우대, 경력 3년 이상 필수", "3 years of experience"])
def test_required_experience_blocks_alerts(body):
    result = classify_v3(sample("VC 투자심사 인턴", body))
    assert result.application_status == "ineligible"
    assert result.priority == "S"


def test_student_scope_and_work_order():
    result = classify_v3(sample("VC 투자팀 인턴", "대학원 재학생 지원 불가\n학부 재학생 지원 가능"))
    assert result.student_eligible is True
    result = classify_v3(sample("VC 투자팀 인턴", "국내 4년제 대학 재학생 지원 가능"))
    assert result.student_eligible is None and result.application_status == "needs_verification"
    scores = [classify_v3(sample("VC 투자팀 인턴", "담당업무\n" + body)).career_fit_score
              for body in ("사무보조\n투자검토 및 기업가치평가", "투자검토 및 기업가치평가\n사무보조")]
    assert scores[0] == scores[1] >= 75
    assert classify_v3(sample("PE Analyst Intern", "Deal sourcing and due diligence")).priority in ("A", "S")
