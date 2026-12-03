from decimal import Decimal

import pytest

from dualpath.normalize import (comparison_key, normalize, normalize_with_raw, to_json, validate,
                                validate_record)
from dualpath.pipeline import STEPS, Context, StepResult, _load_steps
from dualpath.schema import DocumentRecord, RecordSpec, flatten


def test_validate_step_registers_and_modules_load():
    _load_steps()
    assert "validate" in STEPS


@pytest.mark.parametrize("raw,expected", [
    ("  Northfield,  EXAMPLE High. ", "northfield, example high"),
    ("“Quoted”", "quoted"),
    ("---", None),
    ("", None),
    (None, None),
])
def test_text(raw, expected):
    assert normalize(raw, "text") == expected


@pytest.mark.parametrize("raw,expected", [
    ("41", 41), ("1,234", 1234), ("10th", 10), ("12.0", 12), ("07", 7), ("12.5", None), ("abc", None),
])
def test_integer(raw, expected):
    assert normalize(raw, "integer") == expected


def test_decimal_is_numeric_and_keeps_written_precision():
    a, b = normalize("3.500", "decimal"), normalize("3.5", "decimal")
    assert a == b and hash(a) == hash(b)
    assert str(a) == "3.500" and to_json(a) == "3.500"
    assert normalize(".5", "decimal") == Decimal("0.5")
    assert normalize("1,050.25", "decimal") == Decimal("1050.25")


@pytest.mark.parametrize("raw", ["NaN", "sNaN", "Infinity", "-inf", "1e5", "3.5.1", "n/a"])
def test_decimal_rejects_nonfinite_and_junk(raw):
    assert normalize(raw, "decimal") is None
    assert comparison_key(raw, "decimal") == ("raw", normalize(raw, "text"))


@pytest.mark.parametrize("raw,expected", [
    ("2026-03-05", "2026-03-05"),
    ("03/05/2026", "2026-03-05"),
    ("3/5/2026", "2026-03-05"),
    ("03/2026", "2026-03"),
    ("2026-03", "2026-03"),
    ("Rev. 11/18/2025", "2025-11-18"),
    ("Rev 06/2024", "2024-06"),
    ("02/30/2026", None),
    ("13/2026", None),
    ("sometime", None),
])
def test_date(raw, expected):
    assert normalize(raw, "date") == expected


@pytest.mark.parametrize("raw,expected", [
    ("true", True), ("Yes", True), ("X", True), ("checked", True), ("false", False), ("No", False),
    ("maybe", None),
])
def test_bool(raw, expected):
    assert normalize(raw, "bool") is expected


@pytest.mark.parametrize("raw,expected", [
    ("93/A", (93, "A")), ("100/A", (100, "A")), ("85 / b+", (85, "B+")), ("A", (None, "A")),
    ("93", (93, None)), ("92.5/A-", (Decimal("92.5"), "A-")), ("A/93", None), ("", None),
])
def test_mark(raw, expected):
    assert normalize(raw, "mark") == expected


@pytest.mark.parametrize("raw,expected", [
    ("1.0/1.0", (Decimal("1.0"), Decimal("1.0"))),
    ("1.0 / 0.5", (Decimal("1.0"), Decimal("0.5"))),
    ("0.5", (Decimal("0.5"), None)),
    ("1.0/", None),
])
def test_credit(raw, expected):
    assert normalize(raw, "credit") == expected


def test_phone_and_zip():
    assert normalize("(555) 010-0199", "phone") == "5550100199"
    assert normalize("1-555-010-0199", "phone") == "5550100199"
    assert normalize("12345", "zip") == "12345"
    assert normalize("12345 6789", "zip") == "12345-6789"
    assert normalize("12345-6789", "zip") == "12345-6789"
    assert normalize("1234", "zip") is None


def test_raw_kept_alongside():
    n = normalize_with_raw("3.50", "decimal")
    assert n.raw == "3.50" and n.canonical == Decimal("3.5") and n.type == "decimal"


def test_comparison_key_falls_back_to_normalized_text_when_unparseable():
    assert comparison_key("  ??  ", "integer") == comparison_key("??", "integer")
    assert comparison_key("12", "integer") != comparison_key("13", "integer")


# ---- validate ----

def _row(name, final, credit, qp):
    return {"name": name, "final": final, "credit": credit, "quality_points": qp}


