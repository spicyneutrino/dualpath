"""Offline packet-readiness evaluation against the real approval gate.

Readiness is observed by calling `Service.approve` with no override: a processed packet is
ready only when it has no unresolved blocking issues. The invented cases exercise the real
reconciliation, completeness, roster matching, rules and approval code.

Policy expectations are declared separately from the observed result. Two metrics are
declared below:

* false-ready: approved although the packet should have been held;
* unnecessary hold: blocked although the packet should have been ready.

"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from dualpath import reconcile, rules
from dualpath.domain import AuditEvent, FieldValue, Issue, RuleResult, SourceDocument, SourceRecord, StudentCase
from dualpath.match import match_issues, match_student
from dualpath.roster import RosterRow
from dualpath.schema import DocumentRecord, RecordSpec
from dualpath.service import Pipeline, Service
from dualpath.store import FsBlobStore, SqliteCaseStore
from dualpath.workflow import identity_from

ROOT = Path(__file__).resolve().parents[1]
SPEC = RecordSpec.load(ROOT / "schemas/dual_credit_packet.yaml")
RULESET = rules.load_ruleset(ROOT / "examples/rules/synthetic_rules.yaml")
ROSTER = [RosterRow(key="s1001", kind="gpa", source_row=2, values={
    "student_id": "S-1001",
    "first_name": "Ione",
    "last_name": "Quill",
    "date_of_birth": "2008-02-03",
})]

_OMIT = object()

_APPLICATION = {
    "student.first_name": "Ione",
    "student.last_name": "Quill",
    "student.date_of_birth": "2008-02-03",
    "student.student_id": "S-1001",
    "student.phone": "555-0100",
    "application.high_school_name": "Fictional High",
    "application.graduation_year": "2027",
    "application.term_requested": "Fall 2026",
    "application.course_1_name": "Algebra I",
    "application.course_1_crn": "10001",
    "application.student_signature_present": "true",
    "application.guardian_signature_present": "true",
    "application.program_type": "academic",
}
_TRANSCRIPT = {
    "transcript.school_name": "Fictional High",
    "transcript.student_grade_level": "11",
    "transcript.cumulative_gpa": "3.2",
    "transcript.total_credits": "18",
}
_CERTIFICATION = {
    "certification.reported_gpa": "3.2",
    "certification.certifier_signature_present": "true",
}


@dataclass(frozen=True)
class Expectation:
    expected_ready: bool
    expected_blocking_kinds: frozenset[str]


@dataclass(frozen=True)
class Observed:
    name: str
    expected: Expectation
    ready: bool
    rule_outcomes: dict[str, str]


# Deliberately independent of the implementation. `expected_blocking_kinds` records the
# reason a hold is expected.
EXPECTATIONS = {
    "clean_packet": Expectation(True, frozenset()),
    "missing_critical_field": Expectation(False, frozenset({"missing"})),
    "redacted_critical_field": Expectation(False, frozenset({"redacted"})),
    "missing_signature_field": Expectation(False, frozenset({"missing"})),
    "redacted_signature_field": Expectation(False, frozenset({"redacted"})),
    "unsigned_application": Expectation(False, frozenset({"missing"})),
    "mismatched_student": Expectation(False, frozenset({"ambiguous_match"})),
    "contradictory_critical_evidence": Expectation(False, frozenset({"conflict"})),
    "noncritical_contradiction": Expectation(True, frozenset()),
    "resolved_blocking_issue": Expectation(True, frozenset()),
    "eligibility_not_met": Expectation(True, frozenset()),
    "eligibility_unknown": Expectation(True, frozenset()),
    "no_roster_candidate": Expectation(False, frozenset({"ambiguous_match"})),
}

DECLARED_FALSE_READY = 0
DECLARED_UNNECESSARY_HOLDS = 0


def _fields(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    merged = {**base, **overrides}
    return {path: value for path, value in merged.items() if value is not _OMIT}


def _application(**overrides: Any) -> dict[str, Any]:
    return _fields(_APPLICATION, overrides)


def _record(label: str, fields: dict[str, Any]) -> SourceRecord:
    return SourceRecord(
        document_id=f"document-{label}",
        label=label,
        method="invented",
        record=DocumentRecord.model_validate({"fields": fields}),
    )


def _packet(
    *,
    application: dict[str, Any] | None = None,
    transcript: dict[str, Any] | None = None,
    certification: dict[str, Any] | None = None,
    extra_records: tuple[SourceRecord, ...] = (),
    roster: list[RosterRow] | None = None,
    with_rules: bool = False,
    extra_issues: tuple[Issue, ...] = (),
) -> tuple[dict[str, FieldValue], list[Issue], list[RuleResult]]:
    records = [
        _record("application_academic", _APPLICATION if application is None else application),
        _record("transcript", _TRANSCRIPT if transcript is None else transcript),
        _record("certification", _CERTIFICATION if certification is None else certification),
        *extra_records,
    ]
    values, issues = reconcile.reconcile(records, SPEC)
    issues.extend(reconcile.completeness_issues(values, SPEC, {record.label for record in records}))
    matched = match_student(identity_from(values), ROSTER if roster is None else roster)
    issues.extend(match_issues(matched, "readiness-eval"))
    rule_results = rules.evaluate(RULESET, values) if with_rules else []
    issues.extend(rules.rule_issues(rule_results))
    issues.extend(extra_issues)
    return values, issues, rule_results


def _cases() -> dict[str, tuple[dict[str, FieldValue], list[Issue], list[RuleResult]]]:
    missing_gpa = dict(_TRANSCRIPT)
    missing_gpa["transcript.cumulative_gpa"] = "2.0"
    return {
        "clean_packet": _packet(),
        "missing_critical_field": _packet(
            application=_application(**{"student.date_of_birth": _OMIT}),
        ),
        "redacted_critical_field": _packet(
            application=_application(**{"student.date_of_birth": {"status": "redacted"}}),
        ),
        "missing_signature_field": _packet(
            application=_application(**{"application.student_signature_present": _OMIT}),
        ),
        "redacted_signature_field": _packet(
            application=_application(**{"application.student_signature_present": {"status": "redacted"}}),
        ),
        "unsigned_application": _packet(
            application=_application(**{"application.student_signature_present": "false"}),
        ),
        "mismatched_student": _packet(
            roster=[RosterRow(key="s2002", kind="gpa", source_row=2, values={
                "student_id": "S-2002",
                "first_name": "Ione",
                "last_name": "Quill",
                "date_of_birth": "2008-02-03",
            })],
        ),
        "contradictory_critical_evidence": _packet(
            extra_records=(_record("supplemental", {"transcript.cumulative_gpa": "2.4"}),),
        ),
        "noncritical_contradiction": _packet(
            extra_records=(_record("supplemental", {"student.phone": "555-0199"}),),
        ),
        "resolved_blocking_issue": _packet(
            extra_issues=(Issue(
                kind="missing", severity="blocking", path="fields.student.date_of_birth",
                message="Invented resolved issue", resolved=True,
            ),),
        ),
        "eligibility_not_met": _packet(transcript=missing_gpa, with_rules=True),
        "eligibility_unknown": _packet(with_rules=True),
        "no_roster_candidate": _packet(
            roster=[RosterRow(key="s9999", kind="gpa", source_row=2, values={
                "student_id": "S-9999",
                "first_name": "Lina",
                "last_name": "Frost",
            })],
        ),
    }


def _approve(values: dict[str, FieldValue], issues: list[Issue], directory: Path) -> tuple[bool, frozenset[str]]:
    store = SqliteCaseStore(":memory:")

    def unused(*_: Any, **__: Any) -> Any:
        raise AssertionError("readiness must not consult the extraction pipeline")

    pipeline = Pipeline(
        classify=unused, group=unused, extract=unused, reconcile=unused, completeness=reconcile.completeness_issues,
        match=unused, rules=unused, rule_issues=unused, validation=unused,
    )
    try:
        service = Service(store, FsBlobStore(directory / "blobs"), pipeline, SPEC, mode="real")
        sha = "a" * 64
        docs = [SourceDocument(id=f"document-{label}", label=label, pages=[number], sha256=sha,
                               filename="synthetic.pdf")
                for number, label in enumerate(("application_academic", "transcript", "certification"), 1)]
        audit = [AuditEvent(kind="upload", actor="evaluator", detail={"sha256": sha}),
                 AuditEvent(kind="reconcile", actor="evaluator", detail={"upload_sha256": sha})]
        store.save(StudentCase(id="readiness-eval", status="processed", values=values, issues=issues,
                               documents=docs, audit=audit),
                   expected_version=None)
        blocking = frozenset(issue.kind for issue in service.review_summary("readiness-eval").open_issues
                             if issue.severity == "blocking")
        try:
            service.approve("readiness-eval", "evaluator", "offline readiness evaluation")
        except ValueError as exc:
            assert "blocking" in str(exc), str(exc)
            ready = False
        else:
            ready = True
        return ready, blocking
    finally:
        store.close()


@pytest.mark.parametrize("name", list(EXPECTATIONS))
def test_readiness_case_matches_declared_expectation(name: str, tmp_path: Path) -> None:
    values, issues, rule_results = _cases()[name]
    expected = EXPECTATIONS[name]
    ready, blocking = _approve(values, issues, tmp_path)

    assert ready is expected.expected_ready
    assert blocking == expected.expected_blocking_kinds

    outcomes = {result.rule_id: result.outcome for result in rule_results}
    if name == "eligibility_not_met":
        assert outcomes["example_gpa"] == "not_met"
    if name == "eligibility_unknown":
        assert outcomes["example_readiness"] == "unknown"


def test_declared_false_ready_and_unnecessary_hold_counts(tmp_path: Path) -> None:
    results = []
    for name, (values, issues, rule_results) in _cases().items():
        ready, _ = _approve(values, issues, tmp_path / name)
        results.append(Observed(
            name=name,
            expected=EXPECTATIONS[name],
            ready=ready,
            rule_outcomes={result.rule_id: result.outcome for result in rule_results},
        ))

    false_ready = [result.name for result in results if result.ready and not result.expected.expected_ready]
    unnecessary_holds = [result.name for result in results
                         if not result.ready and result.expected.expected_ready]

    assert false_ready == []
    assert len(false_ready) == DECLARED_FALSE_READY
    assert unnecessary_holds == []
    assert len(unnecessary_holds) == DECLARED_UNNECESSARY_HOLDS
    assert {result.name for result in results if result.rule_outcomes} == {
        "eligibility_not_met", "eligibility_unknown",
    }


def test_legacy_unsigned_packet_without_saved_issue_is_held(tmp_path: Path) -> None:
    values, _, _ = _cases()["unsigned_application"]
    assert _approve(values, [], tmp_path) == (False, frozenset({"missing"}))
