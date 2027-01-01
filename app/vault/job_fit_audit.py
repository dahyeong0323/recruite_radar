"""Offline, backup-first reassessment. V3 covers all domains."""
from app.models import CareerFields, SourceItem
from app.pipeline.career import classify_v3
from app.pipeline.content import classify_content
from app.pipeline.discovery import classify_consumer
from app.pipeline.job_fit import apply_job_fit
from app.pipeline.dedupe import canonical_material_fingerprint
from app.utils.clock import now, today
from app.vault.classification_audit import _stored_source
from app.vault.frontmatter import atomic_write_text, parse_frontmatter, render_frontmatter
from app.vault.note_writer import render_job_note
from datetime import date


FIELDS = ('priority', 'relevance_score', 'actionability_score', 'job_fit_score',
          'application_status', 'application_checks', 'role_family', 'content_subcategory',
          'student_eligible', 'student_eligibility', 'graduation_requirement', 'internship_duration',
          'duration_min_weeks', 'duration_max_weeks', 'summer_fit', 'summer_fit_reason')


def reevaluate_fit(radar_root, *, apply=False, v3=False, include_unchanged=False, fr_eu_mode="off"):
    plans, skipped = [], []
    for path in sorted((radar_root / 'Jobs').rglob('*.md')):
        original = path.read_text(encoding='utf-8')
        metadata, body = parse_frontmatter(original)
        category = metadata.get('category', 'Finance')
        if not v3 and (category == 'Finance' or metadata.get("classification_version")):
            continue
        source_text = _stored_source(body)
        source = metadata.get('source_primary')
        urls = metadata.get('source_urls') or []
        if not urls or not source or not source_text and not (v3 and fr_eu_mode != "off"):
            skipped.append(path.name)
            continue
        active = metadata.get('status') == 'active'
        if metadata.get('deadline') and date.fromisoformat(str(metadata['deadline'])[:10]) < today():
            active = False
        item = SourceItem(source=source, source_id=str((metadata.get('source_ids') or {}).get(source) or metadata['id']),
            source_url=urls[0], company_raw=metadata.get('company'), title_raw=metadata['title'],
            body_text=source_text, discovered_at=now(), active=active, deadline=metadata.get('deadline'),
            start_date=metadata.get('start_date'), end_date=metadata.get('end_date'),
            raw_metadata={**({} if v3 and category=='Finance' and source=='saramin' else {'category':category}), 'location': metadata.get('location')})
        if v3:
            # Do not reclassify superseded snapshots as current requirements.
            import re
            current = re.split(r"\n\n\[(?:current source: |previous source\])", source_text, 1)[0]
            current = re.sub(r"^\[current source: [^\]]+\]\n", "", current)
            if fr_eu_mode != "off":
                item.raw_metadata.update(detail_complete=metadata.get("detail_complete", False),
                                         fr_eu_only=metadata.get("fr_eu_only", False),
                                         fr_eu_initial=True)
            item_for_fit = item.model_copy(update={"body_text":current})
        result = classify_v3(item_for_fit) if v3 else classify_content(item) if category == 'Content' else classify_consumer(item, category)
        # Missing historical source text cannot erase previously established constraints.
        preserved = {key: metadata[key] for key in ('student_eligible', 'student_eligibility',
            'graduation_requirement', 'internship_duration', 'duration_min_weeks', 'duration_max_weeks')
            if getattr(result, key) is None and metadata.get(key) is not None}
        if metadata.get('summer_fit') in {'LOW', 'INELIGIBLE'} and result.summer_fit in {'UNKNOWN', 'POSSIBLE'}:
            preserved.update(summer_fit=metadata['summer_fit'], summer_fit_reason=metadata.get('summer_fit_reason'))
        if preserved:
            result = result.model_copy(update=preserved)
            if result.student_eligible is False:
                result = result.model_copy(update={'summer_fit': 'INELIGIBLE', 'summer_fit_reason': '재학생 지원 불가 명시'})
            if not v3:
                result = apply_job_fit(result, item, None)
            elif result.student_eligible is False:
                result = result.model_copy(update=dict(application_status="ineligible", eligibility_status="ineligible",
                                                       application_score=0, actionability_score=0))
        fields = FIELDS + (tuple(CareerFields.model_fields) + ("category","sector","seniority","experience_min","experience_max","front_office","conversion_possible") if v3 else ())
        if v3 and fr_eu_mode != "off":
            from app.pipeline.fr_eu import assess
            result = assess(item_for_fit, result, fr_eu_mode)
        if not result.fr_eu:
            fields = tuple(field for field in fields if not field.startswith("fr_eu"))
        values = result.model_dump(mode="json", include=set(fields))
        updated = {**metadata, **values}
        updated['job_fit_policy_version'] = 3 if v3 else 2
        if not active and metadata.get('status') != 'pending':
            updated['status'] = 'closed'
        if not (include_unchanged and not apply) and all(updated.get(k) == metadata.get(k) for k in (*fields, 'job_fit_policy_version', 'status')):
            continue
        updated['material_fingerprint'] = canonical_material_fingerprint(updated)
        if v3:
            updated["suppressed_fingerprint"] = updated["material_fingerprint"]
        from app.pipeline.review import needs_review
        from app.pipeline.career import sections
        row = {"review_candidate": bool(v3 and needs_review(item_for_fit,result) and sections(item_for_fit)["work"]),
               "old_score":metadata.get("relevance_score"),"tracks":result.career_tracks,"function":result.primary_function,
               "seniority":result.seniority,"why":result.match_reasons,"negative":result.negative_reasons,
               "source":source,"company":item.company_raw,'id': metadata['id'], 'title': metadata['title'], 'old_priority': metadata.get('priority'),
            'priority': result.priority, 'job_fit_score': result.job_fit_score,
            'application_status': result.application_status, 'checks': result.application_checks}
        if result.fr_eu:
            row["fr_eu"] = result.fr_eu.model_dump(exclude={"evidence"})
        plans.append((path, original, updated, body, item, result, row))
    if apply:
        # Back up every planned note before starting to change canonical records.
        for path, original, *_ in plans:
            backup = radar_root / '_System' / 'Migration_Backups' / ('career-v3' if v3 else 'job-fit-v2') / path.name
            if not backup.exists():
                atomic_write_text(backup, original)
        for path, original, metadata, body, item, result, row in plans:
            rendered = render_job_note(metadata, item, result, existing_body=body,
                changes=[('career-v3 ' if v3 else 'job-fit-v2: ') + str(row['old_priority']) + ' -> ' + result.priority + '; eligibility assessed separately'])
            atomic_write_text(path, rendered)
    return {'apply': apply, 'changed': len(plans), 'skipped': skipped, 'rows': [p[-1] for p in plans]}
