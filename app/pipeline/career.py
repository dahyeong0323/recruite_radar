"""Only role evidence can raise career fit. Eligibility is assessed separately."""

import re
from collections import defaultdict

from app.pipeline.candidates import company, config, has, matches, token
from app.pipeline.content import classify_content
from app.pipeline.discovery import classify_consumer, inferred_category
from app.pipeline.eligibility import evaluate
from app.utils.text import clean_text

VERSION = "3.0"
HEADERS = {
    "preferred": "우대사항|우대조건|우대요건|preferred qualifications|preferred",
    "required": "필수요건|필수자격|자격요건|지원자격|지원요건|requirements|qualifications",
    "work": "담당업무|주요업무|수행업무|직무내용|하는일|responsibilities|job description",
    "rank": "모집직급|모집분야|모집부문|채용분야|채용직급|경력사항",
    "terms": "근무형태|근무조건|근무기간|고용형태|채용형태|근무지",
    "intro": "회사소개|기업소개|회사개요|about us|조직소개|팀소개",
    "apply": "지원방법|접수방법|전형절차|채용절차|기타사항|유의사항|복리후생",
}


def sections(item):
    out = defaultdict(list)
    current = "unknown"
    for line in clean_text(item.body_text).splitlines():
        if line == item.title_raw:
            continue
        stripped = line.lstrip(" -•■▪#[]○▶")
        for key, labels in HEADERS.items():
            if has(r"^(?:" + labels + r")(?=[\s:：\]]|$)", stripped) or any(
                stripped.replace(" ", "").startswith(x)
                for x in labels.split("|")
                if not x.isascii()
            ):
                current = key
                break
        clauses = re.split(r"[,;，]|(?<=필수)\s+(?=\S)|(?<=우대)\s+(?=\S)", line) if current not in ("work", "intro", "apply") else [line]
        for clause in clauses:
            clause = clause.strip()
            if not clause:
                continue
            kind = current
            if current not in ("intro", "apply"):
                if has("필수|required|mandatory", clause):
                    kind = "required"
                elif has("우대|preferred", clause):
                    kind = "preferred"
            out[kind].append(clause)
    if (
        item.raw_metadata.get("duties_text")
        and item.raw_metadata["duties_text"] != item.body_text
        and not out["work"]
    ):
        out["work"] = [
            x
            for x in clean_text(str(item.raw_metadata["duties_text"])).splitlines()
            if x in out["unknown"]
        ]
    return out


def role_text(title, employer):
    """Strip only a known employer or an explicit company label."""
    if employer:
        title = re.sub(r"^\s*\[?"+re.escape(employer)+r"\]?\s*", "", title, flags=re.I)
    return re.sub(r"^\s*\[[^\]]*(?:자산운용|증권|인베스트먼트|캐피탈|은행|파트너스)\]\s*", "", title)


def roles(text, finance):
    dense = re.sub(r"\s+", "", text.casefold())
    if has(
        "regulatory affairs|process engineer|video conference|ip network|네트워크 ip|투자상품.*영업|글로벌 고객센터",
        text,
    ):
        return []
    codes = {"Deal Advisory": "ib|ecm|dcm|ipo|fdd", "Research": "fas", "FP&A": "ir"}
    if finance or has("증권|주식리서치", text):
        codes["Research"] += "|ra"
    return [
        row
        for row in config("career_scoring")["roles"]
        if (has(row[3], dense) or row[0] in codes and token(codes[row[0]], text))
        and not (
            row[0] == "Asset Management"
            and has("리서치|산업조사|시장조사|콘텐츠제작", dense)
        )
        and (
            row[0] != "Research"
            or finance
            or has("증권|equityresearch|valuation|기업분석|주식리서치", dense)
        )
    ]


