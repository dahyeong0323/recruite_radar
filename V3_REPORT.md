# Recruit Radar V3 검증 보고서

기준은 원격 main 2dc244a다. 기존 로컬 main의 수정 파일은 보존했다. 배포, 운영 Vault 변경, 실제 Telegram 전송, 유료 API 호출은 하지 않았다.

## 원인과 수정

- 회사별 채용 페이지와 외부 검색의 제목 필터가 신입·경력무관을 놓쳤다. 기존 사전 필터에서 신규 테스트 26개 중 22개가 실패했다. 공통 후보 선별 규칙에 신입과 여러 주니어 표현을 추가하고 Intern의 영문 경계를 검사한다. 경력직과 혼합 모집은 별도로 판정한다.
- 사람인은 미등록 회사를 Finance로 고정했고, 추론된 Content가 분류기로 전달되지 않는 경우가 있었다. 업종·고용주·직무와 트랙을 별도 저장한다. 단일 category는 기존 시스템 호환용이다. 회사명 안의 co와 inc는 보존한다.
- 회사 소개와 우대 조건이 직무와 경력에 섞이고 마케팅이 투자와 같은 등급을 받았다. V3는 업무 블록과 제목에서 근거를 찾고 필수 조건을 따로 평가한다. 마케팅 전략 50점, 퍼포먼스 40점, SNS 25점이다. 뷰티와 게임 가중치는 각각 0.65, 0.85로 설정했다. 글로벌 영업 기본값은 55점이다.
- 기존 저장 시 재채점과 인턴 전용 즉시 알림 조건을 V3에서 분리했다. S와 A는 즉시, B는 저녁 요약, C와 Archive는 기록으로 보존한다. 마감·지원 불가·무시·직무 무관·재평가 전용 기록은 발송에서 제외한다. 미래 참고용은 09_Future와 /future에서 확인한다.
- 기존 사람인 키워드 초기화에는 콘텐츠 키워드가 빠졌다. HTTP 재시도도 호출마다 계산한다. 기존 단일 시도 테스트에서 dataclass에 적용되지 않던 설정은 replace로 바로잡고 실제 두 번의 모의 요청을 따로 검증한다.
- 선별 뒤 기존 정규화와 중복 판단, Vault 잠금과 Markdown, 인덱스와 발송함을 재사용한다. 같은 출처 ID는 category가 바뀌어도 유지한다. Event 처리에는 손대지 않았다.

## 검증 범위

실제 공고 비교와 개인 설정 파일은 로컬에 보관한다.

## 검색량과 지연 추정

사람인 기본 검색어 113개는 P0부터 7, 27, 23, 53, 3개다. 목표 간격은 6·12·24·48·72시간이다. 매일 132.5개 검색어를 처리해야 한다. 게시·수정 두 스트림이 각각 한 페이지면 약 265회가 필요하다. 기본 2시간 간격과 8+3개 창은 12회 정기 수집에서 264회다. 470회 한도 중 30회를 남기고 회차당 36회, 일일 최대 440회로 제한한다. 추가 refresh와 재시도도 같은 한도를 사용한다.

30일간 2시간 간격으로 모의 실행했다. 초기 10일을 제외한 평균 간격과 최장 간격이며 운영 측정치는 아니다. 실패 없는 고정 처리량을 가정했다.

|회당 처리 검색어|P0|P1|P2|P3|P4|
|---|---|---|---|---|---|
|11개|6 / 6|12.7 / 16|25.7 / 28|50.2 / 54|72 / 72|
|9개|6 / 6|16.5 / 18|30 / 34|59.2 / 62|72 / 72|

P1~P3의 지연을 감시한다. 페이지가 길거나 실패가 잦으면 더 지연될 수 있다. 사람인 API 결과는 상세 본문이 없을 수 있다. API 조회 시간과 웹 상세 확인 시간을 구분한다. 키워드 성과는 처리한 첫 검색어에 귀속되므로 같은 공고를 찾은 모든 검색어의 성과를 측정하지는 않는다.

V3의 기본 LLM 호출은 하루 0회다. 선택 기능을 켜면 이전 로컬 표본에서 27/97건이 검토 후보였다. 유사 구성의 새 공고가 하루 100건이면 캐시 전 약 28회다. 제목과 업무 문장에서 최대 세 문장만 고르는 구조이며 원문 불일치나 오류 시 규칙 결과를 유지한다. 캐시는 로컬 .runtime에 있으므로 배포 교체 시 소실될 수 있다.

## 분류 어휘

검색 요청에는 search_keywords.yaml과 기존 소스 검색어, 회사별 fallback_queries만 사용한다. 아래 목록은 V3 분류·후보 판별에 쓰는 어휘 전체이며 일부 기존 용어도 포함한다. 직무별 점수는 career_scoring.yaml에 있다.

### Content Investment

