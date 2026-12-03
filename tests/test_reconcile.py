import pytest

from dualpath.domain import Evidence, FieldValue, SourceRecord
from dualpath.reconcile import (
    completeness_issues,
    correct_value,
    reconcile,
    record_values,
    validation_issues,
)
from dualpath.schema import DocumentRecord, RecordSpec

GPA = "fields.transcript.cumulative_gpa"


@pytest.fixture
def spec():
    return RecordSpec.load("schemas/dual_credit_packet.yaml")


def source(document_id, label, *, fields=None, method="local", **tables):
    record = DocumentRecord.model_validate({"fields": fields or {}, **tables})
    return SourceRecord(document_id=document_id, label=label, method=method, record=record)


def test_record_values_normalizes_and_keeps_extractor_uncertainty(spec):
    app = source("app", "application_academic", fields={
        "certification.reported_gpa": {
            "value": "3.50", "page": 2, "evidence": "GPA 3.50", "alternatives": ["3.80"],
        },
        "student.first_name": {"value": "Tavi", "needs_review": True},
    })

    values = record_values(app, spec)
    gpa = values["fields.certification.reported_gpa"]
    evidence = Evidence(document_id="app", page=2, snippet="GPA 3.50", method="local")
    assert (gpa.raw, gpa.normalized, gpa.state) == ("3.50", "3.50", "conflicting")
    assert gpa.evidence == [evidence]
    assert [(c.raw, c.evidence) for c in gpa.candidates] == [("3.50", evidence), ("3.80", evidence)]
    assert values["fields.student.first_name"].needs_review
    reconciled, issues = reconcile([app], spec)
    assert reconciled[gpa.path].needs_review
    assert [(i.kind, i.path) for i in issues] == [("conflict", gpa.path)]


def test_agreeing_normalized_values_merge_evidence_and_review_flags(spec):
    app = source("app", "application_academic", fields={
        "transcript.cumulative_gpa": {"value": "3.5", "page": 1, "needs_review": True},
    })
    transcript = source("transcript", "transcript", fields={
        "transcript.cumulative_gpa": {"value": "3.50", "page": 3},
    })

    values, issues = reconcile([app, transcript], spec)
    gpa = values[GPA]
    assert issues == []
    assert (gpa.raw, gpa.normalized, gpa.state) == ("3.50", "3.50", "present")
    assert gpa.needs_review
    assert {(e.document_id, e.page) for e in gpa.evidence} == {("app", 1), ("transcript", 3)}


def test_conflict_keeps_every_reading_and_prefers_transcript(spec):
    app = source("app", "application_cte", fields={
        "transcript.cumulative_gpa": "3.80", "student.email": "app@example.invalid",
    })
    one = source("transcript", "transcript", method="textract", fields={
        "transcript.cumulative_gpa": "3.5", "student.email": "transcript@example.invalid",
    })
    two = source("transcript", "transcript", method="nova", fields={
        "transcript.cumulative_gpa": "3.50",
    })
    weak = source("letter", "supplemental", fields={"transcript.cumulative_gpa": None})

    values, issues = reconcile([app, one, two, weak], spec)
    gpa = values[GPA]
    assert (gpa.raw, gpa.state, gpa.needs_review) == ("3.5", "conflicting", True)
    assert {(c.raw, c.state, c.evidence.document_id, c.evidence.method) for c in gpa.candidates} == {
        ("3.5", "present", "transcript", "textract"),
        ("3.50", "present", "transcript", "nova"),
        ("3.80", "present", "app", "local"),
        (None, "missing", "letter", "local"),
    }
    assert {(i.path, i.kind, i.severity) for i in issues} == {
        (GPA, "conflict", "blocking"), ("fields.student.email", "conflict", "warning"),
    }
    assert {e.document_id for i in issues if i.path == GPA for e in i.evidence} == {
        "app", "transcript", "letter",
    }
    reordered, _ = reconcile([one, app], spec, {"application_cte": 0, "transcript": 1})
    assert reordered[GPA].raw == "3.80"


def test_two_extractors_can_disagree_on_one_document(spec):
    one = source("transcript", "transcript", method="textract", fields={"transcript.cumulative_gpa": "3.5"})
    two = source("transcript", "transcript", method="nova", fields={"transcript.cumulative_gpa": "3.8"})

    values, issues = reconcile([one, two], spec)
    assert values[GPA].state == "conflicting"
    assert {(c.raw, c.evidence.method) for c in values[GPA].candidates} == {
        ("3.5", "textract"), ("3.8", "nova"),
    }
    assert [(i.path, i.kind) for i in issues] == [(GPA, "conflict")]


@pytest.mark.parametrize(("status", "state"), [
    ("blank", "missing"), ("redacted", "redacted"), ("illegible", "unreadable"),
])
def test_present_beats_unavailable_reading_and_keeps_its_provenance(spec, status, state):
    transcript = source("transcript", "transcript", fields={
        "transcript.cumulative_gpa": {"status": status, "page": 3},
    })
    app = source("app", "application_academic", fields={"transcript.cumulative_gpa": "3.50"})

    values, issues = reconcile([transcript, app], spec)
    gpa = values[GPA]
    assert (gpa.raw, gpa.state, gpa.needs_review) == ("3.50", "present", False)
    assert [e.document_id for e in gpa.evidence] == ["app"]
    assert [(c.state, c.evidence.document_id, c.evidence.page) for c in gpa.candidates] == [
        (state, "transcript", 3),
    ]
    assert issues == []


