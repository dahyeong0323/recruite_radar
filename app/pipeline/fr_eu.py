"""Source-only French-language screening. No search terms or generated summaries."""
import re

from app.models import FrEuAssessment, FrEuEvidence
from app.pipeline.candidates import config, has
from app.utils.text import normalize_company

FRENCH = r"프랑스어|불어|\bFrench\b|français|francais"
BUSINESS = r"사업|시장|마케팅|광고|전환|수익성|매출|세일즈|영업|유통|투자|판권|전략|채널|고객|파트너|business|market|sales|licens|distribution|investment|client|partner|marketing|commercial|B2B"
JUNIOR = r"인턴|신입|주니어|체험형|경력\s*무관|intern|junior|entry.level|new graduate|trainee|assistant"
SENIOR = r"시니어|senior|경력직|인재\s*풀|talent\s*pool|임원|부장급|팀장|경력\s*[1-9]\d*\s*년\s*(?:이상\s*)?필수"
HEADINGS = {
    "work": r"합류하시면 이런 일들을 함께해요|담당\s*업무|주요\s*업무|수행\s*업무|업무\s*내용|하는\s*일|responsibilities|duties|missions",
    "required": r"필수\s*(?:요건|자격|사항)|자격\s*요건|지원\s*자격|이런 분을 찾고 있어요|required|requirements|profil recherché",
    "preferred": r"우대\s*(?:사항|조건|요건)|이런 경험이 있다면 더 좋아요|preferred|un plus",
    "other": r"합류하게 될 부서와 직무를 소개해요|회사\s*소개|팀\s*소개|기업\s*소개|근무지|근무\s*조건|복리후생|about us|location|지원\s*방법",
}
STRONG = {
    "market_feasibility": r"(?:시장\s*진입|진출|가격|수익성|타당성).{0,22}(?:분석|검토|검증)|market entry.{0,20}(?:analysis|feasibility)|pricing analysis",
    "customer_validation": r"(?:고객|소비자|customer).{0,18}(?:인터뷰|interview).{0,28}(?:수요|검증|validat)",
    "channel_partner_negotiation": r"(?:유통사|고객사|바이어|파트너|B2B|distributor|client).{0,28}(?:발굴|개척|sourc|prospect).{0,24}(?:협상|negotiat)",
    "licensing": r"(?:판권|저작권|IP|licens\w*).{0,20}(?:계약|contract).{0,14}(?:검토|review|협상)",
    "investment": r"투자\s*검토|실사|밸류에이션|기업가치\s*평가|due diligence|valuation",
}
SUPPORT = {
    "performance": r"(?:매출|전환|광고\s*효율|리텐션|retention|conversion|revenue).{0,22}(?:분석|analysis).{0,26}(?:개선|최적화|optim|improv)",
    "strategy": r"(?:경쟁사|소비자|competitor|consumer).{0,24}(?:분석|analysis|기반).{0,24}(?:전략|strategy).{0,12}(?:제안|기획|propos)",
    "partnership": r"파트너.{0,12}발굴.{0,15}협업\s*기획",
    "launch": r"신규.{0,9}(?:판매|유통)?\s*채널.{0,12}(?:출시|론칭|런칭|개설)",
}


def employer(name, policy):
    normalized = normalize_company(name)
    for row in policy["employers"]:
        if normalized and normalized in {normalize_company(x) for x in row["aliases"]}:
            if not row.get("verified_at") or not row.get("evidence_url"):
                return None
            if row["kind"] in {"startup", "scaleup", "subsidiary"} or row["employer_id"] in policy["exceptions"]:
                return row
            return False
    return None


def markets(text, policy):
    found = set()
    for key in ("markets", "cities"):
        if key == "cities" and not has(r"시장|유통|고객|매장|발굴|진출|사업|투자|마케팅|판권|sales|market|business|client|distribution", text):
            continue
        for code, aliases in policy[key].items():
            for alias in aliases:
                pattern = re.escape(alias)
                if alias.isascii():
                    pattern = r"(?<![a-z])" + pattern + r"(?![a-z])"
                if has(pattern, text):
                    found.add(code)
                    break
    if has(BUSINESS, text):
        found.update(re.findall(r"\b(?:FR|CH)\b", text))
    return found


def candidate(title, company, info=""):
    policy = config("fr_eu")
    return (has(JUNIOR, title + " " + info) and not has(SENIOR, title + " " + info)
            and has(BUSINESS, title) and bool(employer(company, policy) or has(FRENCH, title)
                                             or markets(title, policy)))