콘텐츠투자, 콘텐츠 투자, 문화콘텐츠, 문화산업, 문화계정, 문화펀드, 콘텐츠펀드, 영화투자, 영상투자, 투자배급, 투자제작, 프로젝트 투자, 프로젝트펀드, IP 투자, 콘텐츠 금융, 문화산업전문회사, 모태펀드 문화계정, 투자심사, 투자검토, 투자본부, 투자사업부, 투자운용

### Content Industry

콘텐츠, 컨텐츠, 엔터테인먼트, 엔터, 드라마, 영화, 영상콘텐츠, 방송콘텐츠, 제작사, 배급사, 스튜디오, 웹툰, 웹소설, 원천IP, 스토리IP, IP사업, IP비즈니스, 라이선싱, 라이센싱, 라이선스, 라이센스, 판권, 해외판권, 저작권, 콘텐츠 수급, 콘텐츠 구매, 콘텐츠 유통, 콘텐츠 소싱, 편성, 공동제작, 해외배급, 글로벌 유통, 음원 유통, 아티스트 IP, 팬덤 플랫폼, OTT, Content Acquisition, Content Distribution, Content Licensing, Business Affairs

### Business & Strategy

경영기획, 사업기획, 전략기획, 경영전략, 사업전략, 신사업, 사업개발, 사업성 분석, 사업관리, 전략투자, 시장조사, 산업분석, 수익성 분석, 손익관리, 글로벌사업, 해외사업, 글로벌 파트너십, Corporate Development, Corporate Strategy, Business Development, Business Planning, Strategic Investment, FP&A

### Finance

VC, PE, CVC, PEF, IB, M&A, ECM, DCM, IPO, 벤처캐피탈, 벤처투자, 창업투자, 창투사, 신기술금융, 신기술사업금융, 신기사, 투자조합, 사모투자, 바이아웃, 그로스캐피탈, 메자닌, 구조화금융, 기업분석, 산업분석, 주식리서치, 투자분석, 운용역, 펀드운용, 기업가치평가, 재무자문, 인수합병, 재무실사, 출자사업, 세컨더리, Private Equity, Venture Capital, Growth Equity, Private Credit, Investment Analyst, Equity Research, Transaction Services, Deal Advisory, Valuation, FDD, FAS

### European Advantage

프랑스, 프랑스어, 불어, 유럽, 유럽사업, 프랑스 시장, 유럽 시장, France, French, Europe, European, EMEA

## 회사별 확인 상태

기존 content_watchlist.yaml 등록사는 유지한다. 새 후보 47개 중 36개는 공개 자료를 근거로 사람인 보조 검색에 등록했고 11개는 pending이다. pending은 검색어로만 사용하며 기업 속성에 점수를 주지 않는다. 상호 변경 등 일부 근거만 확인한 경우도 pending으로 표시했다. 링크는 기업·공시·채용 근거이며 전용 수집기 동작 검증을 뜻하지 않는다.

