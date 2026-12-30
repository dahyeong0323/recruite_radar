# Korea Finance & Content Recruiting Radar

### Career fit and application checks (2026-10-28)

Content, Beauty / Consumer and Gaming / Consumer Internet priorities now use career
fit independently of student eligibility, duration and Summer Fit. `job_fit_score`
(also exposed as `relevance_score` for existing clients) uses high/medium/low role
weights 80/55/10, plus 10 for internships/assistants and 10 for Europe-related duties.
A requires 80, B requires 55. Unconfirmed qualifications and long or non-summer
placements do not suppress A. Explicit student ineligibility and closed postings
remain Archive, while their career-fit score is retained. Finance scoring is unchanged.

`application_status`, `application_checks`, `actionability_score` and `summer_fit`
describe eligibility and timing independently in Markdown, index and Telegram.
Influencer marketers map to Marketing; international/B2B sales map to Sales.

Run `radar reevaluate-fit --project-root /app` to preview existing canonical notes.
Use `--apply` for backup-first updates under the operation lock; `--notify` also
dispatches eligible A alerts through the existing durable outbox. Original IDs,
source evidence, user notes/status/history and delivery state are preserved.
Re-running an unchanged reassessment makes no further note changes.

Dependencies are locked in `uv.lock`. CI runs the full test suite, byte-compilation,
and a production Docker build for every push and pull request.

An Obsidian-canonical recruiting intelligence service for Korean finance and content-industry opportunities. Collectors normalize source facts, conservative dedupe joins only strong matches, deterministic rules remain available when OpenAI classification fails, and generated Markdown is committed to a dedicated Vault checkout.

## Canonical data model

`Career/Recruiting_Radar/Jobs/**/*.md` is canonical. `_System/index.json` and dashboards are rebuildable projections; malformed notes are skipped and listed in `_System/index_errors.json`. No database is required.