def sections(text):
    """Keep clauses in their original row, including language lists and their qualifiers."""
    groups = [[]]
    section = "unknown"
    for line in text.splitlines():
        line = line.strip(" \t-•▪#[]▶💎✨📌👀✅")
        if not line:
            continue
        if has(r"^(?:직무|모집\s*분야|포지션|position|role|track)\s*[:：]|^\d+[.)]\s*.+(?:인턴|직무|트랙)", line):
            if groups[-1]:
                groups.append([])
            section = "title"
        for heading, pattern in HEADINGS.items():
            match = re.match(r"(?:" + pattern + r")(?=\s|[:：]|$)", line, re.I)
            if match:
                section = heading
                line = line[match.end():].strip(" :：")
                break
        if line:
            groups[-1].append((section, line))
    return groups


def language(rows, codes):
    required, preferred, negative, selectable = [], [], [], []
    for section, line in rows:
        if section in ("other", "work", "title"):
            continue
        if has(r"국가별|지원\s*국가|담당\s*국가", line) and has("언어|어학", line) and has("필수", line) and "FR" in codes:
            required.append((section, line))
        if has(r"유럽\s*(?:언어|어)|European languages", line) and has(r"택\s*1|중\s*하나|one of", line):
            selectable.append((section, line))
            continue
        if not has(FRENCH, line):
            continue
        if has(r"프랑스어\s*권|불어권|French market|French customers|프랑스어\s*번역\s*경험", line) and not has(r"능력|가능|구사|회화|소통|협상|proficiency|fluent", line):
            continue
        if has(r"택\s*1|중\s*하나|one of|유럽\s*언어", line):
            selectable.append((section, line))
            continue
        if has(r"필수\s*아님|불필요|not required|필요\s*없", line):
            negative.append((section, line))
            if has("우대|preferred|plus", line):
                preferred.append((section, line))
            continue
        if has(r"불어\s*(?:혹은|또는)|영어\s*(?:혹은|또는)\s*불어|(?:French|English)\s+or\s+(?:English|French)", line) and not has("우대|preferred|plus", line):
            continue
        for clause in re.split(r"[,;，]\s*(?=[^,;，]*(?:필수|우대|required|preferred|exigé|souhaité))|(?<=필수)\s+|(?<=우대)\s+", line):
            if not has(FRENCH, clause):
                continue
            if has(r"필수|의무|must|required|mandatory|exigé|obligatoire", clause):
                required.append((section, line))
            elif has(r"우대|preferred|a plus|un atout|souhaité|un plus", clause) or section == "preferred":
                preferred.append((section, line))
            elif section == "required" and not has(r"또는|혹은|\bor\b|and/or", clause):
                required.append((section, line))
    if required:
        return "required", required[0], bool(negative)
    if preferred:
        return "preferred", preferred[0], False
    if selectable:
        return "selectable", selectable[0], False
    return "none", negative[0] if negative else None, False


