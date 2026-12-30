import re
from datetime import date

from app.pipeline.candidates import config, has, token
from app.pipeline.content import _duration, _summer_fit
from app.utils.clock import today


def evaluate(item, sec):
    profile = config("career_profile")
    title = re.sub(r"인턴\s*경험\s*우대", "", item.title_raw)
    text = "\n".join(
        [
            title,
            *sec["rank"],
            *sec["required"],
            *sec["terms"],
            *sec["unknown"],
            str(item.raw_metadata.get("experience_level") or ""),
            str(item.raw_metadata.get("employment_type") or ""),
        ]
    )
    text = re.sub(r"경력\s*\d+\s*년\s*(?:이상\s*)?우대", "", text)
    flat = re.sub(r"\s+", "", text)
    years = re.search(
        r"경력(\d{1,2})(?:[~\-](\d{1,2}))?년|(\d{1,2})년이상(?:경력|필수)", flat
    )
    low = int(years[1] or years[3]) if years else None
    high = int(years[2]) if years and years[2] else None
    intern = has("인턴(?!경험)|체험형", flat) or token("intern(ship)?", text)
    new = has("신입", text) or token(
        "new graduate|graduate program|entry[ -]level", text
    )
    open_rank = has("경력(무관|불문)", flat) or low == 0
    mixed = (new or intern) and has(r"(?:및|또는|/|·|,|&|신입)경력(?!무관|불문)", flat)
    if mixed or new or open_rank:
        low = 0
    senior = has("경력직|시니어|senior|부장급|파트장|경력사원|경력채용|경력자모집", text) or bool(low)
    if has(r"경력\s*(?:\(|채용|모집|공고|$)", item.title_raw):
        senior = True
    rank = (
        "Mixed"
        if mixed
        else "Experienced"
        if senior and not (new or open_rank)
        else "Intern"
        if intern
        else "New Graduate"
        if new
        else "Junior"
        if open_rank or has("주니어|junior|사원급", text)
        else "Trainee"
        if token("trainee", text)
        else "Unknown"
    )
    grad = next((x for x in text.splitlines() if has("졸업|학위", x)), None)
    cutoff = re.search(
        r"(20\d\d)[년./-](\d{1,2})월?(?:까지|이전|이내)?(?:졸업|학위)", flat
    )
    month = f"{cutoff[1]}-{int(cutoff[2]):02}" if cutoff else None
    only = has("기?졸업자(만|에한)|학위소지자만|기졸업자필수", flat)
    no = (
        has("재학생(지원)?(불가|제외|불가능)|졸업예정자(만|에한)|학위소지자필수", flat)
        or (
            has("학위소지|기졸업자및졸업예정자|졸업예정자대상", flat)
            and not has("재학|휴학", flat)
        )
        or only
    )
    student = (
        False
        if no
        else True
        if has(
            r"재학생?(및휴학생?)?(지원)?(가능|포함|허용)|재학/휴학|재학또는휴학|undergraduates?welcome",
            flat,
        )
        else None
    )
    start, end = item.start_date, item.end_date
    duration, minimum, maximum = _duration(
        "\n".join([title, *sec["terms"], *sec["unknown"], *sec["required"]]), item
    )
    fit, reason = _summer_fit(item, student, minimum, maximum)
    windows = profile["availability"]
    available = "unknown"
    if windows and start and end and start <= end:
        available = (
            "fits"
            if any(
                date.fromisoformat(str(a)) <= start <= end <= date.fromisoformat(str(b))
                for a, b in windows
            )
            else "outside"
        )
    negatives, checks = [], []
    if profile["student"] and student is False:
        negatives.append("재학생 제한")
    if month and not profile["graduation_month"]:
        checks.append("졸업 시점")
    if month and profile["graduation_month"] and profile["graduation_month"] > month:
        negatives.append("졸업 시점 불일치")
    if rank == "Experienced":
        negatives.append("필수 경력 확인")
    if available == "outside":
        negatives.append("가능 기간 밖")
    if student is None:
        checks.append("재학생 자격")
    if rank in ("Mixed", "Unknown"):
        checks.append("모집 직급별 조건")
    if not duration and "정규직" not in text:
        checks.append("근무기간")
    if available == "unknown":
        checks.append("근무 가능 일정")
    location = item.raw_metadata.get("location") or next(
        (x for x in sec["terms"] if "근무지" in x), None
    )
    if not location:
        region = re.match(r"^\[(미국|일본|중국|싱가포르|프랑스|미주|베트남)\]", item.title_raw)
        if region:
            location = region[1]
    if (
        location
        and has("미국|일본|중국|싱가포르|프랑스|미주|베트남|해외근무", str(location))
        and "한국" in profile["locations"]
    ):
        checks.append("해외 근무지")
    if not location:
        checks.append("근무지")
    if item.active is False or item.deadline and item.deadline.date() < today():
        negatives.append("마감")
    status = (
        "ineligible" if negatives else "needs_verification" if checks else "eligible"
    )
    score = (
        0
        if negatives
        else max(10, 100 - 15 * len(checks) - (20 if "해외 근무지" in checks else 0))
    )
    days = re.search("주([1-7])일", flat)
    return dict(
        seniority=rank,
        experience_min=low,
        experience_max=high,
        student_eligible=student,
        student_eligibility=next((x for x in text.splitlines() if "재학" in x), None),
        leave_eligible=False
        if has("휴학생(지원)?(불가|제외)", flat)
        else True
        if has("휴학생?(지원)?가능", flat)
        else None,
        graduation_requirement=grad,
        graduation_cutoff=month,
        graduates_only=only or None,
        prospective_graduate=False
        if has("졸업예정자(지원)?(불가|제외)", flat)
        else True
        if "졸업예정" in flat
        else None,
        employment_type=next(
            (x for x in ["계약직", "정규직", "인턴"] if x in text),
            "Intern" if intern else None,
        ),
        recruitment_linked=True if "채용연계" in flat else None,
        conversion_possible=False
        if has("전환불가|전환없", flat)
        else True
        if has("전환형|전환가능|정규직전환", flat)
        else None,
        language_requirements=[
            x
            for x in text.splitlines()
            if has("영어|불어|프랑스어|한국어|french|english", x)
        ][:4],
        internship_duration=duration,
        duration_min_weeks=minimum,
        duration_max_weeks=maximum,
        summer_fit=fit,
        summer_fit_reason=reason,
        availability_fit=available,
        weekly_days=int(days[1]) if days else None,
        career_location=str(location) if location else None,
        eligibility_status=status,
        application_status=status,
        application_score=score,
        actionability_score=score,
        application_checks=checks,
        negative_reasons=negatives,
    )
