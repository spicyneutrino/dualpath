"""Scoring tests on invented data. Expected numbers were counted by hand from tests/fixtures/eval/*.json.

Ground truth (48 paths, 44 with status present):
  fields 8 (6 present; ssn redacted, phone blank; zip has needs_review), term 2029-2030: 5 term cells + 19 course
  cells, term 2030-2031: 5 + 4, one test: location + 6 scores. Non-present: ssn, phone, two term gpa cells.
Predicted "messy" (44 readings): renamed course (English 2), Geometry/Biology final+QP swapped, extra row
  (Study Hall), value in the redacted ssn, unknown path student.nickname, whole 2030-2031 term missing.
"""

import json
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

from dualpath.evaluate import (METRICS_MD, _view_metrics, align, evaluate_benchmark, score_run)
from dualpath.pipeline import PipelineRun
from dualpath.runtime import ROOT, CallRecord
from dualpath.schema import DocumentRecord, RecordSpec, flatten

FIX = Path(__file__).parent / "fixtures" / "eval"
SPEC = RecordSpec.load(ROOT / "schemas" / "dual_credit_packet.yaml")
GT_DICT = json.loads((FIX / "ground_truth.json").read_text())
MESSY = json.loads((FIX / "pred_messy.json").read_text())
GT = DocumentRecord.model_validate(GT_DICT)

T1 = "terms[20292030]"
T2 = "terms[20302031]"
TEST = "tests[collegereadinessexam@032030]"


def run_json(pipeline, record, repeat=0, steps=None, calls=None, config=None, final="extract", error=None):
    run = PipelineRun(pipeline=pipeline, document_id="doc1", document_sha256="0" * 8,
                      config=config or {"name": pipeline, "steps": [{"id": final, "kind": "llm_extract"}]},
                      started_at="2026-01-01T00:00:00+00:00", repeat=repeat, final_step=final,
                      steps=steps or {final: {"kind": "llm_extract", "notes": {}, "latency_ms": 0.0, "cost_usd": 0.0}},
                      calls=[asdict(c) for c in calls or []], record=record, error=error)
    return asdict(run)


def counts(pred_dict, gt=GT, view="all"):
    run = run_json("p", pred_dict)
    res = score_run(run, gt, SPEC, pages=4)
    return _view_metrics(res.counts[view]), {r["path"]: r for r in res.rows}


def test_alignment_of_gt_with_itself_reproduces_flatten():
    al = align(GT, GT)
    assert {p.path for p in al.pairs} == set(flatten(GT))
    assert len(al.pairs) == 48 and all(p.kind == "gt" and not p.row_missing for p in al.pairs)
    assert al.gt_rows and al.matched_rows == len(al.gt_rows) == al.pred_rows == 5


def test_prediction_identical_to_gt_is_all_correct():
    m, rows = counts(GT_DICT)
    assert all(r["field_correct"] for r in rows.values())
    for k in ("exact_accuracy", "normalized_accuracy", "status_accuracy", "critical_accuracy",
              "document_success_rate", "missing_precision", "missing_recall", "course_row_recall",
              "course_row_precision", "row_association_accuracy", "cell_accuracy", "test_score_accuracy",
              "provenance_accuracy"):
        assert m[k] == 1.0, k
    assert m["hallucination_count"] == 0 and m["hallucination_rate"] == 0.0
    assert m["redacted_hallucination_rate"] == 0.0
    assert m["unresolved_rate"] == pytest.approx(1 / 48)  # only zip carries needs_review