def evaluate_fr_eu(item, classification, policy):
    location = item.raw_metadata.get("location") or classification.career_location
    reasons, evidence = [], []
    def quote(kind, section, text):
        if not any(row.kind == kind for row in evidence):
            evidence.append(FrEuEvidence(kind=kind, section=section, quote=text[:160], source_id=item.source_id))

    def result(decision, lang="none", codes=(), signals=(), eligibility="review"):
        return FrEuAssessment(decision=decision, language=lang, markets=sorted(codes),
                              work_location=location, role_signals=list(signals), eligibility=eligibility,
                              reasons=reasons, evidence=evidence)

    if (item.source == "saramin" or not item.body_text.strip() or item.raw_metadata.get("detail_error")
            or item.raw_metadata.get("detail_complete") is False):
        reasons.append("incomplete_detail")
        return result("review")
    groups = sections(item.body_text)
    if len(groups) > 1:
        # Never pool evidence across positions. A single unambiguous target can be assessed alone.
        matching = [group for group in groups if any(k == "title" and has(BUSINESS, line) for k, line in group)]
        if len(matching) != 1:
            reasons.append("multiple_roles")
            return result("review")
        rows = matching[0]
    else:
        rows = groups[0]
    title = item.title_raw if len(groups) == 1 else ""
    if len(groups) > 1:
        title = " ".join(line for section, line in rows if section == "title")
    work = [(k, line) for k, line in rows if k in ("title", "work") or k == "unknown" and has(BUSINESS, line)]
    if title:
        work.insert(0, ("title", title))
    if not location:
        location = next((m[1].strip() for line in item.body_text.splitlines()
                         if (m := re.match(r"근무지\s*[:：]\s*(.+)", line))), None)
    codes, signals = set(), {}
    for section, line in work:
        if has(r"근무지|본사|유학|거주\s*경험|office location|headquarters", line):
            continue
        if has(BUSINESS, line) or has(r"매장\s*개척|진출|인터뷰|협상|계약|실사", line):
            found = markets(line, policy)
            if found:
                codes.update(found)
                quote("market_role", section, line)
        if section == "title":
            continue
        for key, pattern in {**STRONG, **SUPPORT}.items():
            if has(pattern, line):
                signals.setdefault(key, line)
                quote("role", section, line)
    lang, proof, conflict = language(rows, codes)
    if proof:
        quote("language", *proof)
    work_text = "\n".join(line for _, line in work)
    source = "\n".join(line for k, line in rows if k != "other")
    rejected = []
    company = employer(item.company_raw, policy)
    if company is False:
        rejected.append("excluded_employer")
    elif not company:
        reasons.append("unverified_employer")
    if conflict:
        reasons.append("conflicting_language")
    elif lang == "selectable":
        reasons.append("selectable_language")
    elif lang == "none":
        rejected.append("no_french_requirement")
    if has(r"(?:캐나다|아프리카|Canada|Africa|국내|한국)\s*(?:시장\s*)?(?:전담|한정|only)", work_text):
        rejected.append("outside_market")
    elif not codes:
        reasons.append("market_unconfirmed")
    if has(r"(?:번역|통역|CS|영상\s*편집|발송)\s*(?:전담|만)|translation only", work_text):
        rejected.append("execution_only")
    if not set(signals) & STRONG.keys() and not ("performance" in signals and len(signals) >= policy["supporting_min"]):
        rejected.append("insufficient_role_value")
    if has(SENIOR, title) or not has(JUNIOR, title + "\n" + source):
        rejected.append("not_junior")

    if not rows or len(rows) == 1 and not any(k in ("work", "required", "preferred") for k, _ in rows):
        reasons.append("unclear_sections")
        rejected = [r for r in rejected if r not in {"no_french_requirement", "insufficient_role_value"}]
    if len(codes) > 1 and (has(r"트랙|국가별|track|택\s*1", source)
                           or any(len(markets(line, policy)) == 1 for _, line in work)):
        reasons.append("ambiguous_track")
    if has(r"근무지\s*[:：]?", title) and not any(markets(line, policy) for section, line in work if section == "work"):
        reasons.append("market_unconfirmed")
    decision = "reject" if rejected else "review" if reasons else "match"
    reasons.extend(rejected)
    eligibility = "pass"
    if (classification.application_status == "ineligible" or classification.student_eligible is False
            or has(r"졸업자만|기졸업자\s*필수|즉시\s*정규직\s*(?:계속)?근무\s*필수", source)):
        eligibility = "reject"
        reasons.append("ineligible")
    elif (item.active is not True or classification.status != "classified"
          or has(r"협약서|취업\s*허가|work permit|autorisation de travail|convention de stage", source)
          or "졸업 시점" in classification.application_checks
          or classification.graduation_requirement and not classification.graduation_cutoff
          or has(r"프랑스|France|Paris|파리", location or "")
          or classification.student_eligible is not True and not (
              has(r"인턴|intern", title + source) and has(r"학력\s*무관", source) and has(r"경력\s*무관", source))):
        eligibility = "review"
        reasons.append("eligibility_unconfirmed")
    return result(decision, lang, codes, signals, eligibility)


def assess(item, classification, mode):
    policy = config("fr_eu")
    if not (item.raw_metadata.get("fr_eu_only") or not item.body_text.strip() or has(FRENCH, item.body_text + " " + item.title_raw)
            or markets(item.title_raw, policy) or employer(item.company_raw, policy)):
        return classification
    result = evaluate_fr_eu(item, classification, policy)
    return classification.model_copy(update={
        "fr_eu": result, "fr_eu_only": bool(item.raw_metadata.get("fr_eu_only")),
        "fr_eu_suppressed": mode == "shadow" or bool(item.raw_metadata.get("fr_eu_initial")),
    })


def eligible_entry(entry, today, *, review=False):
    result = entry.fr_eu
    if not result or entry.status not in ("active", "pending") or entry.user_status not in {"unreviewed", "interested", "will_apply"}:
        return False
    if entry.application_status == "ineligible" or entry.deadline and entry.deadline < today:
        return False
    if review:
        return result.decision != "reject" and result.eligibility != "reject" and (
            result.decision == "review" or result.eligibility == "review")
    return (result.decision == "match" and result.eligibility == "pass" and entry.status == "active"
            and entry.detail_complete and entry.classification_status == "classified")


def label(result):
    names = {"FR": "프랑스", "CH": "스위스", "EU": "EU"}
    language = {"required": "필수", "preferred": "우대", "selectable": "선택", "none": "확인 필요"}
    markets = ", ".join(names.get(code, code) for code in result.markets) or "시장 미확인"
    return f"[불어 {language[result.language]} · {markets}]"
