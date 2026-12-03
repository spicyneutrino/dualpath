"""Combine document readings into reviewable packet values with source evidence."""

from __future__ import annotations

from collections import defaultdict

from .domain import AuditEvent, Candidate, Evidence, FieldValue, Issue, SourceRecord, state_of
from .normalize import comparison_key, normalize, to_json, validate_record
from .schema import DocumentRecord, RecordSpec, flatten

_APPLICATION_LABELS = {"application_academic", "application_cte"}
_TEST_LABELS = {"act_report", "accuplacer_report"}
_DEFAULT_PRIORITY = {
    "transcript": 0,
    "application_academic": 1,
    "application_cte": 2,
    "act_report": 3,
    "accuplacer_report": 4,
    "supplemental": 5,
}
_READING_PRIORITY = {"present": 0, "redacted": 1, "unreadable": 1, "not_applicable": 2, "missing": 3}
_EXPECTED_LABELS = {
    "student": _APPLICATION_LABELS | _TEST_LABELS | {"transcript"},
    "application": _APPLICATION_LABELS,
    "certification": _APPLICATION_LABELS | {"certification"},
    "recommendation": {"supplemental"},
    "act": {"act_report"},
    "accuplacer": {"accuplacer_report"},
}


def record_values(src: SourceRecord, spec: RecordSpec) -> dict[str, FieldValue]:
    """Convert one extractor's readings without losing its evidence or alternatives."""
    values = {}
    for path, reading in flatten(src.record).items():
        evidence = Evidence(document_id=src.document_id, page=reading.page, snippet=reading.evidence, method=src.method)
        candidates = []
        if reading.alternatives:
            candidates = [
                Candidate(raw=reading.value, state=state_of(reading.status), evidence=evidence),
                *(Candidate(raw=raw, evidence=evidence) for raw in reading.alternatives),
            ]
        values[path] = FieldValue(
            path=path, raw=reading.value, normalized=to_json(normalize(reading.value, spec.type_of(path))),
            state=state_of(reading.status, bool(reading.alternatives)), evidence=[evidence], candidates=candidates,
            needs_review=reading.needs_review or bool(reading.alternatives),
        )
    return values


def reconcile(
    records: list[SourceRecord], spec: RecordSpec, priority: dict[str, int] | None = None,
) -> tuple[dict[str, FieldValue], list[Issue]]:
    """Pick an available reading per path. Lower source ranks win, with input order breaking ties."""
    ranks = _DEFAULT_PRIORITY if priority is None else priority
    grouped: dict[str, list[FieldValue]] = defaultdict(list)
    for record in sorted(records, key=lambda r: ranks.get(r.label, float("inf"))):
        for path, value in record_values(record, spec).items():
            grouped[path].append(value)

    values, issues = {}, []
    for path, group in grouped.items():
        readings = [
            (value, value.candidates or [Candidate(raw=value.raw, state=value.state, evidence=value.evidence[0])])
            for value in group
        ]
        readings.sort(key=lambda reading: _READING_PRIORITY[reading[1][0].state])
        chosen, chosen_candidates = readings[0]
        chosen_state = chosen_candidates[0].state
        field_type = spec.type_of(path)
        chosen_key = comparison_key(chosen.raw, field_type)
        evidence, candidates = [], []
        conflict = any(value.state == "conflicting" for value in group)
        needs_review = False
        for value, alternatives in readings:
            primary = alternatives[0]
            if primary.state == chosen_state and comparison_key(primary.raw, field_type) == chosen_key:
                evidence.extend(value.evidence)
                needs_review |= value.needs_review
            else:
                candidates.extend(alternatives)
                conflict |= primary.state == "present"
        if conflict:
            candidates = [candidate for _, alternatives in readings for candidate in alternatives]
            issues.append(Issue(
                kind="conflict", severity="blocking" if spec.is_critical(path) else "warning",
                path=path, message=f"Readings disagree for {path}.",
                evidence=[e for value, _ in readings for e in value.evidence],
            ))
        values[path] = chosen.model_copy(update={
            "state": "conflicting" if conflict else chosen.state,
            "needs_review": conflict or needs_review,
            "evidence": evidence,
            "candidates": candidates,
        })
    return values, issues


def completeness_issues(
    values: dict[str, FieldValue], spec: RecordSpec, expected_labels: set[str],
) -> list[Issue]:
    """Report unavailable critical scalar fields expected for the document types in the packet."""
    issues = []
    for field in spec.fields:
        prefix = field.path.split(".", 1)[0]
        if not field.critical or expected_labels.isdisjoint(_EXPECTED_LABELS.get(prefix, {prefix})):
            continue
        path = f"fields.{field.path}"
        value = values.get(path)
        state = value.state if value is not None else "missing"
        if value is not None and state == "present" and field.type == "bool" and field.path.endswith("signature_present"):
            if value.normalized is not True:
                missing = value.normalized is False
                issues.append(Issue(kind="missing" if missing else "unreadable", severity="blocking", path=path,
                                    message=f"{path} was marked absent." if missing else f"{path} is unverified.",
                                    evidence=value.evidence))
                continue
        if state in ("missing", "unreadable", "redacted"):
            issues.append(Issue(
                kind=state, severity="blocking", path=path, message=f"{path} is {state}.",
                evidence=value.evidence if value is not None else [],
            ))
    return issues


def validation_issues(record: DocumentRecord, document_id: str) -> list[Issue]:
    """Expose failures from the existing within-document consistency checks."""
    _, checks = validate_record(record)
    readings = flatten(record)
    issues = []
    for check in checks:
        if check["result"] != "fail":
            continue
        paths = [path for path in check["fields"] if path in readings]
        evidence = [
            Evidence(document_id=document_id, page=readings[path].page, snippet=readings[path].evidence)
            for path in paths
        ]
        issues.append(Issue(
            kind="validation", path=paths[0] if paths else None,
            message=f"{check['check']} ({check['detail']})",
            evidence=evidence or [Evidence(document_id=document_id)],
        ))
    return issues


def correct_value(
    value: FieldValue, new_raw: str | None, type: str, actor: str, reason: str, evidence: list[Evidence],
) -> tuple[FieldValue, AuditEvent]:
    """Return the reviewed value and an audit event for this change."""
    corrected = value.model_copy(update={
        "raw": new_raw,
        "normalized": to_json(normalize(new_raw, type)),
        "state": "present" if new_raw and new_raw.strip() else "missing",
        "needs_review": False,
        "corrected": True,
        "original_raw": value.original_raw if value.corrected else value.raw,
        "evidence": [*value.evidence, *(item for item in evidence if item not in value.evidence)],
    })
    event = AuditEvent(kind="correct", path=value.path, old=value.raw, new=new_raw, reason=reason,
                       evidence=evidence, actor=actor)
    return corrected, event