def test_messy_prediction_per_path_error_classes():
    _, rows = counts(MESSY)
    cls = {p: r["error_class"] for p, r in rows.items()}
    expect = {
        "fields.student.first_name": "normalization_only",   # jordan vs Jordan
        "fields.application.student_signature_present": "normalization_only",  # yes vs true
        "fields.transcript.cumulative_gpa": "normalization_only",  # 3.2 vs 3.200
        "fields.student.last_name": "correct",
        "fields.student.phone": "correct",
        "fields.student.zip": "wrong_value",
        "fields.student.ssn": "redacted_hallucination",
        "fields.student.nickname": "unknown_path",
        f"{T1}.courses[englishii].name": "wrong_value",       # renamed course still aligned
        f"{T1}.courses[englishii].final": "correct",
        f"{T1}.courses[geometry].name": "correct",
        f"{T1}.courses[geometry].final": "wrong_value",       # swapped with Biology
        f"{T1}.courses[geometry].quality_points": "wrong_value",
        f"{T1}.courses[biology].final": "wrong_value",
        f"{T1}.courses[biology].quality_points": "wrong_value",
        f"{T1}.courses[arti].final": "correct",
        f"{T1}.gpa": "correct",                               # blank vs blank
        "extra::" + f"{T1}.courses[studyhall].name": "extra_row",
        f"{T2}.label": "missing_row",
        f"{T2}.gpa": "missing_row",
        f"{T2}.courses[chemistry].final": "missing_row",
        f"{TEST}.location": "correct",
        f"{TEST}.scores.percentile": "wrong_value",
        f"{TEST}.scores.composite": "correct",
    }
    for path, want in expect.items():
        assert cls[path] == want, path
    assert rows[f"{T1}.courses[englishii].name"]["critical"] is True
    assert rows[f"{TEST}.scores.percentile"]["critical"] is False


def test_messy_prediction_metrics_all_view():
    m, _ = counts(MESSY)
    c = m["counts"]
    assert (c["present_den"], c["exact_num"], c["norm_num"]) == (44, 26, 29)
    assert m["exact_accuracy"] == pytest.approx(26 / 44)
    assert m["normalized_accuracy"] == pytest.approx(29 / 44)
    assert m["status_accuracy"] == pytest.approx(38 / 48)
    assert m["critical_accuracy"] == pytest.approx(20 / 27)
    assert m["document_success_rate"] == 0.0
    # missing class = ssn, phone, 2 gpa cells. tp: phone, gpa1, gpa2. fp: 8 present cells of the missing term.
    # fn: ssn (value given although redacted).
    assert m["missing_precision"] == pytest.approx(3 / 11)
    assert m["missing_recall"] == pytest.approx(3 / 4)
    # hallucinations: ssn, nickname, 4 values of the extra row; 42 predicted present values.
    assert m["hallucination_count"] == 6 and m["hallucination_rate"] == pytest.approx(6 / 42)
    assert m["redacted_hallucination_count"] == 1 and m["redacted_hallucination_rate"] == 1.0
    # GT rows: English II, Geometry, Biology, Art I, Chemistry; 4 matched. Only Art I is fully right.
    assert m["course_row_recall"] == pytest.approx(4 / 5)
    assert m["course_row_precision"] == pytest.approx(4 / 5)
    assert m["row_association_accuracy"] == pytest.approx(1 / 5)
    assert m["cell_accuracy"] == pytest.approx(18 / 31)
    assert m["test_score_accuracy"] == pytest.approx(5 / 6)
    assert m["provenance_accuracy"] == pytest.approx(5 / 6)  # gpa page 2 vs 3
    assert m["unresolved_rate"] == pytest.approx(3 / 44)  # first_name alternatives, zip, Geometry final


def test_messy_prediction_metrics_excluding_needs_review():
    m, _ = counts(MESSY, view="excluding_needs_review")
    c = m["counts"]
    assert (c["all_den"], c["present_den"], c["norm_num"]) == (47, 43, 29)  # zip dropped
    assert m["status_accuracy"] == pytest.approx(37 / 47)
    assert m["provenance_accuracy"] == pytest.approx(4 / 5)
    assert m["hallucination_rate"] == pytest.approx(6 / 41)
    assert m["unresolved_rate"] == pytest.approx(2 / 43)


def test_zero_denominators_are_null():
    gt = DocumentRecord.model_validate({"fields": {"student.email": "a@example.org"}})
    m, _ = counts({"fields": {"student.email": "a@example.org"}}, gt=gt)
    for k in ("critical_accuracy", "document_success_rate", "missing_precision", "missing_recall",
              "redacted_hallucination_rate", "course_row_recall", "course_row_precision",
              "row_association_accuracy", "cell_accuracy", "test_score_accuracy", "provenance_accuracy"):
        assert m[k] is None, k
    assert m["exact_accuracy"] == 1.0 and m["hallucination_rate"] == 0.0