## Safe local setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
Copy-Item .env.example .env
python -m app.cli bootstrap-vault
python -m pytest --basetemp=.pytest-tmp/test
```

`DRY_RUN=true` is the default. It writes only to `.runtime/dry-run-vault`, does not send Telegram, and never mutates production Git.

## Production Vault checkout

Production is explicit: set `DRY_RUN=false`, a writable absolute `VAULT_ROOT`, `VAULT_GIT_URL`, and `VAULT_BRANCH`. On startup the service:

1. clones the configured branch when `VAULT_ROOT` is empty;
2. otherwise validates the Git worktree, repairs `origin` when configured, fetches, checks out the branch, and pulls with rebase;
3. fails closed before the scheduler starts if checkout or readiness fails.

For private repositories, prefer a repository-scoped write-enabled SSH deploy key via `SSH_DEPLOY_KEY` and an SSH `VAULT_GIT_URL`. A fine-grained `GITHUB_TOKEN` limited to the Vault repository is also supported for HTTPS. Authentication is passed through process environment config; never embed credentials in `VAULT_GIT_URL`. Automation commits use `git commit --only` scoped to `VAULT_RELATIVE_PATH`, so unrelated staged files are not included. A dedicated server-side clone is still strongly recommended.

Collection operations also use a cross-process file lock keyed by `VAULT_ROOT`. This prevents the HTTP scheduler and an operator CLI command in the same container from mutating the checkout concurrently; a second operation fails safely instead of corrupting Git state.

Run exactly one Railway replica while the built-in scheduler is enabled. The file lock coordinates processes that share one filesystem, but separate replicas do not share that lock or checkout. An external scheduler may invoke the CLI commands with `SCHEDULER_ENABLED=false` when horizontal web replicas are required.

Railway example:

```env
DRY_RUN=false
VAULT_ROOT=/data/obsidian
VAULT_RELATIVE_PATH=Career/Recruiting_Radar
VAULT_GIT_URL=https://github.com/OWNER/VAULT.git
VAULT_BRANCH=master
GITHUB_TOKEN=secret-value
TZ=Asia/Seoul
SCHEDULER_ENABLED=true
```

Mount persistent storage at `/data`. The app listens on Railway's `PORT` and does not require a manually configured port.

## Collectors and Saramin quota

KVCA, VCS, KOFIA, and Saramin remain isolated sources. Known IDs are source-scoped. Saramin publication and update watermarks run as separate query streams and union by job ID. Page indices begin at zero, publication sorting uses `pd`, update sorting uses `ud`, and usage is reserved atomically in `_System/api_usage.json` immediately before each attempt.

`SARAMIN_DAILY_LIMIT` defaults to 470. `SARAMIN_KEYWORDS_PER_RUN` defaults to 8 and rotates the keyword window between runs. Each keyword and publication/update stream has its own watermark and resumable page cursor. A capped or partial query keeps its original watermark, resumes at the next page, and records a degraded run.

Canonical notes carry a parser version. The nightly active refresh automatically includes notes written by an older parser, incomplete detail fallbacks, and pending classifications. This repairs affected existing records after a parser rollout instead of leaving them permanently hidden behind the known-ID cache.

`ENABLED_SOURCES` defaults to `kvca,vcs,kofia,saramin`, preserving the existing finance deployment. Add `company` to activate official content-company collectors. Disable a source explicitly when its production credential is unavailable; for example, use `kvca,vcs,kofia,company` until a Saramin key is provisioned. Readiness fails closed when Saramin is enabled without `SARAMIN_ACCESS_KEY`.

## Content radar

`config/content_watchlist.yaml` is the runtime source of truth for content companies, aliases, official URLs, collector adapters, and fallback status. The first release provides official collectors for NAVER WEBTOON, Kakao Entertainment, SM Entertainment, HYBE, JYP Entertainment, MUNPIA, and Wavve. Other watchlist companies use Saramin fallback queries and are explicitly marked `fallback` rather than represented as official collectors.

Content postings share the canonical Markdown database and are separated with `category: Content`. They retain lower-priority and currently ineligible internships for historical analysis. Deterministic classification records content subcategory, student eligibility evidence, graduation requirements, normalized internship duration, and `summer_fit` (`HIGH`, `POSSIBLE`, `LOW`, `INELIGIBLE`, or `UNKNOWN`). Finance scoring remains unchanged.

Safe commands:

```bash
ENABLED_SOURCES=kvca,vcs,kofia,saramin,company python -m app.cli collect-all
python -m app.cli collect --source company
python -m app.cli preview-content
```

`preview-content` fetches official postings and prints Telegram-formatted previews without writing jobs or sending messages.

## Broad discovery: Linkareer and JobKorea

`linkareer` and `jobkorea` are independently selectable sources. Neither is added to the default `ENABLED_SOURCES`, so existing deployments keep their current behavior. The rotating search terms live in `config/discovery_keywords.yaml` and cover Finance, Content, Beauty / Consumer, and Gaming / Consumer Internet. New categories use deterministic scoring; Finance and Content retain their existing scoring paths. Canonical notes keep every discovery URL and source ID, while confirmed official facts take precedence during a merge.

Linkareer reads the public search page's Next/Apollo data and fetches detail pages only for unseen, relevant junior listings. JobKorea parses the public job list and its JSON-LD detail pages, with its POST-backed pager. Both check `robots.txt` on each run, limit pages and detail requests, delay requests, and record blocked or structurally changed responses in source health. The discovery cursor and per-keyword watermarks are stored under `_System/discovery_state.json` in the selected Vault; failed runs retain the cursor.

JobKorea's service terms restrict copying information obtained through the service without prior consent. For that reason `JOBKOREA_LICENSED_ACCESS=false` blocks automated requests by default; set it to `true` only after obtaining permission for this use. The collector is fixture-tested but should not be enabled on an unlicensed deployment. Linkareer also requires low-rate use and must not collect its restricted STEM section. Review both sites' current terms before changing collection volume.

For an isolated Linkareer trial, set `DRY_RUN=true`, `ENABLED_SOURCES=linkareer`, and a disposable `DRY_RUN_VAULT_ROOT`, then run `python -m app.cli collect --source linkareer`. The default is two keywords, two pages per keyword, at most eight detail requests, and a two-second delay between requests. Tune `LINKAREER_KEYWORDS_PER_RUN`, `JOBKOREA_KEYWORDS_PER_RUN`, `DISCOVERY_MAX_PAGES`, `DISCOVERY_MAX_DETAILS`, and `DISCOVERY_DELAY_SECONDS` conservatively. Beauty and gaming jobs appear in their own generated dashboard sections and views.

## Telegram

Outgoing delivery requires `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. Immediate A alerts use `_System/notification_outbox.json`: a durable `sending` reservation is pushed before delivery, explicit failures remain retryable even when a later collection returns no items, and delivered material fingerprints are not emitted again after restart. Daily B digest and deadline reminder receipts are also persisted; long digests are chunked without dropping entries.

