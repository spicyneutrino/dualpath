import pytest

from dualpath.normalize import course_status, validate_record
from dualpath.schema import CourseRow, DocumentRecord, Reading, TermBlock, flatten


@pytest.fixture
def transcript():
    return DocumentRecord.model_validate({
        "fields": {"transcript.cumulative_gpa": "3.5000", "transcript.total_credits": "2.00"},
        "terms": [
            {"school_year": "2029-2030", "label": "Fall", "gpa": "4.000",
             "credits_total": "1.0", "quality_points_total": "4.0",
             "courses": [{"name": "Ceramics", "final": "A", "credit": "1.0", "quality_points": "4.0"}]},
            {"school_year": "2029-2030", "label": "Spring", "gpa": "3.000",
             "credits_total": "1.0/1.0", "quality_points_total": "3.0",
             "courses": [{"name": "Ceramics", "final": "B", "credit": "1.0/1.0", "quality_points": "3.0"}]},
            {"school_year": "2030-2031", "label": "Fall", "courses": [
                {"name": "Sculpture", "marks": {"Q1": "A"}, "credit": "1.0"},
            ]},
        ],
    })


def _results(record):
    return {c["id"]: c["result"] for c in validate_record(record)[1]}


@pytest.mark.parametrize("final, credit, totals, expected", [
    (None, "1.0", None, "in_progress"),
    ("IP", "1.0", {}, "in_progress"),
    (None, None, {}, "in_progress"),
    (None, "1.0", {"credits_total": "3.0"}, "unknown"),
    (None, "1.0/1.0", {}, "unknown"),
    ({"status": "illegible"}, "1.0", {}, "unknown"),
    (None, {"status": "redacted"}, {}, "unknown"),
    ("?", "1.0", None, "unknown"),
    ("A", None, None, "unknown"),
    ("A", "1.0/2.0", None, "unknown"),
    ("A", {"value": "1.0", "alternatives": ["0.5"]}, None, "unknown"),
    ("A", {"value": "1.0", "evidence": "Attempted only"}, {}, "unknown"),
    ("F", "1.0/0.0", None, "completed"),
    ("A", "1.0", None, "completed"),
])
def test_course_status_uses_credit_and_final_evidence(final, credit, totals, expected):
    term = TermBlock.model_validate(totals) if totals is not None else None
    row = CourseRow.model_validate({"name": "Ceramics", "final": final, "credit": credit})
    assert course_status(row, term) == expected


def test_attempted_only_row_leaves_completed_checks_passing(transcript):
    checks = _results(transcript)
    assert "fail" not in checks.values()
    assert checks["terms[2].courses[0].final_present"] == "skip"
    assert checks["cumulative_gpa"] == checks["total_credits"] == "pass"


def test_attempted_only_row_does_not_count_in_mixed_term(transcript):
    first, _, current = transcript.terms
    live_row = current.courses[0]
    live_row.credit.evidence = "Attempted only"
    first.courses.append(live_row)
    del transcript.terms[2]

    checks = _results(transcript)
    assert checks["terms[0].courses[1].final_present"] == "skip"
    assert checks["terms[0].credits_sum"] == checks["terms[0].qp_sum"] == "pass"
    assert checks["cumulative_gpa"] == checks["total_credits"] == "pass"


def test_attempted_credits_divide_gpa_and_earned_credits_match_cumulative_total(transcript):
    fall = transcript.terms[0]
    fall.courses[0].credit.value = fall.credits_total.value = "2.0/1.0"
    fall.gpa.value = "2.000"
    transcript.fields["transcript.cumulative_gpa"].value = "2.3333"
    checks = _results(transcript)
    assert checks["terms[0].gpa"] == checks["cumulative_gpa"] == checks["total_credits"] == "pass"


@pytest.mark.parametrize("change, expected", [
    ("final", "terms[0].courses[0].final_present"),
    ("earned credit", "terms[1].credits_sum"),
    ("term GPA", "terms[0].gpa"),
    ("cumulative credits", "total_credits"),
])
def test_completed_arithmetic_mutations_fail(transcript, change, expected):
    assert "fail" not in _results(transcript).values()
    first, second, _ = transcript.terms
    if change == "final":
        first.courses[0].final = Reading(status="blank")
    elif change == "earned credit":
        second.courses[0].credit.value = "1.0/0.5"
    elif change == "term GPA":
        first.gpa.value = "3.500"
    else:
        transcript.fields["transcript.total_credits"].value = "1.50"
    assert _results(transcript)[expected] == "fail"


def test_duplicate_year_paths_keep_both_course_readings_when_reordered(transcript):
    flat = flatten(transcript)
    fall, spring = transcript.terms[:2]
    assert flat["terms[20292030@fall].courses[ceramics].final"] is fall.courses[0].final
    assert flat["terms[20292030@spring].courses[ceramics].final"] is spring.courses[0].final
    transcript.terms.reverse()
    assert flatten(transcript) == flat


def test_unlabeled_and_repeated_labels_use_numbered_term_paths():
    record = DocumentRecord(terms=[
        TermBlock.model_validate({"school_year": "2029-2030", "label": label, "gpa": str(i)})
        for i, label in enumerate((None, None, None, "Fall", "fall"), 1)
    ])
    values = {p: r.value for p, r in flatten(record).items() if p.endswith(".gpa")}
    assert values == {
        "terms[20292030].gpa": "1", "terms[20292030#2].gpa": "2", "terms[20292030#3].gpa": "3",
        "terms[20292030@fall].gpa": "4", "terms[20292030@fall#2].gpa": "5",
    }


def test_unique_year_paths_keep_existing_keys(transcript):
    del transcript.terms[1]
    terms = {
        f"terms[{year}].{col}"
        for year in ("20292030", "20302031")
        for col in ("label", "grade_level", "credits_total", "quality_points_total", "gpa")
    }
    courses = {
        f"terms[{year}].courses[{course}].{col}"
        for year, course in (("20292030", "ceramics"), ("20302031", "sculpture"))
        for col in ("name", "final", "credit", "quality_points")
    }
    assert set(flatten(transcript)) == terms | courses | {
        "fields.transcript.cumulative_gpa", "fields.transcript.total_credits",
        "terms[20302031].courses[sculpture].marks.Q1",
    }


def test_year_path_is_preserved_when_an_undated_label_matches():
    record = DocumentRecord.model_validate({"terms": [
        {"label": "2029-2030", "gpa": "3.0"}, {"school_year": "2029-2030", "gpa": "4.0"},
    ]})
    flat = flatten(record)
    assert flat["terms[20292030].gpa"].value == "4.0"
    assert flat["terms[20292030@nodate].gpa"].value == "3.0"
