from contextlib import closing
from decimal import Decimal

import pymupdf
import pytest

from dualpath.documents import sha256
from dualpath.domain import AuditEvent, Evidence, FieldValue, Issue, PageClass, RuleResult, SourceDocument, SourceRecord, StudentCase
from dualpath.schema import DocumentRecord, FieldSpec, RecordSpec
from dualpath.service import Pipeline, Service
from dualpath.store import FsBlobStore, SqliteCaseStore, StaleCaseError

FIRST = "fields.student.first_name"
GPA = "fields.transcript.cumulative_gpa"
LAST = "fields.student.last_name"


def packet(page_count=2):
    with pymupdf.open() as pdf:
        for _ in range(page_count):
            pdf.new_page(width=72, height=72)
        return pdf.tobytes()


def classify(pages):
    return [PageClass(page=p.number, label=label, confidence=1.0)
            for p, label in zip(pages, ("application", "transcript", "unknown"), strict=False)]


def group(classes, filename, sha256):
    return [SourceDocument(id=f"{sha256}-{c.page}", filename=filename, sha256=sha256,
                           pages=[c.page], label=c.label, page_classes=[c]) for c in classes]


def extract(doc, source_doc):
    assert doc.page(source_doc.pages[0]).png
    assert doc.sha256 == source_doc.sha256
    assert not doc.cloud_approved and not doc.cloud_services
    fields = {"student.first_name": "Ione"} if source_doc.label == "application" else {
        "transcript.cumulative_gpa": "2.70"}
    return [SourceRecord(document_id=source_doc.id, label=source_doc.label, method="invented",
                         record=DocumentRecord.model_validate({"fields": fields}))]


def reconcile(records, spec):
    values = {}
    issues = []
    for record in records:
        for key, reading in record.record.fields.items():
            path = f"fields.{key}"
            conflict = path == GPA
            evidence = [Evidence(document_id=record.document_id, method=record.method)]
            values[path] = FieldValue(path=path, raw=reading.value, state="conflicting" if conflict else "present",
                                      needs_review=conflict, evidence=evidence)
            if conflict:
                issues.append(Issue(kind="conflict", severity="blocking", path=path, message="Two invented readings",
                                    evidence=evidence))
    return values, issues


def completeness(values, spec, labels):
    assert "transcript" in labels
    return [Issue(kind="missing", severity="blocking", path=GPA, message="GPA missing")] if GPA not in values else []


def rules(values):
    value = values.get(GPA)
    if value is None or value.state != "present" or value.needs_review:
        outcome, reason = "needs_review", "GPA needs a verified reading"
    elif Decimal(value.normalized) >= 3:
        outcome, reason = "met", "Verified GPA meets the fictional threshold"
    else:
        outcome, reason = "not_met", "Verified GPA is below the fictional threshold"
    return [RuleResult(rule_id="fictional-gpa", title="Fictional GPA rule", outcome=outcome, reason=reason,
                       inputs=[GPA])]


@pytest.fixture
def service(tmp_path):
    pipeline = Pipeline(
        classify=classify, group=group, extract=extract, reconcile=reconcile, completeness=completeness,
        match=lambda values: ("roster-ione" if FIRST in values else None, []), rules=rules,
        rule_issues=lambda results: [Issue(kind="rule_unknown", message=r.reason) for r in results
                                     if r.outcome in ("unknown", "needs_review")],
        validation=lambda record, document_id: [],
    )
    spec = RecordSpec(name="invented", fields=[FieldSpec(path=GPA.removeprefix("fields."), type="decimal")])
    with closing(SqliteCaseStore(":memory:")) as store:
        yield Service(store, FsBlobStore(tmp_path / "blobs"), pipeline, spec, mode="real")


@pytest.fixture
def processed(service):
    case = service.create_case("invented.pdf", packet(), "uploader")
    return service.process_case(case.id, "processor")