For commands and callback buttons, set a random `TELEGRAM_WEBHOOK_SECRET` and register:

```text
https://YOUR_DOMAIN/telegram/webhook
```

Pass the same value to Telegram as `secret_token`. Never put tokens in a URL saved to Markdown or logs.

## Scheduling and commands

The built-in APScheduler is optional (`SCHEDULER_ENABLED=true`) and runs in `TZ`:

- collect all sources every two hours;
- refresh active jobs at 03:00;
- deadline reminders at 09:00;
- daily digest at 20:30.

The same business actions are independent CLI commands suitable for Cloud Run Jobs and Cloud Scheduler:

```bash
python -m app.cli collect-all
python -m app.cli refresh-active
python -m app.cli digest
python -m app.cli deadline
python -m app.cli collect --source kvca
python -m app.cli backfill --source kofia --from 2025-01-01
```

Set `SCHEDULER_ENABLED=false` when an external scheduler invokes these commands.

## Health endpoints

- `GET /livez`: process liveness only.
- `GET /readyz`: writable runtime and, in production, valid Vault checkout, state, and Git configuration. Returns 503 when unsafe.
- `GET /health`: detailed radar state, readiness reasons, source failures, and dry-run status.

Zero successful source runs, stale collection watermarks, malformed canonical notes, pending classifications, persisted Git/Telegram failures, or a stopped in-process scheduler are not reported as healthy. Refresh timestamps are tracked separately, so a successful refresh cannot mask a stalled collection job.

## Environment variables

| Variable | Purpose |
|---|---|
| `DRY_RUN` | Safe mode; production mutation requires explicit `false`. |
| `DRY_RUN_VAULT_ROOT` | Optional disposable Vault path for dry-run. |
| `VAULT_ROOT` | Writable production checkout path. |
| `VAULT_RELATIVE_PATH` | Managed path; default `Career/Recruiting_Radar`. |
| `VAULT_GIT_URL` | Credential-free canonical Vault remote URL. |
| `VAULT_BRANCH` | Canonical Vault branch. |
| `GITHUB_TOKEN` | Optional private HTTPS Git authentication secret. |
| `SSH_DEPLOY_KEY` | Preferred repository-scoped private SSH deploy key. |
| `TELEGRAM_BOT_TOKEN` | Telegram bot secret. |
| `TELEGRAM_CHAT_ID` | Authorized destination chat. |
| `TELEGRAM_WEBHOOK_SECRET` | Telegram webhook request verification secret. |
| `SARAMIN_ACCESS_KEY` | Saramin Open API credential. |
| `SARAMIN_DAILY_LIMIT` | Persistent daily safety ceiling; default 470. |
| `SARAMIN_KEYWORDS_PER_RUN` | Rotating keyword window size; default 8. |
| `SARAMIN_CONTENT_KEYWORDS_PER_RUN` | Additional rotating content-company fallback queries; default 3. Finance query capacity is preserved. |
| `ENABLED_SOURCES` | Comma-separated scheduled sources; add `company` or `linkareer` as needed. `jobkorea` requires licensed access. |
| `LINKAREER_KEYWORDS_PER_RUN`, `JOBKOREA_KEYWORDS_PER_RUN` | Rotating search terms per run; default 2 each. |
| `DISCOVERY_MAX_PAGES`, `DISCOVERY_MAX_DETAILS`, `DISCOVERY_DELAY_SECONDS` | Discovery request caps and inter-request delay; defaults 2, 8, and 2 seconds. |
| `JOBKOREA_LICENSED_ACCESS` | Fail-closed JobKorea collection gate; default `false`. |
| `OPENAI_API_KEY` | Optional Responses API key. |
| `OPENAI_MODEL_CLASSIFIER` | Optional classifier model; deterministic fallback remains enabled. |
| `TZ` | Application timezone; default `Asia/Seoul`. |
| `SCHEDULER_ENABLED` | Enable the in-process scheduler. |
| source URL variables | `KVCA_LIST_URL`, `VCS_LIST_URL`, `KOFIA_LIST_URL`, `SARAMIN_API_URL`. |