def test_completeness_distinguishes_unavailable_expected_fields():
    spec = RecordSpec.model_validate({"name": "completeness", "fields": [
        {"path": "application.course_1_crn", "critical": True},
        {"path": "application.term_requested", "critical": True},
        {"path": "student.date_of_birth", "critical": True},
        {"path": "student.first_name", "critical": True},
        {"path": "certification.reported_gpa", "critical": True},
        {"path": "application.course_2_crn"},
        {"path": "transcript.cumulative_gpa", "critical": True},
    ]})
    app = source("app", "application_cte", fields={
        "application.course_1_crn": None,
        "application.term_requested": {"status": "illegible"},
        "student.date_of_birth": {"status": "redacted", "page": 1},
        "student.first_name": {"status": "not_applicable"},
        "application.course_2_crn": None,
    })

    values, _ = reconcile([app], spec)
    assert {path: value.state for path, value in values.items()} == {
        "fields.application.course_1_crn": "missing",
        "fields.application.term_requested": "unreadable",
        "fields.student.date_of_birth": "redacted",
        "fields.student.first_name": "not_applicable",
        "fields.application.course_2_crn": "missing",
    }
    issues = completeness_issues(values, spec, {"application_cte"})
    assert {(i.path, i.kind, i.severity) for i in issues} == {
        ("fields.application.course_1_crn", "missing", "blocking"),
        ("fields.application.term_requested", "unreadable", "blocking"),
        ("fields.student.date_of_birth", "redacted", "blocking"),
        ("fields.certification.reported_gpa", "missing", "blocking"),
    }
    redacted = next(i for i in issues if i.kind == "redacted")
    assert redacted.evidence == [Evidence(document_id="app", page=1, method="local")]
    assert len({next(i.message for i in issues if i.kind == k) for k in ("missing", "unreadable", "redacted")}) == 3


def test_table_values_follow_natural_keys_and_in_progress_terms_can_lack_totals(spec):
    term = {
        "school_year": "2025-2026", "grade_level": "12",
        "courses": [{"name": "Studio Art", "marks": {"s1": "92"}},
                    {"name": "Physics", "marks": {"s1": "89"}}],
    }
    completed = {"school_year": "2024-2025", "grade_level": "11"}
    one = source("transcript", "transcript", terms=[term, completed])
    other_order = {**term, "courses": list(reversed(term["courses"]))}
    two = source("transcript", "transcript", method="second", terms=[completed, other_order])
    earlier = {"test": "ACT", "date": "09/12/2025", "scores": {"Math": "23"}}
    later = {"test": "ACT", "date": "10/12/2025", "scores": {"Math": "24"}}
    tests_one = source("scores", "act_report", tests=[earlier, later])
    tests_two = source("scores", "act_report", method="second", tests=[later, earlier])

    values, issues = reconcile([one, two, tests_one, tests_two], spec)
    mark = values["terms[20252026].courses[studioart].marks.S1"]
    assert (mark.normalized, len(mark.evidence)) == ([92, None], 2)
    assert values["terms[20252026].credits_total"].state == "missing"
    assert values["terms[20242025].grade_level"].normalized == 11
    assert values["tests[act@09122025].scores.math"].normalized == 23
    assert len(values["tests[act@09122025].scores.math"].evidence) == 2
    assert values["tests[act@10122025].scores.math"].normalized == 24
    assert issues == []
    assert validation_issues(one.record, one.document_id) == []
    assert all(i.path.startswith("fields.") for i in completeness_issues(values, spec, {"transcript"}))


def test_validation_issues_wrap_failed_checks_with_document_evidence():
    source_record = source("transcript", "transcript", terms=[{
        "school_year": "2024-2025",
        "credits_total": {"value": "3", "page": 3, "evidence": "Total 3"},
        "courses": [{"name": "Studio Art", "credit": {"value": "1", "page": 3}, "final": "93"}],
    }])

    issues = validation_issues(source_record.record, source_record.document_id)
    assert len(issues) == 1
    issue = issues[0]
    assert (issue.kind, issue.path) == ("validation", "terms[20242025].credits_total")
    assert "credits_total" in issue.message
    assert Evidence(document_id="transcript", page=3, snippet="Total 3") in issue.evidence
    assert not source_record.record.terms[0].credits_total.needs_review


@pytest.mark.parametrize("original", ["3.5", None])
def test_corrections_preserve_first_raw_and_audit_each_change(original):
    extracted = Evidence(document_id="transcript", page=3, method="local")
    initial = FieldValue(path=GPA, raw=original, state="conflicting", needs_review=True, evidence=[extracted])
    evidence = [Evidence(document_id="transcript", page=3, method="counselor")]
    first, event = correct_value(initial, "3.75", "decimal", "counselor-1", "Checked the scan", evidence)
    second, clearing = correct_value(first, "", "decimal", "counselor-2", "No legible GPA", evidence)

    assert (initial.raw, initial.state, initial.corrected) == (original, "conflicting", False)
    assert (first.raw, first.normalized, first.state, first.original_raw) == ("3.75", "3.75", "present", original)
    assert (second.normalized, second.state, second.original_raw) == (None, "missing", original)
    assert first.corrected and second.corrected and not first.needs_review and not second.needs_review
    assert second.evidence == [extracted, *evidence]
    assert (event.kind, event.path, event.actor, event.old, event.new, event.reason, event.evidence) == (
        "correct", GPA, "counselor-1", original, "3.75", "Checked the scan", evidence,
    )
    assert (clearing.old, clearing.new) == ("3.75", "")


def test_empty_inputs(spec):
    assert reconcile([], spec) == ({}, [])
    assert completeness_issues({}, spec, set()) == []
    assert validation_issues(DocumentRecord(), "empty") == []