def test_relabeling_an_unknown_page_preserves_prior_corrections(service):
    draft = service.create_case("invented.pdf", packet(3), "uploader")
    case = service.process_case(draft.id, "processor")
    assert any(i.kind == "unknown_page" and not i.resolved for i in case.issues)
    corrected = service.correct_value(case.id, GPA, "3.10", "counselor", "Checked the transcript")
    with pytest.raises(StaleCaseError):
        service.set_page_label(case.id, 3, "supplemental", "0" * 64, "counselor", "Read the heading")

    service.set_page_label(case.id, 3, "supplemental", case.documents[0].sha256,
                           "counselor", "Read the heading")
    recovered = service.process_case(case.id, "processor")

    assert [d.label for d in recovered.documents] == ["application", "transcript", "supplemental"]
    assert not any(i.kind == "unknown_page" and not i.resolved for i in recovered.issues)
    assert recovered.values[GPA] == corrected.values[GPA]
    assert any(e.reason == "Read the heading" for e in recovered.audit)


def test_approval_requires_processed_current_packet_even_with_override(service, processed):
    service.attach_packet(processed.id, "replacement.pdf", packet(3), "uploader")
    with pytest.raises(ValueError, match="Process the case before"):
        service.approve(processed.id, "counselor", "Attempted approval", override=True)


def test_missing_document_from_rules_blocks_ordinary_approval(service):
    service.pipeline.required_documents = ("recommendation",)
    case = service.create_case("invented.pdf", packet(), "uploader")
    case = service.process_case(case.id, "processor")
    assert any(i.message == "Required document missing: recommendation" and i.severity == "blocking"
               for i in case.issues)
    with pytest.raises(ValueError, match="unresolved blocking"):
        service.approve(case.id, "counselor", "")


def test_new_rules_version_requires_reevaluation_for_approval(service, processed):
    service.pipeline.rule_version = "example-v2"
    with pytest.raises(ValueError, match="current rules"):
        service.approve(processed.id, "counselor", "Old rule result", override=True)
    service.pipeline.extract = lambda *_: pytest.fail("Rule evaluation must not read the packet again")
    assert service.review_summary(processed.id).rule_version_stale
    assert service.reevaluate_rules(processed.id, "counselor").rule_version == "example-v2"
    assert not service.review_summary(processed.id).rule_version_stale


def test_rule_version_clears_when_unversioned_rules_are_evaluated(service, processed):
    service.pipeline.rule_version = "example-v1"
    assert service.reevaluate_rules(processed.id, "counselor").rule_version == "example-v1"
    service.pipeline.rule_version = None
    assert service.process_case(processed.id, "processor").rule_version is None


def test_label_triggered_processing_requires_same_intent(service):
    case = service.create_case("invented.pdf", packet(3), "uploader")
    case = service.process_case(case.id, "processor")
    labeled = service.set_page_label(case.id, 3, "supplemental", case.documents[0].sha256,
                                     "counselor", "Read the heading")
    expected = service._processing_intent(labeled)
    service.attach_packet(case.id, "replacement.pdf", packet(), "uploader")
    with pytest.raises(StaleCaseError):
        service.process_case(case.id, "worker", expected_intent=expected)
    with pytest.raises(StaleCaseError):
        service.mark_processing(case.id, "worker", expected_intent=expected)


def test_explicit_rerun_uses_new_job_id_after_completion(service, processed):
    queued, digest = service.mark_processing(processed.id, "counselor", job_id="first", reuse=True)
    service.process_case(queued.id, "worker", job_id="first", expected_upload_sha256=digest)
    rerun, _ = service.mark_processing(queued.id, "counselor", job_id="second", reuse=True)
    assert rerun.audit[-1].detail["job_id"] == "second"


def test_upload_review_and_approve(service):
    data = packet()
    case = service.create_case("invented.pdf", data, "uploader")
    assert case.status == "uploaded"
    assert [(e.kind, e.actor) for e in case.audit] == [("upload", "uploader")]
    key = f"sha256/{sha256(data)}"
    assert service.blobs.get(key) == data
    assert service.list_cases() == [case]

    case = service.process_case(case.id, "processor")
    assert case.status == "processed"
    assert [d.label for d in case.documents] == ["application", "transcript"]
    assert case.roster_id == "roster-ione"
    assert case.rules[0].outcome == "needs_review"
    evidence = Evidence(document_id=case.documents[1].id, page=2, method="counselor")
    case = service.correct_value(case.id, GPA, "3.25", "counselor", "Checked the transcript", evidence)
    assert case.status == "in_review"
    assert case.values[GPA].normalized == "3.25"
    assert case.rules[0].outcome == "met"
    assert case.issues == []
    assert service.correct_value(case.id, GPA, "3.25", "counselor", "Checked the transcript", evidence) == case

    approved = service.approve(case.id, "counselor", "Reviewed the packet")
    assert approved.status == "approved"
    assert service.get_case(case.id) == approved
    assert approved.audit[-1].kind == "approve"
    [correction] = [e for e in approved.audit if e.kind == "correct"]
    assert (correction.old, correction.new, correction.path) == ("2.70", "3.25", GPA)
    assert (correction.reason, correction.actor) == ("Checked the transcript", "counselor")
    assert correction.evidence == [evidence]
    assert correction.ts.endswith("+00:00")


