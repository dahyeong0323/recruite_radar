from __future__ import annotations

from app.models import ClassificationResult, SourceItem
from app.pipeline.normalize import normalize_item
from app.utils.dates import days_until


def job_alert(job_id: str, item: SourceItem, classification: ClassificationResult) -> tuple[str, dict]:
    normalized = normalize_item(item)
    remaining = days_until(item.deadline)
    deadline = f"{item.deadline.date().isoformat()} · D-{remaining}" if item.deadline and remaining is not None else "미상"
    evidence = "\n".join(f"• {line}" for line in classification.reasoning_short[:3]) or "• 원문 확인 필요"
    if classification.category == "Content":
        highlight = "☀️ SUMMER HIGH" if classification.summer_fit == "HIGH" else "🔥 STRATEGY / GLOBAL / IP / INVESTMENT" if classification.content_subcategory in {
            "Content Strategy", "Global Strategy / Global Business", "IP Business",
            "Investment / Corporate Development", "Corporate Strategy", "Content Acquisition / Sourcing",
        } and classification.relevance_score >= 55 else ""
        eligibility = classification.student_eligibility or ("재학생 지원 가능" if classification.student_eligible is True else "재학생 지원 불가" if classification.student_eligible is False else "미상")
        highlight_line = f"{highlight}\n" if highlight else ""
        text = f"""[CONTENT] {normalized.company or 'Unknown Company'} — {normalized.title}
{highlight_line}

직무: {classification.content_subcategory or 'Other Content'}
회사: {normalized.company or 'Unknown Company'}
인턴 기간: {classification.internship_duration or '미상'}
지원자격: {eligibility}
졸업 요건: {classification.graduation_requirement or '미상'}
마감일: {deadline}
Summer Fit: {classification.summer_fit} — {classification.summer_fit_reason or '근거 부족'}
Score: {classification.relevance_score} · Actionability: {classification.actionability_score}
링크: {item.source_url}"""
    else:
        track = classification.sector if classification.category == "Finance" else classification.category
        text = f"""🔥 {classification.priority} | {track} {classification.seniority.upper()} | {classification.relevance_score}

{normalized.company or 'Unknown Company'}
{normalized.title}

📍 {item.raw_metadata.get('location') or '미상'}
📅 마감 {deadline}
💼 {track} / {classification.role_family}
🎓 {classification.seniority}

왜 잡혔나
{evidence}

Relevance {classification.relevance_score}
Actionability {classification.actionability_score}
Confidence {round(classification.classification_confidence * 100)}%"""
    markup = {
        "inline_keyboard": [
            [{"text": "공고 열기", "url": item.source_url}],
            [{"text": "⭐ 관심", "callback_data": f"interest:{job_id}"}, {"text": "📝 지원예정", "callback_data": f"plan:{job_id}"}, {"text": "🙈 무시", "callback_data": f"ignore:{job_id}"}],
        ]
    }
    if item.source == "linkareer":
        text = f"[LINKAREER] {text}"
    if classification.category != "Finance" and classification.job_fit_score is not None:
        status = {'eligible': '확인된 조건 충족', 'needs_verification': '확인 필요', 'ineligible': '지원 불가 명시'}.get(classification.application_status, '확인 필요')
        checks = '\n'.join('• ' + line for line in classification.application_checks) or '• 미확인 사항 없음'
        text += f"\n\n직무 적합도: {classification.job_fit_score}/100 · {classification.priority}\n지원 가능성: {status}\n{checks}"
    if classification.classification_version:
        c = classification
        duties = "\n".join("• " + x[:180] for x in c.duty_lines[:3]) or "상세 업무 확인 필요"
        check = ", ".join(c.application_checks) or "없음"
        eligibility = {"ineligible":"지원 불가 또는 마감","needs_verification":"확인 필요","eligible":"확인된 조건 충족"}.get(c.application_status,"미상")
        reason = " · ".join(x[:140] for x in c.match_reasons[:3])
        text = f"""{'💎' if c.priority=='S' else '🔥'} {c.priority} {c.career_fit_score}/100 · {'/'.join(c.career_tracks)}
{normalized.company or '회사 미상'} — {normalized.title}
{c.primary_function} · {c.seniority} · {c.employment_type or '형태 미상'}
{duties}
추천 근거 · {reason}
지원 {c.application_score} · {eligibility} · {(c.student_eligibility or c.graduation_requirement or '자격 미상')[:220]}
{c.internship_duration or '기간 미상'} · {c.career_location or '지역 미상'} · {c.summer_fit}
마감 {deadline}
확인 필요 · {check}
{item.source_url}"""
        text = ("[LINKAREER] " if item.source=="linkareer" else "") + ("[CONTENT] " if c.category=="Content" else "") + text[:3750]
        markup["inline_keyboard"].append([{"text":"지원 완료","callback_data":f"applied:{job_id}"},
                                           {"text":"직무 무관","callback_data":f"unrelated:{job_id}"}])
    fr = classification.fr_eu
    if fr and fr.decision == "match" and fr.eligibility == "pass":
        from app.pipeline.fr_eu import label
        quotes = {row.kind: row.quote for row in fr.evidence}
        period = classification.internship_duration or "일정 미공개"
        text = (f"{label(fr)} {normalized.company or '회사 미상'} | {normalized.title} · 기존 {classification.priority}\n"
                f"{fr.work_location or '근무지 미상'} · {period} · {classification.student_eligibility or '학력·경력 무관'}\n"
                f"불어 요건 — {quotes.get('language', '')}\n"
                f"담당 업무 — {quotes.get('role', quotes.get('market_role', ''))}\n"
                f"마감 {deadline}\n{item.source_url}")
    return text, markup
