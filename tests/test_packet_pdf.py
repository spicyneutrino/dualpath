import pymupdf
import pytest

from dualpath.domain import AuditEvent, Candidate, Evidence, FieldValue, FollowUp, RuleResult, SourceDocument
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
    values["fields.application.term_requested"] = FieldValue(
        path="fields.application.term_requested", state="present", raw="Spring 2027",
        evidence=[Evidence(document_id="source-1", page=1)],
    )
    act_path = "tests[act@202609].scores.composite"
    values[act_path] = FieldValue(path=act_path, state="present", raw="26")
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
    for expected in (
        "Draft, not approved", "Matched", "demo-roster-1", "Application", "1, 2",
        "Term requested", "Spring 2027", "Application · p. 1", "ACT scores · Sep 2026", "Composite",
        "Conflicting readings", "22 (alternate)", "Field corrected", "Zoë 漢",
        "Counselor Example", "Confirmed spelling <from form> & roster",
        "Open review items", "Blocking", "Conflicting score", "ACT math",
        "Met", "Not met", "Undetermined", "Needs review",
        "Counselor activity", "Nov 20, 2026 · 10:00 UTC", "Zoe Example → Zoë 漢",
    ):
        assert expected in body
    for hidden in ("fields.", "tests[", "terms[", "redacted", "unreadable"):
        assert hidden not in body
    for index in range(1, 5):
        assert f"Fictional guide §{index}" in body
        assert f"Reason {index}" in body


def test_gpa_and_test_attempts_have_separate_sections_and_keep_sources():
    entries = [
        ("fields.transcript.cumulative_gpa", "3.48", "transcript", 2),
        ("fields.transcript.weighted_gpa", "3.82", "transcript", 2),
        ("fields.certification.reported_gpa", "3.50", "application", 1),
        ("tests[act@20260912].scores.english", "24", "act", 3),
        ("tests[act@20260912].scores.composite", "26", "act", 3),
        ("tests[act@202608].scores.composite", "22", "roster", None),
        ("tests[accuplacer].scores.qas", "255", "accuplacer", 4),
    ]
    values = {path: FieldValue(path=path, raw=raw, state="present",
                              evidence=[Evidence(document_id=source, page=page, method=source)])
              for path, raw, source, page in entries}
    docs = [SourceDocument(id=id_, label=label, pages=[page], filename="fictional.pdf", sha256="fictional")
            for id_, label, page in [("application", "application_academic", 1),
                                     ("transcript", "transcript", 2), ("act", "act_report", 3),
                                     ("accuplacer", "accuplacer_report", 4)]]
    with pymupdf.open(stream=build_summary_pdf(make_summary(values=values, documents=docs))) as pdf:
        first = pdf[0]
        gpa_heading = first.search_for("GPA")[0]
        score_heading = first.search_for("ACT scores · Sep 12, 2026")[0]
        assert abs(gpa_heading.y0 - score_heading.y0) < 2
        assert gpa_heading.x1 < score_heading.x0
        assert "Documents on file" in first.get_text()
        body = "\n".join(page.get_text() for page in pdf)
    gpa = body[body.index("\nGPA\n"):body.index("ACT scores · Sep 12, 2026")]
    assert all(value in gpa for value in ("Cumulative GPA", "3.48", "Weighted GPA", "3.82",
                                          "GPA on counselor certification", "3.50", "Transcript · p. 2"))
    september = body[body.index("ACT scores · Sep 12, 2026"):body.index("ACT scores · Aug 2026")]
    assert september.index("Composite") < september.index("English")
    assert all(value in september for value in ("26", "24", "ACT score report · p. 3"))
    august = body[body.index("ACT scores · Aug 2026"):body.index("ACCUPLACER scores")]
    assert "22" in august and "Roster" in august
    assert all(value in body for value in ("Date not recorded", "Quantitative Reasoning", "255"))


def test_empty_approved_summary():
    with pymupdf.open(stream=build_summary_pdf(make_summary(status="approved"))) as pdf:
        body = pdf[0].get_text()
        assert len(pdf) == 1
        assert "approved" in body
        assert "Draft" not in body
        assert "Unmatched" in body
        assert "No classified documents" in body


def test_unsupported_unicode_is_visible():
    path = "fields.student.name"
    summary = make_summary(values={path: FieldValue(path=path, raw="Fictional 😀", state="present")})
    with pymupdf.open(stream=build_summary_pdf(summary)) as pdf:
        assert "Fictional [U+1F600]" in pdf[0].get_text()


def test_value_table_paginates_without_losing_content():
    token = "Ab0123456789" * 350
    values = {f"fields.application.course_{index:03}_name": FieldValue(
        path=f"fields.application.course_{index:03}_name", state="present", raw=f"Value-{index:03}",
    ) for index in range(205)}
    values["fields.application.course_999_name"] = FieldValue(path="fields.application.course_999_name", state="present", raw=token)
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
                assert "Draft" not in packet[index].get_text()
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
    field = FieldValue(path="fields.student.date_of_birth", raw="02/26/2010", state="present", corrected=True,
                       original_raw="02/26/2010",
                       candidates=[Candidate(raw="02/26/2010"), Candidate(raw="02/27/2010")])
    with pymupdf.open(stream=build_summary_pdf(make_summary(values={field.path: field}))) as pdf:
        body = pdf[0].get_text()
    assert "Date of birth" in body
    assert "02/27/2010" in body