def test_blocking_issue_requires_override_with_note(service, processed):
    with pytest.raises(ValueError, match="blocking"):
        service.approve(processed.id, "counselor", "Reviewed")
    with pytest.raises(ValueError, match="note"):
        service.approve(processed.id, "counselor", "  ", override=True)
    assert service.get_case(processed.id) == processed

    approved = service.approve(processed.id, "counselor", "Verified by another source", override=True)
    assert approved.status == "approved"
    assert approved.audit[-1].reason == "Verified by another source"
    assert approved.audit[-1].detail["override"] is True
    assert any(i.severity == "blocking" and not i.resolved for i in approved.issues)
    assert service.approve(processed.id, "counselor", "Verified by another source", override=True) == approved


def test_reprocessing_retains_corrections_and_replaces_derived_data(service, processed):
    case = service.correct_value(processed.id, GPA, "3.25", "counselor", "First reading")
    case = service.correct_value(case.id, GPA, "3.00", "counselor", "Second reading")
    load_records = service.pipeline.reconcile

    def new_reading(records, spec):
        values, issues = load_records(records, spec)
        values[FIRST].raw = "Erin"
        return values, issues

    service.pipeline.reconcile = new_reading
    again = service.process_case(case.id, "processor")
    assert again.status == "processed"
    assert again.documents == case.documents
    assert again.values[FIRST].raw == "Erin"
    assert again.values[GPA].raw == "3.00"
    assert again.values[GPA].original_raw == "2.70"
    assert again.values[GPA].corrected
    assert again.issues == []
    assert again.rules == case.rules
    assert again.audit[:len(case.audit)] == case.audit
    assert [(e.old, e.new) for e in again.audit if e.kind == "correct"] == [("2.70", "3.25"), ("3.25", "3.00")]


@pytest.mark.parametrize("file_backed", [False, True])
def test_atomic_save_rejects_stale_version(tmp_path, file_backed):
    path = tmp_path / "cases.sqlite" if file_backed else ":memory:"
    writer = SqliteCaseStore(path)
    writer.save(StudentCase(id="test-case"), expected_version=None)
    reader = SqliteCaseStore(path) if file_backed else writer
    case, version = writer.get("test-case")
    stale, stale_version = reader.get("test-case")
    case.status = "processed"
    writer.save(case, expected_version=version)
    stale.status = "approved"
    with pytest.raises(StaleCaseError, match="test-case"):
        reader.save(stale, expected_version=stale_version)
    with pytest.raises(StaleCaseError):
        reader.save(stale, expected_version=None)
    stored, current_version = reader.get("test-case")
    assert stored == case
    assert current_version == version + 1
    assert "version" not in stored.model_dump()
    if file_backed:
        reader.close()
    writer.close()


def test_extractor_exception_and_unknown_page_are_isolated(service):
    calls = []

    def fails_for_application(doc, source_doc):
        calls.append(source_doc.label)
        if source_doc.label == "application":
            raise RuntimeError("invented OCR failure")
        return extract(doc, source_doc)

    service.pipeline.extract = fails_for_application
    case = service.create_case("three-pages.pdf", packet(3), "uploader")
    case = service.process_case(case.id, "processor")
    assert case.status == "processed"
    assert calls == ["application", "transcript"]
    assert GPA in case.values and FIRST not in case.values
    failures = [i for i in case.issues if "invented OCR failure" in i.message]
    assert len(failures) == 1 and failures[0].severity == "blocking"
    assert failures[0].evidence[0].document_id == case.documents[0].id
    [unknown] = [i for i in case.issues if i.kind == "unknown_page"]
    assert unknown.evidence[0].page == 3
    [failure] = [e for e in case.audit if e.kind == "extract" and e.detail.get("error")]
    assert "invented OCR failure" in failure.detail["error"]
    assert failure.actor == "processor"