def _record(**over):
    rec = {
        "fields": {"transcript.cumulative_gpa": "3.200", "transcript.total_credits": "3.0"},
        "terms": [
            {"school_year": "2029-2030", "courses": [_row("A", "90/A", "1.0/1.0", "4.00"),
                                                      _row("B", "85/B", "1.0/1.0", "3.00")],
             "credits_total": "2.0/2.0", "quality_points_total": "7.00"},
            {"school_year": "2030-2031", "courses": [_row("C", "70/C", "1.0/1.0", "2.00")],
             "credits_total": "1.0/1.0", "quality_points_total": "2.00"},
        ],
        "tests": [{"test": "T", "scores": {"english": "20", "math": "22", "reading": "19", "science": "21",
                                            "composite": "21"}}],
    }
    rec.update(over)
    return DocumentRecord.model_validate(rec)


def _by_result(checks):
    out = {}
    for c in checks:
        out.setdefault(c["result"], []).append(c["id"])
    return out


def test_validate_all_pass_and_lists_every_check():
    # GPA: (7.00 + 2.00) / 3.0 = 3.0; written 3.200 would fail, so fix the fixture value for this case
    rec = _record(fields={"transcript.cumulative_gpa": "3.000", "transcript.total_credits": "3.0",
                          "certification.reported_gpa": "3.00"})
    out, checks = validate_record(rec)
    ids = {c["id"] for c in checks}
    assert ids == {"terms[0].credits_sum", "terms[0].qp_sum", "terms[0].courses[0].final_present",
                   "terms[0].courses[1].final_present", "terms[1].credits_sum", "terms[1].qp_sum",
                   "terms[1].courses[0].final_present", "cumulative_gpa", "reported_gpa", "total_credits",
                   "tests[0].composite"}
    assert {c["result"] for c in checks} == {"pass"}
    assert not any(r.needs_review for r in _all_readings(out))

    rec.fields["certification.reported_gpa"].value = "3.14"
    out, checks = validate_record(rec)
    assert {c["id"] for c in checks if c["result"] == "fail"} == {"reported_gpa"}
    assert out.fields["certification.reported_gpa"].needs_review


def _all_readings(rec):
    return flatten(rec).values()


def test_validate_failures_flag_only_involved_fields():
    rec = _record()  # written GPA 3.200 vs computed 3.0 -> fail
    rec.terms[0].quality_points_total.value = "8.00"  # rows sum to 7.00
    rec.tests[0].scores["composite"].value = "25"  # mean(20,22,19,21)=20.5
    out, checks = validate_record(rec)
    fails = {c["id"] for c in checks if c["result"] == "fail"}
    assert fails == {"terms[0].qp_sum", "cumulative_gpa", "tests[0].composite"}
    flagged = {p for p, r in flatten(out).items() if r.needs_review}
    t0, t1 = "terms[20292030]", "terms[20302031]"
    assert flagged == {
        f"{t0}.quality_points_total", f"{t0}.courses[a].quality_points", f"{t0}.courses[b].quality_points",
        f"{t0}.credits_total", f"{t1}.credits_total", f"{t1}.quality_points_total",
        "fields.transcript.cumulative_gpa",
        *(f"tests[t@nodate].scores.{k}" for k in ("english", "math", "reading", "science", "composite")),
    }
    pass_checks = [c for c in checks if c["id"] == "total_credits"][0]
    assert pass_checks["result"] == "pass"


def test_validate_does_not_mutate_input():
    rec = _record()
    rec.terms[0].quality_points_total.value = "8.00"
    before = rec.model_dump()
    validate_record(rec)
    assert rec.model_dump() == before


def test_validate_skips_when_data_missing():
    rec = _record(fields={})
    rec.terms[1].credits_total.status = "blank"
    rec.terms[1].credits_total.value = None
    rec.tests[0].scores.pop("science")
    out, checks = validate_record(rec)
    by = _by_result(checks)
    assert set(by["skip"]) == {"terms[1].credits_sum", "cumulative_gpa", "reported_gpa", "total_credits",
                               "tests[0].composite"}
    assert "fail" not in by