All third-party exceptions pass through central redaction before health notes, run logs, or returned diagnostics are written.

## Configuration ownership

`config/scoring.yaml` remains the finance scoring source. `config/content_scoring.yaml` and `config/content_watchlist.yaml` are loaded by the content runtime. `config/taxonomy.yaml` documents the vocabulary whose executable schema is canonical in `app/models.py`. Candidate preference and example watchlist files remain operator templates.

## Swiss Korea Event Radar

The Event domain lives in `app/events`, separately from Job models, scoring,
indexes and delivery fingerprints. Set `EVENT_RADAR_ENABLED=true` to register
its scheduler and Telegram routes; the default is false. Existing Job source
settings and schedules continue to apply independently. Event times and digest
use `Europe/Zurich`, including daylight saving time.

Canonical notes are under `Career/Recruiting_Radar/Events/<discovery-year>/`.
Event dates changing do not move the note or change its ID. Facts, source
observations, field provenance, before/after changes, user status and notification
intents are stored in Markdown frontmatter. Edit personal content outside the
`event:auto` markers; automatic refresh preserves it. Event indexes and seven
views are rebuildable. Source state, discovery queues and outbox receipts under
`_System/Events` are durable operational data, not disposable projections.

`config/events/sources.yaml` owns URLs, parser type, source trust, polling cadence,
request caps, parser versions and validation status. Only verified sources with
public-read policy can be enabled. Currently enabled: Friends of Korea upcoming
events, the Bern embassy activities board, Geneva mission activities board and
Startupticker's calendar. Administrative notices are excluded. Retrospective
events and low scoring events remain stored. S-GE is disabled pending Load More
pagination validation; its real JSON-LD detail parser is tested. KOTRA's legacy
Zurich landing URL returned 404. Other IR and organizer sources remain explicitly
pending rather than being counted as working collectors.

Collectors support official HTML, JSON-LD Event, RSS/Atom discovery links and
explicit ICS VEVENT occurrences. ICS recurrence rules are retained as evidence;
the collector does not invent/expand recurrence dates. Add a source by configuring
an adapter and committing real list/detail/empty/pagination fixtures. Newly found
organizers do not automatically become trusted or broadly crawled sources.

Discovery collects outside the Vault lock and writes a local persistent spool
beside the production Vault volume. Applying a batch synchronizes Git and
rechecks identity under the existing operation lock. A failed Git push retains
the spool. Detail failures retain list facts plus a durable retry URL. Every scan
checks the head as well as a historical continuation, so older pages do not hide
new announcements. Robots rules, Crawl-Delay, bounded retries and redirect URL
validation apply to every public page request. Public search snippets are only
discovery signals; they cannot establish verified dates, participants or priority.

Search uses an optional Brave API key. Without it, official sources still run and
health reports `not_configured`. `EVENT_SEARCH_FREE_VERIFIED=true` and a positive
`EVENT_SEARCH_FREE_REMAINING` are required. Configure a zero paid-spend cap at the
provider before enabling it. The local ledger reserves requests durably before
network calls and enforces the smaller of the verified free allowance, 20/day
and 600/month. Usage reservations are not refunded on failure. No Event LLM calls
are made. Search-result descriptions are not retained as canonical Event text.