def test_correction_clears_only_affected_value_issues(service):
    base_completeness = service.pipeline.completeness

    def with_missing_name(values, spec, labels):
        issues = base_completeness(values, spec, labels)
        if LAST not in values:
            issues.append(Issue(kind="missing", severity="blocking", path=LAST, message="Last name missing"))
        return issues

    service.pipeline.completeness = with_missing_name
    service.pipeline.validation = lambda record, document_id: [
        Issue(kind="validation", path=GPA, message="Original transcript arithmetic differs")
    ] if "transcript.cumulative_gpa" in record.fields else []
    case = service.create_case("invented.pdf", packet(), "uploader")
    case = service.process_case(case.id, "processor")
    case = service.correct_value(case.id, GPA, "2.50", "counselor", "Verified the lower value")
    assert case.rules[0].outcome == "not_met"
    assert {(i.kind, i.path) for i in case.issues} == {("missing", LAST), ("validation", GPA)}
    case = service.correct_value(case.id, LAST, "Quill", "counselor", "Verified the last name")
    assert case.values[LAST].original_raw is None
    assert [(i.kind, i.path) for i in case.issues] == [("validation", GPA)]


def test_approval_freezes_corrections_until_reopened(service, processed):
    approved = service.approve(processed.id, "counselor", "Approved by exception", override=True)
    with pytest.raises(ValueError, match="Reopen"):
        service.correct_value(approved.id, GPA, "3.25", "counselor", "New copy")
    with pytest.raises(ValueError, match="Reopen"):
        service.process_case(approved.id, "processor")
    reopened = service.reopen(approved.id, "counselor", "A new copy arrived")
    assert reopened.status == "in_review"
    assert reopened.audit[-1].reason == "A new copy arrived"
    assert service.reopen(reopened.id, "counselor", "A new copy arrived") == reopened
    corrected = service.correct_value(reopened.id, GPA, "3.25", "counselor", "Read the new copy")
    assert corrected.values[GPA].corrected


def test_review_summary_excludes_resolved_issues_and_exposes_indices(service, processed):
    case = service.resolve_issue(processed.id, 1, "counselor", "Verified issue independently")
    assert case.issues[1].resolved
    assert service.resolve_issue(case.id, 1, "counselor", "Verified issue independently") == case
    summary = service.review_summary(case.id)
    assert summary.case_id == case.id
    assert summary.student["first_name"].raw == "Ione"
    assert summary.roster_id == "roster-ione"
    assert summary.documents == case.documents
    assert summary.values[GPA].evidence == case.values[GPA].evidence
    assert summary.values[GPA].state == "conflicting"
    assert not summary.values[GPA].corrected
    assert [(issue.index, issue.kind) for issue in summary.open_issues] == [(0, "conflict")]
    assert summary.rules[0].reason == "GPA needs a verified reading"
    assert summary.audit == case.audit


def test_legacy_dismissed_conflict_cannot_be_approved_without_correction(service, processed):
    with pytest.raises(ValueError, match="correct the value"):
        service.resolve_issue(processed.id, 0, "counselor", "Dismissed without verifying")
    case, version = service.store.get(processed.id)
    case.issues[0].resolved = True
    service.store.save(case, expected_version=version)
    assert service.review_summary(case.id).open_issues[0].requires_recovery
    with pytest.raises(ValueError, match="blocking"):
        service.approve(case.id, "counselor", "")
    service.correct_value(case.id, GPA, "3.10", "counselor", "Read the transcript")
    assert service.approve(case.id, "counselor", "").status == "approved"