def test_term_alignment_by_start_year_formats():
    gt = DocumentRecord.model_validate({"terms": [
        {"school_year": "2029-2030", "grade_level": "10"}, {"label": "Fall 2030", "grade_level": "11"}]})
    pred = DocumentRecord.model_validate({"terms": [
        {"label": "Grade 11 30/31", "grade_level": "11"}, {"school_year": "29/30", "grade_level": "10"}]})
    al = align(gt, pred)
    gl = {p.path: p.pred.value for p in al.pairs if p.path.endswith("grade_level")}
    assert gl == {"terms[20292030].grade_level": "10", "terms[fall2030].grade_level": "11"}


# ---- pipelines: cost, repeats, consensus, text-only, failures ----

def _calls():
    return [
        CallRecord(stage="extract", provider="bedrock", model="us.amazon.nova-lite-v1:0", request_sha="a",
                   input_tokens=10000, output_tokens=2000, cost_usd=0.00108, latency_ms=1000.0, retries=1),
        CallRecord(stage="extract", provider="bedrock", model="us.amazon.nova-lite-v1:0", request_sha="b",
                   cache_hit=True, input_tokens=5000, output_tokens=1000, latency_ms=400.0),
        CallRecord(stage="ocr", provider="local", model="tesseract", request_sha="c", latency_ms=200.0),
    ]


def _bench(tmp_path):
    msg1 = json.loads(json.dumps(MESSY))
    msg1["fields"]["application.graduation_year"]["value"] = "2032"
    a, b, final = (json.loads(json.dumps(GT_DICT)) for _ in range(3))
    a["fields"]["application.graduation_year"]["value"] = "2032"
    b["fields"]["student.first_name"]["value"] = "Jordon"
    final["fields"]["student.last_name"]["value"] = "Rivero"
    vote_cfg = {"name": "vote", "steps": [{"id": "a", "kind": "llm_extract"}, {"id": "b", "kind": "llm_extract"},
                                         {"id": "vote", "kind": "vote", "records_from": ["a", "b"]}]}
    node = lambda notes: {"kind": "x", "notes": notes, "latency_ms": 0.0, "cost_usd": 0.0}  # noqa: E731
    pages = [{"page": 1, "text": "Jor dan Rivera 2031 true 12345"}, {"page": 3, "text": "GPA 3.200"}]
    runs = [
        run_json("clean", GT_DICT, calls=_calls(), steps={"extract": {
            "kind": "llm_extract", "notes": {}, "latency_ms": 1200.0, "cost_usd": 0.00108}}),
        run_json("messy", MESSY, repeat=0),
        run_json("messy", msg1, repeat=1),
        run_json("vote", final, final="vote", config=vote_cfg,
                 steps={"a": node({"record": a}), "b": node({"record": b}), "vote": node({})}),
        run_json("ocr", None, final="ocr", steps={"ocr": node({"text_pages": pages})}),
        run_json("broken", None, error="step extract (llm_extract): ValueError: boom"),
    ]
    results = tmp_path / "results"
    for r in runs:
        p = results / "fixture" / "runs" / "doc1" / f"{r['pipeline']}__r{r['repeat']}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(r))
    cfg = {"name": "fixture", "spec": str(ROOT / "schemas" / "dual_credit_packet.yaml"),
           "documents": [{"id": "doc1", "path": "nowhere", "ground_truth": str(FIX / "ground_truth.json"),
                          "pages": 4}],
           "pipelines": [{"name": n} for n in ("clean", "messy", "vote", "ocr", "broken", "unrun")]}
    cfg_path = tmp_path / "bench.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg))
    return cfg_path, results


@pytest.fixture(scope="module")
def evaluated(tmp_path_factory):
    cfg_path, results = _bench(tmp_path_factory.mktemp("bench"))
    out = evaluate_benchmark(cfg_path, results_dir=results)
    return out, json.loads((out / "metrics.json").read_text()), cfg_path, results


