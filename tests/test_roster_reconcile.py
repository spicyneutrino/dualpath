import pytest

from dualpath.domain import Evidence, FieldValue
from dualpath.roster import RosterRow
from dualpath.roster_reconcile import cross_verify_with_roster
from dualpath.schema import FieldSpec, RecordSpec, TableColumn

GPA = "fields.transcript.cumulative_gpa"
WEIGHTED = "fields.transcript.weighted_gpa"
GRADE = "fields.transcript.student_grade_level"
SPEC = RecordSpec(
    name="fictional",
    fields=[FieldSpec(path="transcript.cumulative_gpa", critical=True)],
    test_scores=[TableColumn(name="math", critical=True)],
)


def roster(kind="gpa", **values):
    return RosterRow(key="fictional", kind=kind, source_row=8, values=values)


def packet(path, raw, **kwargs):
    return FieldValue(path=path, raw=raw, state="present", evidence=[Evidence(document_id="packet")], **kwargs)


def test_weighted_gpa_and_conflicting_grade_definitions():
    original = {GPA: packet(GPA, "3.2")}
    out, issues, summary = cross_verify_with_roster(
        original, [roster(weighted_gpa="3.8", grade_level="11", ada_grade="11", chrono_grade="12")], SPEC,
    )
    assert out[GPA] == original[GPA]
    assert out[WEIGHTED].normalized == "3.8"
    assert GRADE not in out
    assert [issue.severity for issue in issues] == ["warning", "info"]
    assert "ADA Grade 11 differs from Chrono Grade 12" in issues[0].message
    assert len(summary["definition_differences"]) == 2
    assert summary["conflicts"] == []


def test_critical_disagreement_retains_both_sources_without_mutating_input():
    original = {GPA: packet(GPA, "3.20")}
    out, issues, summary = cross_verify_with_roster(original, [roster(unweighted_gpa="3.40")], SPEC)
    assert out[GPA].state == "conflicting"
    assert out[GPA].needs_review
    assert original[GPA].state == "present"
    assert [(c.raw, c.evidence.document_id) for c in out[GPA].candidates] == [
        ("3.20", "packet"), ("3.40", "roster"),
    ]
    assert issues[0].severity == "blocking"
    assert summary["conflicts"][0]["category"] == "ocr_or_value_disagreement"


def test_stale_gpa_warns_with_both_source_dates():
    date = "fields.transcript.issue_date"
    original = {GPA: packet(GPA, "3.20"), date: packet(date, "2026-09-01")}
    out, issues, summary = cross_verify_with_roster(
        original, [roster(unweighted_gpa="3.40", calc_date="2026-10-01")], SPEC,
    )
    assert out == original
    assert issues[0].severity == "warning"
    assert all(date in issues[0].message for date in ("2026-09-01", "2026-10-01"))
    assert summary["conflicts"][0]["category"] == "possible_stale_source"


@pytest.mark.parametrize("test_date", ["September 2026", "09/2026", "2026-09-12"])
def test_act_sitting_alignment_and_optional_sections(test_date):
    math = "tests[act@20260912].scores.math"
    english = "tests[act@202609].scores.english"
    out, issues, summary = cross_verify_with_roster(
        {math: packet(math, "23")},
        [roster("act", test_date=test_date, act_math="23", act_english="21", act_science="--", act_stem="N/A")],
        SPEC,
    )
    assert issues == []
    assert summary["corroborated"] == [math]
    assert summary["backfilled"] == [english]
    assert set(out) == {math, english}
    assert out[english].evidence[0].method == "roster"
    assert "roster row 8" in out[english].evidence[0].snippet


def test_different_act_month_warns_and_retains_separate_scores():
    math = "tests[act@202609].scores.math"
    original = {math: packet(math, "23")}
    out, issues, summary = cross_verify_with_roster(
        original, [roster("act", test_date="October 2026", act_math="24")], SPEC,
    )
    assert out[math] == original[math]
    assert out["tests[act@202610].scores.math"].normalized == 24
    assert all(month in issues[0].message for month in ("2026-09", "2026-10"))
    assert summary["conflicts"][0]["category"] == "possible_stale_source"


def test_backfill_opt_out_and_counselor_corrections():
    original = {GPA: packet(GPA, "3.60", corrected=True), WEIGHTED: FieldValue(path=WEIGHTED, corrected=True)}
    rows = [roster(unweighted_gpa="3.3", weighted_gpa="4.0", ada_grade="11", chrono_grade="11")]
    out, _, summary = cross_verify_with_roster(original, rows, SPEC)
    assert out[GPA] == original[GPA]
    assert out[WEIGHTED] == original[WEIGHTED]
    assert summary["backfilled"] == [GRADE]
    assert not out[GRADE].needs_review
    assert cross_verify_with_roster(original, rows, SPEC, allow_backfill=False)[0] == original


def test_conflicting_roster_values_do_not_backfill():
    out, issues, summary = cross_verify_with_roster(
        {}, [roster(unweighted_gpa="3.1"), roster(unweighted_gpa="3.2")], SPEC,
    )
    assert out == {}
    assert issues[0].kind == "conflict"
    assert summary["backfilled"] == []
