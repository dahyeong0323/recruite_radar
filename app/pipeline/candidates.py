"""Shared high-recall gates. A match never certifies junior eligibility."""

import os
import re
from functools import lru_cache

import yaml

from app.config_paths import config_directory
from app.utils.text import normalize_company


@lru_cache
def config(name):
    data = yaml.safe_load(
        (config_directory() / f"{name}.yaml").read_text(encoding="utf8")
    )
    if name == "career_profile":
        private = config_directory() / "career_profile.local.yaml"
        if private.exists():
            data.update(yaml.safe_load(private.read_text(encoding="utf8")))
        if os.getenv("CAREER_GRADUATION_MONTH"):
            data["graduation_month"] = os.environ["CAREER_GRADUATION_MONTH"]
    return data


def has(pattern, text):
    return bool(re.search(pattern, text, re.I))


def token(expr, text):
    return has(r"(?<![a-z0-9])(?:" + expr + r")(?![a-z0-9])", text)


@lru_cache(maxsize=2048)
def matches(group, text):
    for term in config("classification_terms")[group]:
        expr = re.escape(term).replace(r"\ ", r"\s*")
        if token(expr, text) if term.isascii() else has(expr, text):
            return True
    return False


@lru_cache
def companies():
    return {
        normalize_company(alias): row
        for row in config("company_watchlist")
        for alias in [row["canonical_name"], *row["aliases"]]
    }


def company(name):
    return companies().get(normalize_company(name)) or {}


def candidate(title, info=""):
    text = re.sub(
        r"인턴\s*(경험|경력)\s*(자\s*)?우대", "", title + " " + (info or ""), flags=re.I
    )
    if has(r"인재\s*풀|talent pool|오디션|audition|임원급|부장급", text):
        return False
    if has(
        r"인턴|신입|체험형|전환형|채용연계형|경력\s*(무관|불문|0\s*[~\-])", text
    ) or token("intern(ship)?|new graduate|graduate program|entry[ -]level", text):
        return True
    if has(
        r"시니어|senior|assistant (manager|engineer)|경력직|경력\s*[1-9]\d*\s*년(?!\s*(?:이상\s*)?우대)|[1-9]\d*년 이상 필수",
        text,
    ):
        return False
    return (
        has(r"주니어|사원급|조사역|연구원|어시스턴트|계약직|공채", text)
        or token("trainee|junior|assistant|analyst|associate|ra", text)
        or matches("Business & Strategy", title)
        or matches("Finance", title)
        or matches("Content Investment",title)
        or has(
            "투자팀|투자실|운용팀|전략실|리서치|심사역|판권|라이[선센]싱|투자배급|콘텐츠 ?수급|ip ?사업",
            title,
        )
    )