def test_outputs_written(evaluated):
    out, metrics, *_ = evaluated
    assert (out / "METRICS.md").read_text() == METRICS_MD
    rows = [json.loads(line) for line in (out / "fields.jsonl").read_text().splitlines()]
    assert {"doc", "pipeline", "repeat", "path", "gt_raw", "gt_status", "pred_raw", "pred_status",
            "exact_correct", "normalized_correct", "status_correct", "critical", "error_class"} <= set(rows[0])
    assert not any(k.startswith("_") for r in rows for k in r)
    assert metrics["n_documents"] == 1 and metrics["document_pages"] == {"doc1": 4}
    assert metrics["pipelines_without_runs"] == ["unrun"]


def test_repeat_consistency_and_run_accuracy(evaluated):
    p = evaluated[1]["pipelines"]["messy"]
    assert p["repeats"] == 2 and p["n_runs"] == 2
    # r1 differs from r0 only in graduation_year: 47 of 48 GT fields identical across repeats
    assert p["consistency"]["consistent_fields"] == 47 and p["consistency"]["compared_fields"] == 48
    assert p["consistency"]["consistency_rate"] == pytest.approx(47 / 48)
    acc = p["consistency"]["run_accuracy"]  # r0 29/44, r1 28/44
    assert acc["mean"] == pytest.approx(28.5 / 44) and acc["min"] == pytest.approx(28 / 44)
    assert acc["max"] == pytest.approx(29 / 44)
    assert p["all"]["document_success_rate"] == 0.0
    assert p["cost"]["cost_per_correct_document_usd"] is None  # no successful run


def test_single_repeat_has_null_consistency(evaluated):
    assert evaluated[1]["pipelines"]["clean"]["consistency"]["consistency_rate"] is None


def test_cost_and_latency(evaluated):
    p = evaluated[1]["pipelines"]["clean"]
    c = p["cost"]
    # new call 10000 in + 2000 out = 0.00108; cache hit 5000 in + 1000 out re-priced = 0.00054
    assert c["mean_new_cost_usd"] == pytest.approx(0.00108)
    assert c["mean_cost_incl_cache_usd"] == pytest.approx(0.00162)
    assert c["mean_api_calls"] == 1 and c["mean_cached_calls"] == 1 and c["total_retries"] == 1
    assert c["mean_input_tokens"] == 10000 and c["mean_output_tokens"] == 2000
    assert c["cost_per_page_usd"] == pytest.approx(0.00162 / 4)
    assert c["cost_per_correct_field_usd"] == pytest.approx(0.00162 / 44)
    assert c["cost_per_correct_document_usd"] == pytest.approx(0.00162)
    lat = p["latency"]
    assert lat["mean_ms"] == 1200.0 and lat["mean_incl_cache_ms"] == 1600.0
    assert lat["per_step_mean_ms"] == {"extract": 1200.0} and "parallel" in lat["note"]


def test_consensus_counts(evaluated):
    r = evaluated[1]["pipelines"]["vote"]["reconcile"]
    # a is wrong on graduation_year, b on first_name, the final on last_name (inputs agree there).
    assert r["disagreements"] == 2 and r["resolved_correct"] == 2
    assert r["per_input"] == {"a": {"errors_fixed": 1, "errors_introduced": 1},
                              "b": {"errors_fixed": 1, "errors_introduced": 1}}
    assert evaluated[1]["pipelines"]["clean"]["reconcile"] is None


def test_text_only_extractor_reports_ocr_recall_not_field_metrics(evaluated):
    p = evaluated[1]["pipelines"]["ocr"]
    assert p["field_extractor"] is False and p["all"] is None and p["consistency"] is None
    # Whitespace-insensitive hits: Jordan, Rivera, 2031, true, 12345 (page 1), 3.200 (page 3), and "20"
    # (english score) inside "2031". 44 GT present values.
    assert p["ocr"]["found"] == 7 and p["ocr"]["total"] == 44
    assert p["ocr"]["ocr_value_recall"] == pytest.approx(7 / 44)
    assert p["ocr"]["per_page"]["1"]["recall"] == 1.0 and p["ocr"]["per_page"]["3"]["recall"] == 1.0
    assert p["schema_valid_rate"] == 1.0


def test_failed_run_scores_as_empty_record(evaluated):
    p = evaluated[1]["pipelines"]["broken"]
    assert p["all"]["normalized_accuracy"] == 0.0 and p["all"]["status_accuracy"] == 0.0
    assert p["schema_valid_rate"] == 0.0 and p["errors"] == ["step extract (llm_extract): ValueError: boom"]
    assert p["all"]["hallucination_rate"] is None  # no predicted values


