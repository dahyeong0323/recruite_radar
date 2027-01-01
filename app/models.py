from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


CURRENT_PARSER_VERSION = 3
SourceName = Literal["kvca", "vcs", "kofia", "saramin", "linkedin", "company", "linkareer", "jobkorea"]
Category = Literal["Finance", "Content", "Beauty / Consumer", "Gaming / Consumer Internet", "Unknown"]
SummerFit = Literal["HIGH", "POSSIBLE", "LOW", "INELIGIBLE", "UNKNOWN"]
ContentSubcategory = Literal[
    "Content Strategy", "Global Strategy / Global Business", "IP Business",
    "Business Development", "Corporate Strategy", "Content Acquisition / Sourcing",
    "Investment / Corporate Development", "Market Research / Insights",
    "Marketing Strategy", "Platform / Product Business", "Content Planning",
    "Production", "A&R / Artist", "Operations", "Design / Creative",
    "Engineering / Data", "HR / Corporate Support", "Other Content",
]
Sector = Literal[
    "VC",
    "CVC",
    "PE",
    "IB",
    "Alternative Investment",
    "Asset Management",
    "Research",
    "Corporate Finance",
    "Other Finance",
    "Irrelevant",
    "Unknown",
]
Seniority = Literal[
    "Intern",
    "Trainee",
    "Mixed",
    "New Graduate",
    "Junior",
    "Experienced",
    "Senior",
    "Unknown",
]
RoleFamily = Literal[
    "Investment",
    "Deal Execution",
    "Research",
    "Portfolio Management",
    "Fundraising / IR",
    "Fund Management",
    "Risk",
    "Compliance",
    "Operations",
    "Finance / Accounting",
    "Sales",
    "Marketing",
    "HR / Admin",
    "Technology",
    "Other",
]
Priority = Literal["S", "A", "B", "C", "Archive"]
UserStatus = Literal[
    "unreviewed",
    "interested",
    "will_apply",
    "applied",
    "interview",
    "waiting",
    "rejected",
    "offer",
    "unrelated",
    "ignored",
    "withdrawn",
]


