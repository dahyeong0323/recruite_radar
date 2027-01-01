from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from app.config_paths import project_directory

SUPPORTED_SOURCES = ("kvca", "vcs", "kofia", "saramin")
ALL_SOURCES = (*SUPPORTED_SOURCES, "company", "linkareer", "jobkorea")


def _load_dotenv(project_root: Path) -> None:
    path = project_root / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _bool_env(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _enabled_sources_env() -> tuple[str, ...]:
    raw = os.getenv("ENABLED_SOURCES", ",".join(SUPPORTED_SOURCES))
    sources = tuple(dict.fromkeys(part.strip().lower() for part in raw.split(",") if part.strip()))
    invalid = sorted(set(sources) - set(ALL_SOURCES))
    if invalid:
        raise ValueError(f"Unsupported ENABLED_SOURCES: {', '.join(invalid)}")
    if not sources:
        raise ValueError("ENABLED_SOURCES must contain at least one source")
    return sources


@dataclass(frozen=True)
class Settings:
    project_root: Path
    vault_root: Path
    vault_relative_path: Path
    dry_run: bool
    branch: str
    git_url: str | None
    telegram_bot_token: str | None
    telegram_chat_id: str | None
    telegram_webhook_secret: str | None
    saramin_access_key: str | None
    openai_api_key: str | None
    openai_model_classifier: str | None
    timezone: str
    kvca_list_url: str
    vcs_list_url: str
    kofia_list_url: str
    saramin_api_url: str
    github_token: str | None = None
    ssh_deploy_key: str | None = None
    career_v3: bool = False
    fr_eu_mode: str = "off"
    career_llm: bool = False
    saramin_daily_limit: int = 470
    saramin_keywords_per_run: int = 8
    saramin_content_keywords_per_run: int = 3
    linkareer_keywords_per_run: int = 2
    jobkorea_keywords_per_run: int = 2
    discovery_max_pages: int = 2
    discovery_max_details: int = 8
    discovery_delay_seconds: float = 2.0
    jobkorea_licensed_access: bool = False
    scheduler_enabled: bool = True
    http_timeout_seconds: float = 15.0
    http_retries: int = 3
    max_domain_concurrency: int = 2
    enabled_sources: tuple[str, ...] = SUPPORTED_SOURCES
    event_radar_enabled: bool = False
    brave_search_api_key: str | None = None
    tavily_api_key: str | None = None
    event_search_provider: str = "brave"
    event_search_free_verified: bool = False
    event_search_free_remaining: int = 0
    event_coverage_enabled: bool = False
    event_search_free_month: str | None = None
    event_spool_path: Path | None = None

    def __post_init__(self):
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        if self.fr_eu_mode not in {"off", "shadow", "live"}:
            raise ValueError("FR_EU_MODE must be off, shadow or live")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("Invalid TZ") from error
        if self.fr_eu_mode != "off" and not self.career_v3:
            import logging
            logging.getLogger(__name__).warning("FR_EU_MODE disabled because CAREER_V3 is false")

    @property
    def fr_eu_enabled(self):
        return self.career_v3 and self.fr_eu_mode != "off"

    @property
    def secrets(self) -> tuple[str | None, ...]:
        return (
            self.telegram_bot_token,
            self.telegram_webhook_secret,
            self.saramin_access_key,
            self.openai_api_key,
            self.github_token,
            self.ssh_deploy_key,
            self.brave_search_api_key,
            self.tavily_api_key,
        )

    @property
    def radar_root(self) -> Path:
        return self.vault_root / self.vault_relative_path

    @property
    def index_path(self) -> Path:
        return self.radar_root / "_System" / "index.json"

    @property
    def state_path(self) -> Path:
        return self.radar_root / "_System" / "state.json"


def load_settings(project_root: Path | None = None) -> Settings:
    # The production image installs the package non-editably. Its module
    # directory is in site-packages, while configuration lives in /app.
    root = (project_root or project_directory()).resolve()
    _load_dotenv(root)
    dry_run = _bool_env("DRY_RUN", True)
    configured_vault = os.getenv("VAULT_ROOT")
    dry_run_vault = os.getenv("DRY_RUN_VAULT_ROOT")
    if dry_run:
        vault_root = Path(dry_run_vault) if dry_run_vault else root / ".runtime" / "dry-run-vault"
        vault_root = vault_root if vault_root.is_absolute() else (root / vault_root).resolve()
    elif configured_vault:
        vault_root = Path(configured_vault)
        if not vault_root.is_absolute():
            vault_root = (root / vault_root).resolve()
    else:
        vault_root = root.parent

    return Settings(
        project_root=root,
        vault_root=vault_root,
        vault_relative_path=Path(os.getenv("VAULT_RELATIVE_PATH", "Career/Recruiting_Radar")),
        dry_run=dry_run,
        branch=os.getenv("VAULT_BRANCH", "main"),
        git_url=os.getenv("VAULT_GIT_URL") or None,
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN") or None,
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID") or None,
        telegram_webhook_secret=os.getenv("TELEGRAM_WEBHOOK_SECRET") or None,
        saramin_access_key=os.getenv("SARAMIN_ACCESS_KEY") or None,
        openai_api_key=os.getenv("OPENAI_API_KEY") or None,
        openai_model_classifier=os.getenv("OPENAI_MODEL_CLASSIFIER") or None,
        timezone=os.getenv("TZ", "Asia/Seoul"),
        kvca_list_url=os.getenv(
            "KVCA_LIST_URL",
            "https://roadshow.kvca.or.kr/Program/user_board/list.html?a_cd=7&a_gb=board&a_item=0&key=&keyfield=&page={page}&sm=3_2",
        ),
        vcs_list_url=os.getenv(
            "VCS_LIST_URL", "https://www.vcs.go.kr/web/portal/recruitment/list?cp={page}&pageSize=10&sortOrder=REG_DDTM&sortDirection=DESC&tabCode=all&comNm="
        ),
        kofia_list_url=os.getenv(
            "KOFIA_LIST_URL",
            "https://www.kofia.or.kr/brd/m_96/list.do?company_cd=&company_nm=&itm_seq_1=0&itm_seq_2=0&multi_itm_seq=0&page={page}&srchFr=&srchTo=&srchTp=&srchWord=",
        ),
        saramin_api_url=os.getenv("SARAMIN_API_URL", "https://oapi.saramin.co.kr/job-search"),
        github_token=os.getenv("GITHUB_TOKEN") or None,
        ssh_deploy_key=os.getenv("SSH_DEPLOY_KEY") or None,
        career_v3=_bool_env("CAREER_V3", False),
        fr_eu_mode=os.getenv("FR_EU_MODE", "off").strip().lower(),
        career_llm=_bool_env("CAREER_LLM", False),
        saramin_daily_limit=int(os.getenv("SARAMIN_DAILY_LIMIT", "470")),
        saramin_keywords_per_run=int(os.getenv("SARAMIN_KEYWORDS_PER_RUN", "8")),
        saramin_content_keywords_per_run=int(os.getenv("SARAMIN_CONTENT_KEYWORDS_PER_RUN", "3")),
        linkareer_keywords_per_run=int(os.getenv("LINKAREER_KEYWORDS_PER_RUN", "2")),
        jobkorea_keywords_per_run=int(os.getenv("JOBKOREA_KEYWORDS_PER_RUN", "2")),
        discovery_max_pages=int(os.getenv("DISCOVERY_MAX_PAGES", "2")),
        discovery_max_details=int(os.getenv("DISCOVERY_MAX_DETAILS", "8")),
        discovery_delay_seconds=float(os.getenv("DISCOVERY_DELAY_SECONDS", "2")),
        jobkorea_licensed_access=_bool_env("JOBKOREA_LICENSED_ACCESS", False),
        scheduler_enabled=_bool_env("SCHEDULER_ENABLED", True),
        enabled_sources=_enabled_sources_env(),
        event_radar_enabled=_bool_env("EVENT_RADAR_ENABLED", False),
        brave_search_api_key=os.getenv("BRAVE_SEARCH_API_KEY") or None,
        tavily_api_key=os.getenv("TAVILY_API_KEY") or None,
        event_search_provider=os.getenv("EVENT_SEARCH_PROVIDER", "brave").lower(),
        event_search_free_verified=_bool_env("EVENT_SEARCH_FREE_VERIFIED", False),
        event_search_free_remaining=max(0, int(os.getenv("EVENT_SEARCH_FREE_REMAINING", "0"))),
        event_coverage_enabled=_bool_env("EVENT_COVERAGE_ENABLED", False),
        event_search_free_month=os.getenv("EVENT_SEARCH_FREE_MONTH") or None,
        event_spool_path=Path(os.environ["EVENT_SPOOL_PATH"]) if os.getenv("EVENT_SPOOL_PATH") else None,
    )