|후보|상태|확인한 유형|참조|채용 표면|
|---|---|---|---|---|
|미시간벤처캐피탈|fallback|VC|[확인 자료](https://michiganvc.net/)|미확인|
|캐피탈원|pending|보류|미확인|미확인|
|쏠레어파트너스|pending|보류|미확인|미확인|
|컴퍼니케이파트너스|fallback|VC|[확인 자료](https://kind.krx.co.kr/external/2026/03/20/001246/20260320004596/11011.htm)|미확인|
|SV인베스트먼트|fallback|VC|[확인 자료](https://kind.krx.co.kr/common/companysummary.do?method=searchCompanySummary&strIsurCd=28908)|미확인|
|한국투자파트너스|fallback|VC|[확인 자료](https://partners.koreainvestment.com/about)|미확인|
|대성창업투자|fallback|VC|[확인 자료](https://kind.krx.co.kr/external/2026/03/20/000910/20260320003533/11011.htm)|미확인|
|CJ인베스트먼트|pending|보류|미확인|미확인|
|카카오벤처스|fallback|VC|[확인 자료](https://www.kakaoventures.co.kr/)|미확인|
|스마일게이트인베스트먼트|fallback|VC|[확인 자료](https://www.smilegateinvestment.com/ko/company.html)|미확인|
|GC파트너스|pending|보류|미확인|미확인|
|우리벤처파트너스|fallback|VC|[확인 자료](https://www.ktbnetwork.com/home/en/main/main.do)|미확인|
|MOst267|fallback|Studio|[확인 자료](https://www.most267.co.kr/)|미확인|
|영화사 집|pending|보류|미확인|미확인|
|바른손이앤에이|fallback|Film|[확인 자료](https://www.barunsonena.com/contents/27)|미확인|
|에이스토리|fallback|Studio|[확인 자료](https://kind.krx.co.kr/external/2025/08/14/002283/20250814006959/11012.htm)|미확인|
|아티스트스튜디오|pending|보류|[확인 자료](https://kind.krx.co.kr/external/2024/11/18/000537/20241118001333/70765.htm)|미확인|
|팬엔터테인먼트|fallback|Studio|[확인 자료](https://www.thepan.co.kr/about/recruit.php)|[확인 자료](https://www.thepan.co.kr/about/recruit.php)|
|삼화네트웍스|fallback|Studio|[확인 자료](https://www.shnetworks.co.kr/)|미확인|
|키이스트|pending|보류|[확인 자료](https://kind.krx.co.kr/external/2026/03/16/002037/20260316005885/11011.htm)|미확인|
|플러스엠 엔터테인먼트|fallback|Film Distributor|[확인 자료](https://kind.krx.co.kr/external/2026/03/18/002167/20260318010097/11011.htm)|미확인|
|메가박스중앙|pending|보류|미확인|미확인|
|CJ CGV|fallback|Cinema|[확인 자료](https://kind.krx.co.kr/external/2026/03/18/001530/20260318007085/11011.htm)|미확인|
|넥스트엔터테인먼트월드|fallback|Film Distributor|[확인 자료](https://kind.krx.co.kr/external/2026/05/15/000680/20260515001433/11013.htm)|미확인|
|스튜디오앤뉴|pending|보류|미확인|미확인|
|키다리스튜디오|fallback|IP|[확인 자료](https://kind.krx.co.kr/external/2026/05/15/001096/20260515002363/11013.htm)|미확인|
|레진엔터테인먼트|fallback|IP|[확인 자료](https://about.lezhin.com/ko)|미확인|
|디앤씨미디어|fallback|IP|[확인 자료](https://www.dncmedia.co.kr/39)|[확인 자료](https://www.dncmedia.co.kr/39)|
|미스터블루|fallback|IP|[확인 자료](https://kind.krx.co.kr/external/2026/03/04/000684/20260304001577/00591.htm)|미확인|
|대원미디어|fallback|IP|[확인 자료](https://daewonmedia.com/daewon-media/employment)|[확인 자료](https://daewonmedia.com/daewon-media/employment)|
|재담미디어|fallback|IP|[확인 자료](https://www.jaedam.com/career)|[확인 자료](https://www.jaedam.com/career)|
|투유드림|fallback|IP|[확인 자료](https://www.toyoudream.com/recruit/job)|[확인 자료](https://www.toyoudream.com/recruit/job)|
|크래프톤|fallback|Gaming|[확인 자료](https://kind.krx.co.kr/external/2026/05/15/002917/20260515006658/11011.htm)|미확인|
|위버스컴퍼니|pending|보류|미확인|미확인|
|디어유|fallback|Platform|[확인 자료](https://kind.krx.co.kr/listinvstg/listinvstgcom.do?bizProcNo=20210121000131&method=searchListInvstgCorpDetail)|미확인|
|한앤컴퍼니|pending|보류|미확인|미확인|
|미래에셋증권|fallback|Securities|[확인 자료](https://career.miraeasset.com/job)|[확인 자료](https://career.miraeasset.com/job)|
|삼일회계법인|fallback|Advisory|[확인 자료](https://www.pwc.com/kr/ko/career/experienced/r251016.html)|미확인|
|삼정회계법인|fallback|Advisory|[확인 자료](https://kpmg.com/kr/ko/careers.html)|[확인 자료](https://kpmg.com/kr/ko/careers.html)|
|한영회계법인|fallback|Advisory|[확인 자료](https://www.ey.com/ko_kr/newsroom/2025/09/ey-korea-news-release-2025-09-18)|미확인|
|안진회계법인|fallback|Advisory|[확인 자료](https://www.deloitte.com/kr/ko/offices/korea-offices/deloitte-anjin-offices-seoul.html)|미확인|
|삼성자산운용|fallback|Asset Manager|[확인 자료](https://www.samsungcareers.com/subsid/detail/EF0)|[확인 자료](https://www.samsungcareers.com/subsid/detail/EF0)|
|한국신용평가|fallback|Rating|[확인 자료](https://www.kisrating.com/aboutUs/recruit_model.do)|[확인 자료](https://www.kisrating.com/aboutUs/recruit_model.do)|
|한국벤처투자|fallback|LP|[확인 자료](https://www.kvic.or.kr/kvic-notice/recruitment-notice)|[확인 자료](https://www.kvic.or.kr/kvic-notice/recruitment-notice)|
|한국성장금융투자운용|fallback|LP|[확인 자료](https://www.kgrowth.or.kr/notice_view.asp?idx=995&page=1&str_type=4&tab=1)|[확인 자료](https://www.kgrowth.or.kr/notice_view.asp?idx=995&page=1&str_type=4&tab=1)|
|한국산업은행|fallback|Policy Bank|[확인 자료](https://recruit.kdb.co.kr/RCBIBI00N00.act)|[확인 자료](https://recruit.kdb.co.kr/RCBIBI00N00.act)|
|한국수출입은행|fallback|Policy Bank|[확인 자료](https://recruit.koreaexim.go.kr/index)|[확인 자료](https://recruit.koreaexim.go.kr/index)|