def test_approval_override_does_not_hide_blockers():
    summary = make_summary(
        status="approved", rule_version_stale=True,
        open_issues=[ReviewIssue(index=0, kind="missing", severity="blocking",
                                 path="fields.application.guardian_signature_present",
                                 message="fields.application.guardian_signature_present was marked absent.")],
        audit=[AuditEvent(kind="approve", actor="Fictional counselor",
                          reason="Manually escalated", detail={"override": True})],
    )
    with pymupdf.open(stream=build_summary_pdf(summary)) as pdf:
        body = "\n".join(page.get_text() for page in pdf)
    for expected in ("Packet review approved with override", "Guardian signature was marked absent.",
                     "Approval override", "Manually escalated", "earlier ruleset"):
        assert expected in body
    assert "fields.application" not in body


def test_override_exports_blocker_recorded_by_service(tmp_path):
    from dualpath.domain import Issue, StudentCase
    from dualpath.schema import RecordSpec
    from dualpath.service import Pipeline, Service
    from dualpath.store import FsBlobStore, SqliteCaseStore

    store = SqliteCaseStore(":memory:")
    try:
        service = Service(store, FsBlobStore(tmp_path / "blobs"), Pipeline(
            classify=lambda pages: [], group=lambda *args: [], extract=lambda *args: [],
            reconcile=lambda *args: ({}, []), completeness=lambda *args: [], match=lambda *args: (None, []),
            rules=lambda *args: [], rule_issues=lambda *args: [], validation=lambda *args: [],
        ), RecordSpec(name="fictional", fields=[]), mode="real")
        case = StudentCase(id="fictional-missing-transcript", status="in_review", issues=[
            Issue(kind="missing_document", severity="blocking", message="Required document missing: transcript"),
        ])
        store.save(case, expected_version=None)
        service.approve(case.id, "Fictional counselor", "Waiting on the school", override=True)
        summary = service.review_summary(case.id).model_copy(update={"open_issues": []})
        with pymupdf.open(stream=build_summary_pdf(summary)) as pdf:
            assert "Required document missing: transcript" in pdf[0].get_text()
            assert "Waiting on the school" in pdf[0].get_text()
    finally:
        store.close()


def test_citations_disambiguate_reclassified_pages():
    path = "fields.application.term_requested"
    value = FieldValue(path=path, state="present", raw="Fall 2027",
                       evidence=[Evidence(document_id="previous", page=1),
                                 Evidence(document_id="current", page=2),
                                 Evidence(document_id="previous")])
    summary = make_summary(values={path: value}, documents=[
        SourceDocument(id="application", label="application_academic", filename="fictional.pdf",
                       sha256="fictional", pages=[1], previous_ids=["previous", "current"]),
        SourceDocument(id="current", label="transcript", filename="fictional.pdf",
                       sha256="fictional", pages=[2], previous_ids=["previous"]),
    ])
    with pymupdf.open(stream=build_summary_pdf(summary)) as pdf:
        body = pdf[0].get_text()
    assert "Academic application · p. 1" in body and "Transcript · p. 2" in body
    assert "Transcript · p. 1" not in body


def test_summary_hides_ssn_values_and_hosted_actor_identifier():
    path = "fields.student.ssn"
    old, new = "999-00-0000", "999-00-0001"
    value = FieldValue(path=path, state="present", raw=new, corrected=True, candidates=[Candidate(raw=old)])
    actor = "https://cognito-idp.example.org/demo#fictional-user"
    summary = make_summary(values={path: value}, audit=[
        AuditEvent(kind="correct", actor=actor, path=path, old=old, new=new, reason=f"Read {old} on the form"),
    ])
    with pymupdf.open(stream=build_summary_pdf(summary)) as pdf:
        body = pdf[0].get_text()
    assert "Social Security number" in body and "Values withheld" in body and "Counselor (signed in)" in body
    assert all(private not in body for private in (old, new, actor))


def test_override_decision_precedes_long_follow_up_note_and_masks_free_text():
    follow_up = FollowUp(kind="reminder", due_at="2026-12-11T16:00:00Z",
                         note="999-00-0010\n" + "Follow up.\n" * 42)
    term_path = "terms[fall].label"
    term = FieldValue(path=term_path, raw="999000012", state="present")
    reason = f"School contact 999000011. Source: {term_path}\n" + "Review note.\n" * 70
    summary = make_summary(status="approved", follow_up=follow_up, values={term_path: term}, audit=[
        AuditEvent(kind="approve", actor="Fictional counselor", reason=reason,
                   detail={"override": True, "blocking_issues": [
                       {"kind": "missing_document", "severity": "blocking", "message": "Transcript missing"},
                   ]}),
    ])
    with pymupdf.open(stream=build_summary_pdf(summary)) as pdf:
        first = pdf[0].get_text()
        assert len(pdf) > 1
        body = "\n".join(page.get_text() for page in pdf)
    assert first.index("Transcript missing") < first.index("School contact [withheld]")
    assert "Term [withheld]" in body
    assert "Follow-up note" in body and "Follow up." in body
    assert all(private not in body for private in ("999-00-0010", "999000011", "999000012"))


def test_long_student_name_cannot_push_status_into_footer():
    path = "fields.student.name"
    summary = make_summary(extraction_mode="fixture", values={
        path: FieldValue(path=path, state="present", raw="Fictional name\n" * 75),
    })
    with pymupdf.open(stream=build_summary_pdf(summary)) as pdf:
        for label in ("Draft, not approved", "Sample extraction"):
            boxes = pdf[0].search_for(label)
            assert boxes and all(box.y1 < 738 for box in boxes)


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