def classify_v3(item):
    from app.pipeline.classify import rule_based_classify

    sec = sections(item)
    title = item.title_raw
    work = [
        x
        for x in sec["work"]
        if x.strip("[]:•- ") and x.replace(" ", "").strip("[]:•-")
        not in [*HEADERS["work"].split("|"), "주요업무책임"]
    ]
    context = " ".join([title, *work])
    employer = company(item.company_raw)
    inferred = inferred_category(item)
    category = inferred or ("Unknown" if item.raw_metadata.get("fr_eu_only") else "Finance")
    tags = set(employer.get("industry_tags", []))
    if inferred and not item.raw_metadata.get("industry_unknown"):
        tags.add(category)
    if matches("Content Industry", context) or has(
        "문화펀드|투자배급|문화계정|콘텐츠펀드|영화투자|ip ?투자", context
    ):
        tags.add("Content")
    sector = next(
        (
            k
            for k, p in [
                ("CVC", "cvc"),
                ("VC", "vc|venture capital"),
                ("PE", "pe|pef|private equity|growth equity"),
            ]
            if token(p, context)
        ),
        None,
    )
    if has("벤처캐피탈|벤처투자|창업투자|사모투자", context):
        sector = "PE" if "사모투자" in context else "VC"
    if not sector and employer.get("employer_type") == "VC":
        sector = "VC"
    if (
        sector
        or has("증권|투자심사|문화펀드|투자본부|문화계정", context)
        or token("ib|fas|fdd", context)
    ):
        tags.add("Finance")
    content = "Content" in tags
    finance = "Finance" in tags
    if content and not finance and category == "Finance":
        category = "Content"
    base = (
        classify_content(item)
        if category == "Content"
        else rule_based_classify(item)
        if category == "Finance"
        else classify_consumer(item, category)
    )
    cfg = config("career_scoring")
    conditions = evaluate(item, sec)
    found = [(row, x) for x in work for row in roles(x, finance)]
    if sector and has(r"deal sourcing|due diligence|financial model(?:l)?ing|기업가치평가|투자실사", context + " " + " ".join(sec["unknown"])):
        investment = next(row for row in cfg["roles"] if row[0] == "Investment")
        found.append((investment, next((x for x in work + sec["unknown"] if has(
            r"deal sourcing|due diligence|financial model(?:l)?ing|기업가치평가|투자실사", x)), title)))
    found.sort(key=lambda pair: (-pair[0][1], pair[0][0], pair[1]))
    title_roles = roles(role_text(title, item.company_raw), finance)
    if not work and has("마케팅인력|마케팅본부|마케팅부문|마케팅팀|펀드회계|준법감시|운용지원", title):
        title_roles = [row for row in title_roles if row[0] not in {"Investment","Asset Management"}]
    found.extend((row,title) for row in title_roles)
    sales = [x for x in work if has(r"영업\s*(?:업무|활동|담당|실행)|세일즈\s*(?:업무|담당)|sales execution", x)]
    if has("영업|세일즈|sales", title) and len(sales) >= 2 and len(sales) >= len(work[:3]) / 2:
        # An explicit sales title and repeated execution duties outrank incidental planning.
        sales_role = next(row for row in cfg["roles"] if row[0] == "Global Sales")
        found.insert(0, (sales_role, sales[0]))
    if found and found[0][0][0] == "Market Research":
        found.sort(key=lambda pair: pair[0][0] == "Market Research")
    reasons = []
    if found:
        (function, score, track, _), line = found[0]
        reasons.append(line[:240])
    else:
        function, score, track = "Other", cfg["special"]["Other"], "T6"
    invest = function in {
        "Investment",
        "Investment & Distribution",
        "Strategic Investment",
    }
    if function == "Investment" and content:
        score, track = cfg["special"]["Content Investment"], "T1"
    if function == "Deal Advisory" and content and "m&a" in context.lower():
        function, score, track = (
            "Strategic Investment",
            next(r[1] for r in cfg["roles"] if r[0] == "Strategic Investment"),
            "T1",
        )
        invest = True
    if (
        not content
        and function == "Asset Management"
        and has("대체투자|private credit", context)
    ):
        track = "T2"
    if not content and (track == "T3" or function == "Strategic Investment"):
        track = "T5"
        if function == "Business Development":
            score = cfg["adjacent_business_score"]
    tracks = [track]
    if sector and invest and "T2" not in tracks:
        tracks.append("T2")
    if "Gaming / Consumer Internet" in tags and track == "T3":
        tracks = ["T5"]
    if (
        function in {"Planning", "Business Development", "Content Strategy"}
        and content
        and "T3" not in tracks
        and "Gaming / Consumer Internet" not in tags
    ):
        tracks.append("T3")
    negatives = conditions["negative_reasons"]
    if function == "Global Sales" and sales:
        negatives.append("영업 실행 중심")
    bonus = 0
    for expr, weight in cfg["bonuses"].items():
        match = next((x for x in work if has(expr, re.sub(r"\s+", "", x))), None)
        if match:
            bonus += weight
            (reasons if weight > 0 else negatives).append(match[:180])
    europe = next(
        (
            x
            for x in [*work, *conditions["language_requirements"]]
            if matches("European Advantage", x)
        ),
        None,
    )
    if europe:
        reasons.append(europe[:180])
        bonus += cfg["europe"]
    profile = config("career_profile")
    factor = (
        1
        if category in profile["industries"]
        else cfg["industry_weights"].get(category, 1)
    )
    if "해외 근무지" in conditions["application_checks"]:
        negatives.append("한국 외 근무지")
        bonus -= cfg["foreign_location_penalty"]
    score = max(0, min(100, round(score * factor) + min(10, bonus)))
    priority = next(
        key for key, threshold in cfg["grades"].items() if score >= threshold
    )
    employer_type = (
        sector
        or employer.get("employer_type")
        or (
            "Film Distributor"
            if function == "Investment & Distribution"
            else "Securities"
            if "증권" in context
            else "Corporate"
            if content
            else None
        )
    )
    role = (
        "Investment"
        if invest
        else "Research"
        if function == "Research"
        else "Deal Execution"
        if function == "Deal Advisory"
        else "Marketing"
        if "Marketing" in function
        else "Sales"
        if function == "Global Sales"
        else "Other"
    )
    sub = {
        "IP Licensing": "IP Business",
        "Acquisition": "Content Acquisition / Sourcing",
        "Planning": "Corporate Strategy",
        "Content Strategy": "Content Strategy",
        "Business Development": "Business Development",
    }.get(function)
    return base.model_copy(
        update=dict(
            **conditions,
            classification_version=VERSION,
            category=category,
            content_subcategory=(
                "Investment / Corporate Development"
                if invest
                else sub or base.content_subcategory
            )
            if content
            else None,
            sector=sector
            or (
                "IB"
                if function == "Deal Advisory"
                else "Research"
                if role == "Research"
                else "Unknown"
            ),
            role_family=role,
            front_office=invest or role == "Deal Execution",
            employer_type=employer_type,
            career_tracks=tracks,
            industry_tags=sorted(tags),
            primary_function=function,
            secondary_functions=list(
                dict.fromkeys(r[0] for r, x in found if r[0] != function)
            ),
            investment_exposure=invest,
            content_exposure=content,
            priority=priority,
            job_fit_score=score,
            career_fit_score=score,
            relevance_score=score,
            duty_lines=work[:3],
            evidence_lines=list(dict.fromkeys(reasons)),
            match_reasons=[f"{track} · {function}", *reasons][:6],
            reasoning_short=[f"{track} · {function}", *reasons][:6],
        )
    )