def test_legacy_dismissed_unknown_page_is_still_blocking(service):
    uploaded = service.create_case("invented.pdf", packet(3), "uploader")
    service.process_case(uploaded.id, "processor")
    case, version = service.store.get(uploaded.id)
    case.issues = []
    service.store.save(case, expected_version=version)
    [issue] = service.review_summary(case.id).open_issues
    assert issue.kind == "unknown_page" and issue.requires_recovery
    with pytest.raises(ValueError, match="blocking"):
        service.approve(case.id, "counselor", "")


def test_relabel_group_preserves_links_to_historical_evidence(service):
    from dualpath.classify import group_documents

    service.pipeline.group = group_documents
    uploaded = service.create_case("invented.pdf", packet(3), "uploader")
    original = service.process_case(uploaded.id, "processor")
    transcript = next(doc for doc in original.documents if doc.label == "transcript")
    cited = Evidence(document_id=transcript.id, page=2)
    service.correct_value(original.id, GPA, "3.10", "counselor", "Read the transcript", cited)
    service.set_page_label(original.id, 3, "transcript", transcript.sha256, "counselor", "Continuation")
    grouped = service.process_case(original.id, "processor")
    merged = next(doc for doc in grouped.documents if doc.label == "transcript")
    assert merged.pages == [2, 3]
    assert transcript.id == merged.id or transcript.id in merged.previous_ids
    assert cited in next(e for e in grouped.audit if e.kind == "correct").evidence
    assert grouped.values[GPA].corrected
    service.set_page_label(original.id, 3, "recommendation", transcript.sha256, "counselor", "Verified heading")
    corrected = service.process_case(original.id, "processor")
    assert [doc.label for doc in corrected.documents] == ["application", "transcript", "recommendation"]


@pytest.mark.parametrize(("existing_id", "confirmed_id", "refresh_roster"), [
    ("sis-ione", None, None), (None, None, None), ("other-student", None, None),
    (None, "verified-student", None), (None, None, "refresh"), ("other-student", None, "refresh"),
    (None, None, "refresh then overwrite"),
])
def test_correction_preserves_imported_student_link(service, existing_id, confirmed_id, refresh_roster):
    service.pipeline.match = lambda values: (
        None, [Issue(kind="ambiguous_match", severity="blocking", message="No roster candidate")]
    )
    case, _ = service.create_or_update_roster_case(
        "sis-ione",
        [{"key": "sis-ione", "kind": "gpa", "values": {"first_name": "Ione"},
          "source_row": 2, "source_file": "fictional.csv"}],
        "importer", school_id="fictional", cohort_id="year",
    )
    service.attach_packet(case.id, "invented.pdf", packet(), "uploader")
    service.process_case(case.id, "processor")
    if existing_id != case.roster_id:
        affected, version = service.store.get(case.id)
        affected.audit.append(AuditEvent(kind="match", actor="counselor", old=affected.roster_id,
                                         new=existing_id, detail={"automatic_match": existing_id}))
        affected.roster_id = existing_id
        service.store.save(affected, expected_version=version)
    if refresh_roster:
        case, _ = service.create_or_update_roster_case(existing_id or f"case:{case.id}", case.roster_records,
                                                        "importer", existing_case_id=case.id)
    if refresh_roster == "refresh then overwrite":
        affected, version = service.store.get(case.id)
        affected.audit.append(AuditEvent(kind="match", actor="counselor", old=affected.roster_id,
                                         detail={"automatic_match": None}))
        affected.roster_id = None
        service.store.save(affected, expected_version=version)
    if confirmed_id:
        service.set_match(case.id, confirmed_id, "counselor", "Verified the student identity")

    service.correct_value(case.id, GPA, "3.10", "counselor", "Checked the transcript")

    reviewed = service.get_case(case.id)
    expected_id = confirmed_id or "sis-ione"
    assert reviewed.roster_id == expected_id
    assert not any(issue.kind == "ambiguous_match" and not issue.resolved for issue in reviewed.issues)
    assert reviewed.rules[0].outcome == "met"
    rows, _ = service.store.query_cohort_summaries("year", school_id="fictional")
    assert [(row["case_id"], row["roster_id"]) for row in rows] == [(case.id, expected_id)]
    if not confirmed_id and existing_id != expected_id:
        assert any(event.kind == "match" and event.new == expected_id and event.reason
                   for event in reviewed.audit)


