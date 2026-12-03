import pymupdf
import pytest

from dualpath.domain import AuditEvent, Candidate, FieldValue, RuleResult, SourceDocument
from dualpath.packet_pdf import build_packet_pdf, build_summary_pdf
from dualpath.service import ReviewIssue, ReviewSummary


def make_summary(**changes):
    return ReviewSummary(**({
        "case_id": "fictional-case-42",
        "status": "in_review",
        "extraction_mode": "real",
        "roster_id": None,
        "student": {},
        "documents": [],
        "values": {},
        "open_issues": [],
        "rules": [],
        "audit": [],
    } | changes))


def example_summary():
    name = FieldValue(path="fields.student.name", state="present", raw="Zoë 漢",
                      corrected=True, original_raw="Zoe Example")
    values = {name.path: name}
    for path, state, raw in [
        ("fields.application.program", "missing", None),
        ("fields.certification.signature", "redacted", None),
        ("terms[2026].courses[algebra].final", "unreadable", None),
        ("tests[act].scores.math", "conflicting", "21"),
    ]:
        values[path] = FieldValue(path=path, state=state, raw=raw)
    values["tests[act].scores.math"].candidates = [Candidate(raw="22 (alternate)")]
    return make_summary(
        roster_id="demo-roster-1",
        student={"name": name},
        values=values,
        documents=[SourceDocument(id="source-1", filename="demo.pdf", sha256="demo",
                                  label="application", pages=[1, 2])],
        open_issues=[ReviewIssue(index=0, kind="conflict", severity="blocking",
                                path="tests[act].scores.math", message="Conflicting score")],
        rules=[RuleResult(rule_id=outcome, title=f"Example rule {index}", outcome=outcome,
                          reason=f"Reason {index}", source=f"Fictional guide §{index}")
               for index, outcome in enumerate(("met", "not_met", "unknown", "needs_review"), 1)],
        audit=[AuditEvent(ts="2026-11-20T10:00:00Z", kind="correct", path=name.path,
                          actor="Counselor Example", old="Zoe Example", new="Zoë 漢",
                          reason="Confirmed spelling <from form> & roster")],
    )


def test_review_summary_includes_states_corrections_rules_and_audit():
    summary = example_summary()
    with pymupdf.open(stream=build_summary_pdf(summary)) as pdf:
        body = " ".join(page.get_text() for page in pdf)
        for page in pdf:
            assert page.rect == pymupdf.Rect(0, 0, 612, 792)
            assert "fictional-case-42" in page.get_text()
            assert "in_review" in page.get_text()
    for expected in (
        "DRAFT, not approved", "Matched", "demo-roster-1", "application", "1, 2",
        "present", "missing", "redacted", "unreadable", "conflicting", "22 (alternate)",
        "Corrected", "Zoe Example", "Zoë 漢", "Counselor Example", "Confirmed spelling <from form> & roster",
        "OPEN ISSUES", "blocking", "Conflicting score", "met", "not_met",
        "unknown — Undetermined", "needs_review — Review required",
        "AUDIT TRAIL", "2026-11-20T10:00:00Z", "correct", "Zoe Example → Zoë 漢",
    ):
        assert expected in body
    for index in range(1, 5):
        assert f"Fictional guide §{index}" in body
        assert f"Reason {index}" in body


def test_empty_approved_summary():
    with pymupdf.open(stream=build_summary_pdf(make_summary(status="approved"))) as pdf:
        body = pdf[0].get_text()
        assert len(pdf) == 1
        assert "approved" in body
        assert "DRAFT" not in body
        assert "Unmatched" in body
        assert "(none)" in body


def test_unsupported_unicode_is_visible():
    path = "fields.student.name"
    summary = make_summary(values={path: FieldValue(path=path, raw="Fictional 😀", state="present")})
    with pymupdf.open(stream=build_summary_pdf(summary)) as pdf:
        assert "Fictional [U+1F600]" in pdf[0].get_text()