def test_final_mark_required_when_credit_earned():
    rec = _record()
    rec.terms[0].courses[0].final.status = "blank"
    rec.terms[0].courses[0].final.value = None
    rec.terms[0].courses[1].credit.value = "1.0/0.0"
    rec.terms[0].courses[1].final.status = "blank"
    rec.terms[0].courses[1].final.value = None
    out, checks = validate_record(rec)
    res = {c["id"]: c["result"] for c in checks}
    assert res["terms[0].courses[0].final_present"] == "fail"
    assert res["terms[0].courses[1].final_present"] == "skip"
    assert out.terms[0].courses[0].final.needs_review and out.terms[0].courses[0].credit.needs_review
    assert not out.terms[0].courses[1].final.needs_review


def test_credit_sum_is_componentwise():
    rec = _record()
    rec.terms[0].courses[1].credit.value = "1.0/0.5"  # earned sums to 1.5, total says 2.0
    out, checks = validate_record(rec)
    res = {c["id"]: c["result"] for c in checks}
    assert res["terms[0].credits_sum"] == "fail"
    assert out.terms[0].credits_total.needs_review


def test_validation_checks_include_reading_provenance():
    rec = _record()
    row = rec.terms[0].courses[0]
    row.final.status, row.final.value = "blank", None
    row.final.page = 2
    row.credit.page, row.credit.evidence = 2, "Attempted 1.0 / Earned 1.0"

    _, checks = validate_record(rec)
    check = next(c for c in checks if c["id"] == "terms[0].courses[0].final_present")
    base = "terms[20292030].courses[a]"
    assert check["result"] == "fail"
    assert check["fields"] == [f"{base}.final", f"{base}.credit"]
    assert check["evidence"] == [
        {"path": f"{base}.final", "page": 2, "evidence": None},
        {"path": f"{base}.credit", "page": 2, "evidence": "Attempted 1.0 / Earned 1.0"},
    ]


def test_validate_step_wraps_record_and_notes():
    rec = _record()
    rec.terms[0].quality_points_total.value = "8.00"
    ctx = Context(document=None, spec=RecordSpec(name="x", fields=[]))
    ctx.outputs["extract"] = StepResult(output=rec)
    res = validate(ctx, {"id": "v", "kind": "validate", "record_from": "extract"})
    assert isinstance(res.output, DocumentRecord) and res.output is not rec
    assert res.calls == [] and res.notes["failed"] >= 1
    assert res.notes["passed"] + res.notes["failed"] + res.notes["skipped"] == len(res.notes["checks"])
    assert not rec.terms[0].quality_points_total.needs_review
    assert res.output.terms[0].quality_points_total.needs_review


def test_dash_placeholder_reads_as_not_applicable():
    from dualpath.schema import Reading
    r = Reading.model_validate("--")
    assert (r.status, r.value) == ("not_applicable", None)


def test_month_name_dates():
    from dualpath.normalize import normalize
    assert normalize("Nov 5, 2026", "date") == normalize("11/05/2026", "date") == "2026-11-05"
    assert normalize("October 2026", "date") == normalize("10/2026", "date") == "2026-10"
    assert normalize("5 Sept 2026", "date") == "2026-09-05"
    assert normalize("Smarch 2026", "date") is None


@pytest.mark.parametrize("raw", ["TERM 2425", "24/25", "Fall 2024", "2024–2025"])
def test_academic_year(raw):
    assert normalize(raw, "school_year") == "2024-2025"


def test_academic_year_requires_a_consecutive_range_or_fall_year():
    for raw in ("Mathematics", "24/27", "2024", "YYYY-YYYY"):
        assert normalize(raw, "school_year") is None


def test_partial_subject_block_skips_incomplete_and_cumulative_arithmetic():
    rec = _record()
    term = rec.terms[0]
    term.school_year.value = None
    term.school_year.status = "blank"
    term.label.value = "Mathematics"
    term.courses.pop()
    term.courses[0].quality_points.value = None
    term.courses[0].quality_points.status = "blank"
    term.courses.append(type(term.courses[0]).model_validate({"name": "Geometry", "final": "IP"}))
    _, checks = validate_record(rec)
    results = {check["id"]: check["result"] for check in checks}
    assert results["terms[0].qp_sum"] == "skip"
    assert results["cumulative_gpa"] == results["total_credits"] == "skip"


@pytest.mark.parametrize("raw", ["2024-04-00", "04/00/2024", "April 0, 2024"])
def test_date_rejects_day_zero(raw):
    assert normalize(raw, "date") is None