def test_counselor_match_survives_reprocessing(service, processed):
    service.pipeline.match = lambda values: (None, [Issue(kind="ambiguous_match", severity="blocking",
                                                        message="Two invented roster candidates")])
    case = service.process_case(processed.id, "processor")
    assert case.roster_id is None
    case = service.set_match(case.id, "roster-ione", "counselor", "Checked the roster")
    assert case.roster_id == "roster-ione"
    assert case.audit[-1].new == "roster-ione"
    assert all(i.resolved for i in case.issues if i.kind == "ambiguous_match")
    assert service.set_match(case.id, "roster-ione", "counselor", "Checked the roster") == case
    case = service.process_case(case.id, "processor")
    assert case.roster_id == "roster-ione"
    assert all(i.resolved for i in case.issues if i.kind == "ambiguous_match")


def test_empty_upload_and_blank_correction_reason_are_refused(service, processed):
    with pytest.raises(ValueError, match="empty"):
        service.create_case("empty.pdf", b"", "uploader")
    with pytest.raises(ValueError, match="reason"):
        service.correct_value(processed.id, GPA, "3.25", "counselor", "  ")
    assert service.list_cases() == [processed]


def test_identical_uploads_use_one_blob_and_separate_cases(service):
    data = packet()
    first = service.create_case("invented.pdf", data, "uploader")
    second = service.create_case("copy.pdf", data, "uploader")
    assert first.id != second.id
    assert len(first.audit) == len(second.audit) == 1
    assert first.audit[0].detail["blob_key"] == second.audit[0].detail["blob_key"]


def test_all_extraction_methods_reach_reconciliation_and_validation(service):
    reconciled = []
    validated = []

    def extract_twice(doc, source_doc):
        [record] = extract(doc, source_doc)
        return [record, record.model_copy(update={"method": "second-invented"})]

    def capture_records(records, spec):
        reconciled.extend(record.method for record in records)
        return reconcile(records, spec)

    def capture_validation(record, document_id):
        validated.append(document_id)
        return []

    service.pipeline.extract = extract_twice
    service.pipeline.reconcile = capture_records
    service.pipeline.validation = capture_validation
    case = service.create_case("invented.pdf", packet(), "uploader")
    case = service.process_case(case.id, "processor")
    assert reconciled == ["invented", "second-invented"] * 2
    assert validated == [document.id for document in case.documents for _ in range(2)]


def test_assign_unmatched_packet_preserves_work_and_hides_shell(service):
    service.pipeline.match = lambda values: (None, [Issue(kind="ambiguous_match", severity="blocking", message="No roster candidate")])
    source = service.create_case("invented.pdf", packet(), "uploader", school_id="fictional", cohort_id="year")
    source = service.process_case(source.id, "processor")
    source = service.correct_value(source.id, GPA, "3.20", "reviewer", "Checked the fictional transcript")
    source, version = service.store.get(source.id)
    source.issues.append(Issue(kind="rule_unknown", severity="warning", message="Obsolete packet-only rule"))
    service.store.save(source, expected_version=version)
    target, _ = service.create_or_update_roster_case("invented", [], "importer",
                                                     school_id="fictional", cohort_id="year")
    target, version = service.store.get(target.id)
    target.values[FIRST] = FieldValue(path=FIRST, raw="Ione", state="present", corrected=True)
    service.store.save(target, expected_version=version)
    unmatched, _ = service.store.query_cohort_summaries("year", school_id="fictional", unmatched_only=True)
    assert [row["case_id"] for row in unmatched] == [source.id]
    assert service.candidate_students_for_packet(source.id, q="ione")[0]["case_id"] == target.id
    merged = service.assign_unmatched_packet(source.id, target.id, "reviewer", "Verified fictional identity")
    assert not any(issue.kind == "ambiguous_match" and not issue.resolved for issue in merged.issues)
    assert not any(issue.message == "Obsolete packet-only rule" for issue in merged.issues)
    assert merged.documents == source.documents
    assert merged.values[GPA] == source.values[GPA]
    assert merged.values[FIRST].corrected
    assert all(event in merged.audit for event in source.audit)
    assert [event.ts for event in merged.audit] == sorted(event.ts for event in merged.audit)
    assert any(event.kind == "assign_packet" and event.old == source.id for event in merged.audit)
    assert merged.rules and merged.dual_credit_participating and merged.status == source.status
    assert service.get_case(source.id).merged_into == target.id
    assert service.list_cases() == [merged]
    assert len(service.list_cases(include_merged=True)) == 2
    assert service.store.query_school_summaries(None, unmatched_only=True) == ([], None)
    assert service.assign_unmatched_packet(source.id, target.id, "reviewer", "Duplicate") == merged
    other, _ = service.create_or_update_roster_case("another-roster-student", [], "importer")
    with pytest.raises(ValueError, match="active unmatched packet"):
        service.assign_unmatched_packet(source.id, other.id, "reviewer", "Duplicate")