def test_value_table_paginates_without_losing_content():
    token = "Ab0123456789" * 350
    values = {f"fields.application.item{index:03}": FieldValue(
        path=f"fields.application.item{index:03}", state="present", raw=f"Value-{index:03}",
    ) for index in range(205)}
    values["fields.application.long"] = FieldValue(path="fields.application.long", state="present", raw=token)
    with pymupdf.open(stream=build_summary_pdf(make_summary(values=values))) as pdf:
        assert len(pdf) > 4
        pages = [page.get_text() for page in pdf]
        for index, page in enumerate(pages, 1):
            assert f"Page {index} of {len(pdf)}\n" in page
        body = "".join(pages)
        for index in range(205):
            assert body.count(f"Value-{index:03}") == 1
        long_lines = [line for page in pages for line in page.splitlines()
                      if line and set(line) <= set(token)]
        assert "".join(long_lines) == token


@pytest.mark.parametrize("kind, count", [("pdf", 3), ("png", 1), ("jpeg", 1), ("corrupt", 1), ("empty", 1)])
def test_packet_appends_stamped_source_pages(kind, count):
    with pymupdf.open() as source_pdf:
        for number in range(1, 4):
            page = source_pdf.new_page(width=200, height=120)
            if number != 2:
                page.insert_text((10, 25), f"Fictional source page {number}")
        if kind == "pdf":
            source = source_pdf.tobytes()
        elif kind in {"png", "jpeg"}:
            source = source_pdf[0].get_pixmap().tobytes(kind)
        elif kind == "corrupt":
            source = b"%PDF-1.7\nunreadable source"
        else:
            source = b""

    summary = example_summary().model_copy(update={"status": "approved"})
    with pymupdf.open(stream=build_summary_pdf(summary)) as standalone:
        with pymupdf.open(stream=build_packet_pdf(summary, source, f"upload.{kind}")) as packet:
            assert len(packet) == len(standalone) + count
            for index in range(len(standalone)):
                assert packet[index].get_text() == standalone[index].get_text()
                assert "DRAFT" not in packet[index].get_text()
            for number in range(1, count + 1):
                page = packet[len(standalone) + number - 1]
                assert f"Source upload.{kind} p.{number}" in page.get_text()
                if kind == "pdf" and number != 2:
                    assert f"Fictional source page {number}" in page.get_text()
                elif kind in {"png", "jpeg"}:
                    assert page.get_images()
                elif kind in {"corrupt", "empty"}:
                    assert "Source unreadable" in page.get_text()


def test_corrected_value_still_lists_the_readings_that_were_in_dispute():
    from dualpath.domain import Candidate, FieldValue
    from dualpath.packet_pdf import _value_row
    field = FieldValue(path="fields.student.date_of_birth", raw="02/26/2010", state="present", corrected=True,
                       original_raw="02/26/2010",
                       candidates=[Candidate(raw="02/26/2010"), Candidate(raw="02/27/2010")])
    _, details, _ = _value_row(field.path, field, None)
    assert "02/27/2010" in details


def test_large_scan_export_fits_budget_with_all_source_pages():
    import random

    with pymupdf.open() as source:
        noise = random.Random(17).randbytes(1800 * 2200)
        scan = pymupdf.Pixmap(pymupdf.csGRAY, 1800, 2200, noise, False)
        for number in range(2):
            page = source.new_page(width=432, height=528)
            page.insert_image(page.rect, pixmap=scan)
            page.insert_text((12, 40), f"Fictional source {number + 1}")
        raw = source.tobytes(deflate=True)

    summary = make_summary()
    limit = 3_000_000
    assert len(build_packet_pdf(summary, raw, "scan.pdf")) > limit
    compact = build_packet_pdf(summary, raw, "scan.pdf", max_bytes=limit)
    assert len(compact) <= limit
    with pymupdf.open(stream=compact) as pdf:
        assert len(pdf) == 3
        for number, page in enumerate(list(pdf)[1:], 1):
            assert f"Fictional source {number}" in page.get_text()
            assert page.get_images()