Event and registration states are separate. Date-only events finish on the next
local day. Cancellation/postponement requires source evidence; a disappeared
listing or HTTP failure is insufficient. Conservative cross-source matching uses
dates, city, organizer and title; uncertain matches stay separate and appear in
the dedupe review state. Official facts win, supplemental fields fill gaps and
conflicts remain visible. Reviewed duplicates can be merged with alias notes
preserving the original user's notes/status history.

Scoring weights are in `config/events/scoring.yaml`, organizations in
`organizers.yaml`, multilingual queries in `queries.yaml`, and Geneva-based
geographic preferences in `preferences.yaml`. A is 75+, B is 55+. An A alert also
requires verified Korea relevance and Swiss location. Invitation-only events can
be A; eligibility, price and participants are never assumed. Unknown access is
reported explicitly. Scores are retained after an event completes or cancels.

Telegram: `/events`, `/events_high`, `/events_geneva`, `/events_zurich`,
`/events_saved`, `/events_status`. Messages show dates, place, organizer,
participants, reasons, access, registration and scores. Buttons record interest,
registration and attendance; they do not register with an external organizer.
A and material changes are immediate, B is included in the 18:30 digest once per
meaningful version, and saved events have 7/1-day reminders. New alerts for past
events are suppressed. A 5-minute worker drains durable intents.

Delivery deliberately favors avoiding duplicates. Reserve in Git before sending;
store Telegram message IDs on success. Definite connection failures and rate
limits retry. Read/write timeout, ambiguous server failures or interrupted sending
become `delivery_unknown` and never automatically resend. Health exposes them;
an operator must explicitly request a retry. Telegram and Git cannot provide an
atomic exactly-once transaction, so this policy can leave an uncertain message
undelivered. Job delivery behavior is unchanged.

Useful commands (global `DRY_RUN=true` selects an isolated local Vault):

```powershell
$env:DRY_RUN='true'
$env:DRY_RUN_VAULT_ROOT='.runtime/event-verification'
python -m app.cli events collect --force
python -m app.cli events collect --source mission_geneva --force --backfill
python -m app.cli events refresh
python -m app.cli events preview
python -m app.cli events health
python -m app.cli events rebuild
python -m app.cli events migrate             # validation / dry-run report
python -m app.cli events migrate --apply     # exact backups before migration
python -m app.cli events merge --from-id evt-OLD --into-id evt-CANONICAL
python -m app.cli events resend --delivery-key 'evt-ID:update:FINGERPRINT'
```

`events ingest --fixture FILE --backfill` imports EventSourceItem JSON without
creating alert intents. Preview never sends Telegram. In production all mutation
commands use the same operation/Git locks as Job operations. Roll back by disabling
`EVENT_RADAR_ENABLED`; preserve the Event notes and operational state.

Event health is added under `/health.events` without changing Job readiness.
Source age thresholds follow its configured cadence (2x degraded, 4x failed).
Monthly JSONL logs, malformed-note diagnostics, queue backlog and uncertain
deliveries are under `_System/Events`. CI runs the existing Job suite plus Event
fixture, lifecycle, dedupe, persistence, scheduler and delivery failure tests.

The first Event audit fixes preserve Friends of Korea occurrence IDs across
schedule edits (including legacy date-based IDs), and isolate detail refresh
state from list cursors/cadence. Notification generation and delivery both enforce
`preferences.yaml` countries; `adjacent_countries_enabled` additionally enables
`adjacent_countries` (defaults DE, FR, IT, AT, LI). Important updates to already
followed/notified events can still report a move outside the discovery region.
Cancelled/completed/postponed events cannot receive ordinary new, digest or
reminder messages, and old fingerprints cannot deliver stale reminders.

On startup the audit repair reprocesses saved MOFA bodies and Startupticker
schedule evidence once, with exact originals in `_System/Events/Audit_Backups/v1`.
It preserves IDs, user notes/status, historical verification timestamps and
notification intents; it does not claim a fresh network verification or create
repair alerts. Every corrected note records its before/after facts. Inspect the
plan with `python -m app.cli events repair`; apply explicitly with `--apply`.
The canonical `audit_repair_version` marker makes restart recovery idempotent.