@pytest.mark.parametrize(("school", "cohort", "allowed", "message"), [
    ("other", "year", None, "across schools"),
    ("fictional", "other", None, "across cohorts"),
    ("fictional", "year", "other", "another school"),
])
def test_assign_unmatched_packet_checks_scope(service, school, cohort, allowed, message):
    source = service.create_case("invented.pdf", packet(), "uploader", school_id="fictional", cohort_id="year")
    target, _ = service.create_or_update_roster_case("invented", [], "importer", school_id=school, cohort_id=cohort)
    with pytest.raises(PermissionError, match=message):
        service.assign_unmatched_packet(source.id, target.id, "reviewer", "Verified", allowed_school_id=allowed)
    assert service.get_case(source.id) == source
    assert service.get_case(target.id) == target


def test_processing_job_redelivery_and_failed_recovery(service):
    source = service.create_case("invented.pdf", packet(), "uploader")
    queued, digest = service.mark_processing(source.id, "scheduler", job_id="fictional-job")
    assert queued.status == "processing"
    assert queued.audit[-1].detail == {"job_id": "fictional-job", "upload_sha256": digest}
    failed = service.mark_failed(source.id, "worker", "Invented failure", job_id="fictional-job")
    assert failed.status == "failed"
    assert any(issue.kind == "unreadable" and issue.severity == "blocking" for issue in failed.issues)
    with pytest.raises(ValueError, match="SHA-256"):
        service.process_case(source.id, "worker", job_id="stale", expected_upload_sha256="other")
    recovered = service.process_case(source.id, "worker", job_id="fictional-job", expected_upload_sha256=digest)
    assert recovered.status == "processed"
    assert all(issue.kind != "unreadable" for issue in recovered.issues)
    assert service.process_case(source.id, "worker", job_id="fictional-job") == recovered
    assert service.process_case(source.id, "worker", job_id="another-job", expected_upload_sha256=digest) == recovered
    assert service.mark_failed(source.id, "worker", "Late failure", job_id="fictional-job") == recovered


def test_sqlite_assignment_rolls_back_target_when_source_changes(service, monkeypatch):
    source = service.create_case("invented.pdf", packet(), "uploader")
    target, _ = service.create_or_update_roster_case("invented", [], "importer")
    get = service.store.get

    def get_with_concurrent_source_edit(case_id):
        case, version = get(case_id)
        if case_id == source.id:
            service.store.save(case, expected_version=version)
        return case, version

    monkeypatch.setattr(service.store, "get", get_with_concurrent_source_edit)
    with pytest.raises(StaleCaseError):
        service.assign_unmatched_packet(source.id, target.id, "reviewer", "Verified")
    assert get(target.id)[0] == target
    assert get(source.id)[0] == source


def test_roster_first_cases_are_not_listed_as_unmatched_packets(tmp_path):
    from dualpath.domain import AuditEvent, StudentCase
    from dualpath.store import SqliteCaseStore
    store = SqliteCaseStore(tmp_path / "c.db")
    upload = [AuditEvent(kind="upload", actor="t", detail={"filename": "p.pdf", "sha256": "x", "blob_key": "k"})]
    store.save(StudentCase(id="roster-first", roster_records=[{"values": {"first_name": "Ada"}}], audit=upload),
               expected_version=None)
    store.save(StudentCase(id="standalone", audit=upload), expected_version=None)
    rows, _ = store.query_school_summaries(None, unmatched_only=True)
    assert [row["case_id"] for row in rows] == ["standalone"]