class AttachmentRef(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    url: str | None = None
    media_type: str | None = None
    source_id: str | None = None


class SourceItem(BaseModel):
    """The only object a collector may return to the pipeline."""

    model_config = ConfigDict(extra="forbid")

    source: SourceName
    source_id: str
    source_url: str
    company_raw: str | None = None
    title_raw: str
    posted_at: datetime | None = None
    deadline: datetime | None = None
    application_start: datetime | None = None
    start_date: date | None = None
    end_date: date | None = None
    active: bool | None = None
    body_text: str = ""
    attachments: list[AttachmentRef] = Field(default_factory=list)
    discovered_at: datetime
    raw_metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("source_id", "title_raw", "source_url")
    @classmethod
    def non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("source item identifiers and title/url cannot be empty")
        return value


class FrEuEvidence(BaseModel):
    kind: str
    section: str
    quote: str = Field(max_length=160)
    source_id: str


class FrEuAssessment(BaseModel):
    version: int = 1
    decision: Literal["match", "review", "reject", "off"]
    language: Literal["required", "preferred", "selectable", "none"]
    markets: list[str]
    work_location: str | None
    role_signals: list[str]
    eligibility: Literal["pass", "review", "reject"]
    reasons: list[str]
    evidence: list[FrEuEvidence]


class CareerFields(BaseModel):
    fr_eu: FrEuAssessment | None = None
    fr_eu_only: bool = False
    fr_eu_suppressed: bool = False
    classification_version: str | None = None
    industry_tags: list[str] = Field(default_factory=list)
    employer_type: str | None = None
    career_tracks: list[str] = Field(default_factory=list)
    primary_function: str | None = None
    secondary_functions: list[str] = Field(default_factory=list)
    investment_exposure: bool = False
    content_exposure: bool = False
    employment_type: str | None = None
    eligibility_status: str | None = None
    career_fit_score: int | None = Field(None, ge=0, le=100)
    application_score: int | None = Field(None, ge=0, le=100)
    match_reasons: list[str] = Field(default_factory=list)
    negative_reasons: list[str] = Field(default_factory=list)
    evidence_lines: list[str] = Field(default_factory=list)
    duty_lines: list[str] = Field(default_factory=list)
    leave_eligible: bool | None = None
    prospective_graduate: bool | None = None
    graduates_only: bool | None = None
    graduation_cutoff: str | None = None
    weekly_days: int | None = None
    recruitment_linked: bool | None = None
    language_requirements: list[str] = Field(default_factory=list)
    availability_fit: str = "unknown"
    career_location: str | None = None
    review_evidence: list[str] = Field(default_factory=list)


class ClassificationResult(CareerFields):
    model_config = ConfigDict(extra="forbid")

    category: Category = "Finance"
    content_subcategory: ContentSubcategory | None = None
    sector: Sector = "Unknown"
    subsector: str | None = None
    role_family: RoleFamily = "Other"
    seniority: Seniority = "Unknown"
    front_office: bool = False
    relevance_score: int = Field(default=0, ge=0, le=100)
    actionability_score: int = Field(default=0, ge=0, le=100)
    job_fit_score: int | None = Field(default=None, ge=0, le=100)
    application_status: Literal['eligible', 'needs_verification', 'ineligible'] | None = None
    application_checks: list[str] = Field(default_factory=list)
    priority: Priority = "Archive"
    student_eligible: bool | None = None
    student_eligibility: str | None = None
    graduation_requirement: str | None = None
    internship_duration: str | None = None
    duration_min_weeks: int | None = Field(default=None, ge=0)
    duration_max_weeks: int | None = Field(default=None, ge=0)
    summer_fit: SummerFit = "UNKNOWN"
    summer_fit_reason: str | None = None
    required_skills: list[str] = Field(default_factory=list)
    preferred_skills: list[str] = Field(default_factory=list)
    conversion_possible: bool | None = None
    experience_min: int | None = Field(default=None, ge=0)
    experience_max: int | None = Field(default=None, ge=0)
    classification_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reasoning_short: list[str] = Field(default_factory=list, max_length=8)
    status: Literal["classified", "classification_pending"] = "classified"


class SourceState(BaseModel):
    last_success_at: datetime | None = None
    last_refresh_at: datetime | None = None
    recent_ids: list[str] = Field(default_factory=list, max_length=500)
    newest_timestamp: datetime | None = None
    consecutive_failures: int = Field(default=0, ge=0)
    consecutive_refresh_failures: int = Field(default=0, ge=0)
    pages_scanned: int = Field(default=0, ge=0)
    postings_scanned: int = Field(default=0, ge=0)
    new_postings_found: int = Field(default=0, ge=0)
    detail_failures: int = Field(default=0, ge=0)
    structural_drift: bool = False
    blocked: bool = False


class IndexEntry(CareerFields):
    suppressed_fingerprint: str | None = None
    id: str
    file_path: str
    source_ids: dict[str, str | None] = Field(default_factory=dict)
    source_id_history: dict[str, list[str]] = Field(default_factory=dict)
    detail_complete: bool = True
    parser_version: int = CURRENT_PARSER_VERSION
    fingerprint: str
    material_fingerprint: str = ""
    company: str | None = None
    title: str
    category: Category = "Finance"
    content_subcategory: ContentSubcategory | None = None
    sector: str = "Unknown"
    role_family: str = "Other"
    front_office: bool = False
    department: str | None = None
    seniority: str = "Unknown"
    priority: str = "Archive"
    relevance_score: int = 0
    actionability_score: int = 0
    job_fit_score: int | None = None
    application_status: str | None = None
    application_checks: list[str] = Field(default_factory=list)
    status: str = "active"
    user_status: str = "unreviewed"
    deadline: date | None = None
    posted_at: date | None = None
    start_date: date | None = None
    end_date: date | None = None
    internship_duration: str | None = None
    student_eligible: bool | None = None
    graduation_requirement: str | None = None
    summer_fit: SummerFit = "UNKNOWN"
    updated_at: datetime | None = None
    source_urls: list[str] = Field(default_factory=list)
    application_urls: list[str] = Field(default_factory=list)
    classification_status: str = "classified"


class RunMetrics(BaseModel):
    fr_eu_counts: dict[str, int] = Field(default_factory=dict)
    keyword_results: dict[str, dict[str,int]] = Field(default_factory=dict)
    run_id: str
    started_at: datetime
    finished_at: datetime | None = None
    source: str | None = None
    list_items_seen: int = 0
    new_source_items: int = 0
    detail_fetches: int = 0
    pages_scanned: int = 0
    postings_scanned: int = 0
    detail_failures: int = 0
    canonical_jobs_created: int = 0
    canonical_jobs_updated: int = 0
    duplicates_merged: int = 0
    irrelevant_seen: int = 0
    classification_failures: int = 0
    telegram_sent: int = 0
    errors: list[str] = Field(default_factory=list)

    @property
    def durable_success(self) -> bool:
        return not self.errors