### Swiss–Korea discovery coverage

`EVENT_COVERAGE_ENABLED=true` enables closed/open KOTRA business-list collection,
body-based announcement parsing, durable incomplete Event Watch records, and
`/events_watch`. Existing Job schedules and Event A/B weights are unchanged.
Coverage is reported separately under `/events_status` and `/health`; working
collectors do not imply that KRX/Samsung/media search coverage is available.

Brave searches run at 08:15, 14:15 and 20:15 Europe/Zurich with 2 core, 1 general
and 1 Watch slot per run (unused Watch slots rotate general queries). Configure
`BRAVE_SEARCH_API_KEY`, `EVENT_SEARCH_FREE_VERIFIED=true`, the current
`EVENT_SEARCH_FREE_MONTH=YYYY-MM`, and `EVENT_SEARCH_FREE_REMAINING` only after
checking the account's free allocation and permission to retain search results.
The remaining setting is the monthly Event Radar allocation, net of other users
of that key; the local ledger subtracts requests made by this radar. Caps are
20/day and 600/month. Every attempt is reserved in Git before calling the API.
No hidden API retries occur. Each result batch is staged before the next query;
a failed query remains due for retry. Monthly verification expires automatically.
A key is never requested in Telegram or stored in Markdown.

Search snippets are discovery evidence, never confirmed event facts. Public
original articles can create a Watch without an exact day, venue or registration
URL. A trusted original must explicitly connect a Korean subject, Swiss stop and
strategic business event before a first `[EVENT WATCH]` alert is allowed.
Official detail discovery is independent of list-parser validation. LinkedIn
robots prohibits general automated access: retain its search signal and verify
through permitted alternative originals; do not bypass login or robots.
Samsung corporate IR list/detail JSON is collected; it does not cover all client roadshows.
KRX dynamic details and Bizinfo list contracts remain
marked pending until collector fixtures and access checks pass, while their
registered domains/queries are usable for discovery where permitted.

Run `radar events migrate` for a migration preview; `--apply` backs up exact v1
notes before upgrading to schema v2. Migration preserves IDs, paths, user notes
and existing notification keys. Backfill with `radar events collect --backfill`
before enabling normal alerts. Keep `EVENT_COVERAGE_ENABLED=false` to disable
new collectors/search/Watch notifications; accumulated notes remain readable.

## Career V3 운영 안내

[검증 보고서와 20건 비교](V3_REPORT.md)에서 기존 점수와 재평가 결과, 회사별 근거, 일일 호출 추정을 확인할 수 있다.

Railway의 기존 Dockerfile, 실행 명령, Git과 Telegram 설정을 유지한다. V3는 CAREER_V3=true로 선택한다. 기본값 false는 기존 점수와 API 순환을 사용한다. 공통 필터와 명칭 정규화, 신입과 마감 판정 수정은 두 모드에 모두 적용된다. 기존 공고 재평가는 자동으로 실행되지 않는다. V3에서는 기존 OpenAI 키가 있어도 CAREER_LLM=true를 별도로 지정하지 않으면 규칙만 사용한다. dry-run에서는 검토 API를 호출하지 않는다.

### 격리 검증

기존 Vault의 복사본을 사용한다. DRY_RUN은 Git과 Telegram의 실제 발송을 차단하지만 로컬 파일 쓰기는 가능하다. 복사본 루트 아래 Career/Recruiting_Radar/Jobs가 있어야 한다. 아래는 PowerShell 예시다.

~~~powershell
$env:DRY_RUN='true'
$env:CAREER_V3='true'
$env:CAREER_LLM='false'
$env:DRY_RUN_VAULT_ROOT='.runtime/v3-preview'
python -m app.cli audit-coverage
python -m app.cli source-health
python -m app.cli audit-filters
python -m app.cli keyword-performance
python -m app.cli preview-ranking
python -m app.cli explain-job JOB_ID
python -m app.cli reevaluate-fit
~~~

