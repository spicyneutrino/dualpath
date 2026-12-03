import json
import shutil
from pathlib import Path

import pymupdf
import pytest

from dualpath import rules
from dualpath.domain import FieldValue, SourceRecord
from dualpath.extractors.adapters import FIXTURE_STAMP, FixtureExtractor
from dualpath.schema import DocumentRecord, RecordSpec
from dualpath.workflow import PROGRAM_PATH, build_service, demo_upload, derive_program_type

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "data/synthetic/v1"
needs_dataset = pytest.mark.skipif(
    not (DATASET / "dataset.json").exists() or shutil.which("tesseract") is None,
    reason="needs the synthetic dataset and tesseract",
)


def rec(label: str) -> SourceRecord:
    return SourceRecord(document_id=f"d-{label}", label=label, method="x", record=DocumentRecord())


def test_program_type_is_derived_from_the_form_type_and_tagged_as_classifier():
    out = derive_program_type({}, [rec("application_cte"), rec("transcript")])
    value = out[PROGRAM_PATH]
    assert (value.raw, value.state) == ("cte", "present")
    assert value.evidence[0].method == "classifier"


def test_a_present_reading_is_never_overwritten():
    have = {PROGRAM_PATH: FieldValue(path=PROGRAM_PATH, raw="Academic", state="present")}
    assert derive_program_type(have, [rec("application_cte")]) is have


def test_a_missing_reading_is_replaced_by_the_derived_one():
    have = {PROGRAM_PATH: FieldValue(path=PROGRAM_PATH, state="missing")}
    assert derive_program_type(have, [rec("application_academic")])[PROGRAM_PATH].raw == "academic"


@pytest.mark.parametrize("labels", [["application_academic", "application_cte"], ["transcript"], []])
def test_nothing_is_derived_when_the_form_type_is_ambiguous_or_absent(labels):
    assert PROGRAM_PATH not in derive_program_type({}, [rec(label) for label in labels])


@needs_dataset
def test_demo_upload_is_stamped_and_resolves_to_dev_ground_truth(tmp_path):
    data = demo_upload(DATASET, "S0017-clean_scan")
    path = tmp_path / "packet.pdf"
    path.write_bytes(data)
    with pymupdf.open(path) as pdf:
        assert pdf.metadata["subject"] == f"{FIXTURE_STAMP}S0017-clean_scan"
        pages = len(pdf)
    from dualpath.documents import load
    spec = RecordSpec.load(ROOT / "schemas/synthetic_packet.yaml")
    result = FixtureExtractor(DATASET).extract(load(path), [2], "transcript", spec)
    assert not result.notes.get("error") and result.notes["fixture"] is True and result.record.terms
    assert pages == 3


def test_a_stamp_naming_an_eval_packet_or_the_wrong_page_count_is_refused(tmp_path):
    from dualpath.documents import load
    manifest = {"variants": [], "packets": [
        {"packet_id": "invented-eval", "split": "eval-familiar", "n_pages": 3},
        {"packet_id": "invented-dev", "split": "dev", "n_pages": 3},
    ]}
    (tmp_path / "dataset.json").write_text(json.dumps(manifest))
    fixture = FixtureExtractor(tmp_path)
    spec = RecordSpec.load(ROOT / "schemas/synthetic_packet.yaml")
    pdf = pymupdf.open()
    for _ in range(3):
        pdf.new_page()
    pdf.set_metadata({"subject": f"{FIXTURE_STAMP}invented-eval"})
    path = tmp_path / "eval.pdf"
    pdf.save(path)
    result = fixture.extract(load(path), [1], "transcript", spec)
    assert result.notes["error"] and not result.record.terms
    pdf = pymupdf.open()
    pdf.new_page()
    pdf.set_metadata({"subject": f"{FIXTURE_STAMP}invented-dev"})
    wrong = tmp_path / "wrong.pdf"
    pdf.save(wrong)
    assert fixture.extract(load(wrong), [1], "transcript", spec).notes["error"]


@needs_dataset
def test_one_student_end_to_end_with_real_components(tmp_path):
    from dualpath.packet_pdf import build_packet_pdf, build_summary_pdf
    from dualpath.roster import read_roster
    spec = RecordSpec.load(ROOT / "schemas/synthetic_packet.yaml")
    roster = [r for f in ("gpa_roster.csv", "act_roster.csv") for r in read_roster(DATASET / "rosters" / f).rows]
    svc = build_service(tmp_path, spec, [FixtureExtractor(DATASET)],
                        rules.load_ruleset(ROOT / "examples/rules/synthetic_rules.yaml"), roster, mode="fixture")
    case = svc.create_case("S0017.pdf", demo_upload(DATASET, "S0017-clean_scan"), "counselor")
    case = svc.process_case(case.id, "counselor")

    assert [(d.label, d.pages) for d in case.documents] == [
        ("application_academic", [1]), ("transcript", [2]), ("act_report", [3])]
    assert case.roster_id == "s0017"
    blocking = [i for i in case.issues if i.severity == "blocking"]
    assert [(i.kind, i.path) for i in blocking] == [("conflict", "fields.student.date_of_birth")]
    outcomes = {r.rule_id: r.outcome for r in case.rules}
    assert outcomes["example_readiness"] == "met" and outcomes["example_gpa"] == "met"
    assert outcomes["example_credits"] == "not_met"
    assert outcomes["example_academic_prerequisite"] == "unknown"

    with pytest.raises(ValueError, match="unresolved blocking"):
        svc.approve(case.id, "counselor", "too early")

    value = case.values["fields.student.date_of_birth"]
    assert {c.raw for c in value.candidates} == {"02/26/2010", "02/27/2010"}
    case = svc.correct_value(case.id, value.path, "02/26/2010", "counselor", "matches the transcript on page 2")
    case = svc.approve(case.id, "counselor", "reviewed")
    assert case.status == "approved"

    correction = next(e for e in case.audit if e.kind == "correct")
    assert correction.old == value.raw and correction.new == "02/26/2010"
    assert correction.reason == "matches the transcript on page 2"

    summary = svc.review_summary(case.id)
    source = svc.blobs.get(next(e.detail["blob_key"] for e in case.audit if e.kind == "upload"))
    with pymupdf.open(stream=build_summary_pdf(summary)) as s, \
            pymupdf.open(stream=build_packet_pdf(summary, source, "S0017.pdf")) as p:
        assert "DRAFT" not in s[0].get_text()
        assert len(p) == len(s) + 3
