"""Every registered template, for several students: the ground truth must equal what the page shows."""

import re

import pymupdf
import pytest

from dualpath.normalize import normalize
from dualpath.schema import RecordSpec, flatten
from dualpath.synth.records import make_student
from dualpath.synth.render import BANNER, _get
from dualpath.synth.templates import discover, render

SPEC = RecordSpec.load("schemas/synthetic_packet.yaml")
STUDENTS = [make_student(i, 2026) for i in range(8)]


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


@pytest.mark.parametrize("tid", sorted(discover()))
def test_ground_truth_matches_page(tid):
    for k, s in enumerate(STUDENTS):
        doc = render(tid, s, seed=k)
        pdf = pymupdf.open(stream=doc.finish())
        rec = doc.gt.record
        assert doc.gt.boxes, f"{tid}: no ground truth recorded"
        for n, page in enumerate(pdf, 1):
            assert BANNER in page.get_text(), f"{tid} page {n} lacks the synthetic banner"
            assert page.rect.width in (612, 595, 792, 842, 1008)
        texts = {n: page.get_text() for n, page in enumerate(pdf, 1)}
        for b in doc.gt.boxes:
            r = _get(rec, b.locator)
            assert r is not None and r.page == b.page
            x0, y0, x1, y1 = b.rect
            assert x0 < x1 and y0 < y1 and 0 <= x0 and x1 <= pdf[b.page - 1].rect.width + 1, (tid, b)
            if r.status == "present" and b.mode in ("typed", "composite"):
                clip = pymupdf.Rect(x0 - 1.5, y0 - 1.5, x1 + 1.5, y1 + 1.5)
                shown = _norm(pdf[b.page - 1].get_text("text", clip=clip))
                parts = r.value.split("/") if b.mode == "composite" else [r.value]
                assert all(_norm(v) in shown for v in parts), (tid, b.locator, r.value, shown)
            if r.status == "present" and b.mode == "handwritten":
                assert _norm(r.value) not in _norm(pdf[b.page - 1].get_text("text", clip=pymupdf.Rect(*b.rect))), \
                    (tid, b.locator, "handwriting must not have a text layer")
            if r.status == "redacted" and b.mode == "redaction":
                assert r.value is None
        for path, reading in flatten(rec).items():
            if reading.status == "present" and reading.value is not None:
                col = path.rsplit(".", 1)[-1]
                t = SPEC.type_of(path)
                if t in ("date", "mark", "credit", "decimal", "integer", "bool"):
                    assert normalize(reading.value, t) is not None, (tid, path, reading.value, t)
        sensitive = [s.ssn] + ([s.dob] if "student.date_of_birth" in s.scenario.redacted else [])
        for v in sensitive:
            assert all(v not in t for t in texts.values()), (tid, "redacted value leaked into the text layer")


def test_render_is_deterministic():
    for tid in sorted(discover()):
        a = render(tid, STUDENTS[0], seed=3).gt.record.model_dump()
        b = render(tid, STUDENTS[0], seed=3).gt.record.model_dump()
        assert a == b, tid


@pytest.mark.parametrize("tid", sorted(discover()))
def test_printed_numbers_are_internally_consistent(tid):
    """The repo's deterministic validator must find no arithmetic failure in any rendered ground truth.
    final_present is excluded: in-progress rows legitimately print attempted credit without a final mark."""
    from dualpath.normalize import validate_record
    passed = 0
    for k, s in enumerate(STUDENTS):
        rec = render(tid, s, seed=k).gt.record
        # cumulative checks need every term's totals; the in-progress term has none, so check completed terms
        rec.terms = [t for t in rec.terms if any(c.final.status == "present" for c in t.courses)]
        _, checks = validate_record(rec)
        failed = [c for c in checks if c["result"] == "fail" and not c["id"].endswith("final_present")]
        assert not failed, (tid, s.student_id, failed)
        passed += sum(c["result"] == "pass" and c["id"] in ("cumulative_gpa", "total_credits") for c in checks)
    if tid.startswith(("T1", "T4")):  # templates printing term QP and credit totals plus cumulative values
        assert passed >= 8, (tid, "cumulative checks never ran")