검토 후 복사본에만 python -m app.cli reevaluate-fit --apply 를 실행하고 같은 명령에서 --apply를 빼서 changed가 0인지 확인한다. V3에서 --notify를 함께 쓰면 거부한다. 기존 사용자 기록과 수신 이력을 유지하며 재평가한 상태의 fingerprint를 별도로 보관한다. 이후 중요한 변경이 있으면 다시 알릴 수 있다. 기존 점수 체계로 저장한 공고가 V3로 처음 갱신될 때도 발송을 억제한다. 사람인 신규 키워드의 최초 14일 소급 검색은 게시 시각이 확인된 24시간 이전 기록을 무알림 저장한다. 게시일이 없으면 오래된 공고라고 단정하지 않는다.

### 설정과 운영

- 개인 설정은 Git에서 제외되는 config/career_profile.local.yaml에 저장한다. Railway에서는 CAREER_GRADUATION_MONTH로 졸업 예정 월을 지정한다. 값이 비어 있으면 졸업 시점 조건을 확인 대상으로 표시한다. availability는 시작일과 종료일의 쌍을 여러 개 넣는 목록이다. 예시는 [['YYYY-MM-DD','YYYY-MM-DD']]이며 기본값은 빈 목록이다. 확정된 근무일 전체가 한 구간 안에 들어갈 때 fits로 표기한다.
- config/career_scoring.yaml은 직무 기본점과 보정, 등급 경계를 관리한다. config/classification_terms.yaml은 분류와 후보 선별 어휘, config/search_keywords.yaml은 검색 예산과 주기를 관리한다. 회사 등록은 config/company_watchlist.yaml과 기존 공식 수집기용 config/content_watchlist.yaml에서 관리한다. 설정 변경 후 재시작한다.
- ENABLED_SOURCES는 기존 값을 보존한다. 기업 공식·링커리어·사람인을 쓰려면 company, linkareer, saramin이 포함되고 사람인 키가 있어야 한다. JobKorea는 별도 라이선스 없이 활성화하지 않는다. 공식 목록과 외부 검색은 기존 robots 검사 및 페이지 상한을 유지한다.
- 2시간마다 사람인 검색어 8+3개, 보조 검색은 소스별 기본 2개와 상세 8건이다. 사람인은 API 응답을 사용하며 별도 상세 페이지를 자동 크롤링하지 않는다. 소스별 수치와 최근 실행은 _System/career_metrics.json, 검색어별 진행과 사용량은 api_usage.json, 웹 검색 재개는 discovery_state.json에 저장한다. 중복률은 분류 처리 수 중 기존 ID 병합 수의 비율이다.
- S/A는 자격 미확인이어도 발송하며 확인 항목을 함께 보여준다. 명시적 제한, 마감, 관심 없음, 직무 무관은 제외한다. B는 digest 대상이다. /future는 지원할 수 없는 고적합 공고를 조회한다. 지원 완료와 직무 무관 버튼은 사용자 상태와 이력을 변경한다. 점수 가중치는 자동 변경하지 않는다.
- 배포 전 CI와 복사본 재평가를 마친 후 Railway에 같은 서비스로 배포한다. 실제 적용 시 스케줄러와 중복 작업을 멈추고 Vault의 기준 커밋을 기록한다. 운영 재평가가 필요할 때만 승인된 환경에서 V3와 --apply를 사용한다. DRY_RUN=false에서 적용하면 기존 CLI가 Git 동기화까지 수행한다. 상태·중복·S/A 근거를 검토한 뒤 기존 스케줄러를 재개한다.
- 롤백은 먼저 스케줄러를 멈추고 CAREER_V3=false, CAREER_LLM=false로 되돌린다. 기존 S/Mixed 기록은 플래그로 변환되지 않는다. 전체 코드 롤백 전 적용 커밋의 변경을 별도 checkout에서 되돌리거나 _System/Migration_Backups/career-v3의 최초 백업에서 분류 필드만 복구한다. 그 사이 새로 작성된 메모·이력·출처·발송 상태를 덮어쓰지 않는다. 신규 S/Mixed도 구버전 호환 여부를 확인하고 python -m app.cli rebuild-index로 뷰를 재생성한 뒤 이전 Railway 배포로 복귀한다.