# ---- report ----

def test_pareto_frontier_handles_ties_and_missing_values():
    from dualpath.report import pareto
    pts = {"a": (0.9, 5.0), "b": (0.9, 5.0), "c": (0.8, 2.0), "d": (0.7, 3.0), "e": (None, 1.0), "f": (0.95, None),
           "g": (0.95, 9.0)}
    assert pareto(pts) == ["a", "b", "c", "g"]  # tie keeps both, d dominated by c, None excluded


def test_report_written(evaluated):
    from dualpath.report import write_report
    out, _, cfg_path, results = evaluated
    text = write_report(cfg_path, results_dir=results).read_text()
    assert "Measured on 1 document(s)" in text and "not a field extractor" in text
    assert "Frontier" in text and "Top field errors" in text
    for name in ("accuracy_vs_cost", "accuracy_vs_latency", "accuracy_vs_unresolved"):
        assert (out / f"{name}.png").stat().st_size > 0


def test_tag_groups_count_list_valued_tags_under_each_value():
    from types import SimpleNamespace
    from dualpath.evaluate import _tag_groups
    runs = [SimpleNamespace(doc="a"), SimpleNamespace(doc="b"), SimpleNamespace(doc="c")]
    docs = [{"id": "a", "tags": {"ops": ["blur", "jpeg"], "profile": "poor"}},
            {"id": "b", "tags": {"ops": ["jpeg"], "profile": "typical"}}, {"id": "c"}]
    g = _tag_groups(docs, runs)
    assert [r.doc for r in g["ops"]["jpeg"]] == ["a", "b"] and [r.doc for r in g["ops"]["blur"]] == ["a"]
    assert set(g["profile"]) == {"poor", "typical"} and "c" not in {r.doc for v in g["profile"].values() for r in v}


@pytest.mark.parametrize("label,year", [("TERM 2425 GR 08", "2024"), ("2526", "2025"),
                                        ("2627", "2026"), ("1290", None)])
def test_compact_year_falls_back_from_placeholder(label, year):
    gt = DocumentRecord.model_validate({"terms": [{"school_year": year or "2024"}]})
    pred = DocumentRecord.model_validate({"terms": [{"label": label, "school_year": "YYYY-YYYY"}]})
    assert (align(gt, pred).pairs[0].pred is not None) == (year is not None)


def test_reversed_semesters_align_by_season_and_course():
    terms = [
        {"school_year": "2024", "label": season + " 2024", "courses": [{"name": name}]}
        for season, name in [("Fall", "Biology"), ("Spring", "Algebra")]
    ]
    gt = DocumentRecord.model_validate({"terms": terms})
    m, _ = counts({"terms": terms[::-1]}, gt=gt)
    assert m["normalized_accuracy"] == m["strict_course_row_recall"] == 1


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("subject_year", [None, "2024", "2024-2028"])
def test_subject_grouping_recovers_courses_and_separates_hallucinations(reverse, subject_year):
    course = {"name": "Algebra", "final": "A", "credit": {"status": "blank"}}
    years = {"school_year": "2024", "courses": [course]}
    subjects = {"label": "Mathematics", "school_year": subject_year, "courses": [course]}
    ground, predicted = (subjects, years) if reverse else (years, subjects)
    gt = DocumentRecord.model_validate({"terms": [ground]})
    pred = {"terms": [{**predicted, "courses": [
        {**course, "credit": "1", "final": "B"}, {"name": "Ceramics"}, course,
    ]}]}
    m, rows = counts(pred, gt=gt)
    assert m["strict_course_row_recall"] == 0
    assert m["course_row_recall"] == 1
    assert m["counts"]["layout_mismatch_courses"] == 1
    assert m["counts"]["structural_extra_values"] == (2 if reverse else 3)  # duplicate, plus any heading
    assert m["counts"]["unsupported_hallucination_count"] == 2  # blank credit and Ceramics
    assert any(r["term_grouping_mismatch"] and r["error_class"] == "wrong_value" for r in rows.values())
