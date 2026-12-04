"""Local case workflow with injected extraction, reconciliation, and policy steps."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from . import documents
from .classify import PAGE_LABELS, unknown_page_issues
from .domain import AuditEvent, Candidate, CaseStatus, CourseParticipation, Evidence, ExtractionMode, FieldValue, Issue
from .domain import FollowUp, FollowUpKind, PageClass, ParticipationStatus, RuleResult, SourceDocument, SourceRecord, StoredExtractionMode, StudentCase
from .normalize import normalize, to_json
from .schema import DocumentRecord, RecordSpec
from .store import BlobStore, CaseStore, StaleCaseError

_FIELD_ISSUES = {"conflict", "missing", "redacted", "unreadable"}
_PROCESSING_RETRY_DELAY_SECONDS = 360


@dataclass
class Pipeline:
    classify: Callable[[list[documents.Page]], list[PageClass]]
    group: Callable[[list[PageClass], str, str], list[SourceDocument]]
    extract: Callable[[documents.Document, SourceDocument], list[SourceRecord]]
    reconcile: Callable[[list[SourceRecord], RecordSpec], tuple[dict[str, FieldValue], list[Issue]]]
    completeness: Callable[[dict[str, FieldValue], RecordSpec, set[str]], list[Issue]]
    match: Callable[[dict[str, FieldValue]], tuple[str | None, list[Issue]]]
    rules: Callable[[dict[str, FieldValue]], list[RuleResult]]
    rule_issues: Callable[[list[RuleResult]], list[Issue]]
    validation: Callable[[DocumentRecord, str], list[Issue]]
    roster_verify: Callable[[dict[str, FieldValue], list[dict], RecordSpec], tuple[dict[str, FieldValue], list[Issue], dict]] | None = None
    rules_source_name: str | None = None
    institution_id: str | None = None
    program_id: str | None = None
    rule_version: str | None = None
    required_documents: tuple[str, ...] = ()


class ReviewIssue(Issue):
    index: int
    requires_recovery: bool = False


class ReviewSummary(BaseModel):
    case_id: str
    status: CaseStatus
    extraction_mode: StoredExtractionMode
    school_id: str | None = None
    cohort_id: str | None = None
    institution_id: str | None = None
    program_id: str | None = None
    rule_version: str | None = None
    rule_version_stale: bool = False
    processing_retry_available: bool = False
    dual_credit_participating: bool = False
    has_packet: bool = False
    roster_id: str | None
    identity_links: list[dict] = Field(default_factory=list)
    student: dict[str, FieldValue]
    documents: list[SourceDocument]
    values: dict[str, FieldValue]
    open_issues: list[ReviewIssue]
    rules: list[RuleResult]
    rules_source_name: str | None = None
    participations: list[CourseParticipation] = Field(default_factory=list)
    follow_up: FollowUp | None = None
    audit: list[AuditEvent]


def _require_reason(reason: str) -> None:
    if not reason.strip():
        raise ValueError("A reason is required")


def _keep_resolutions(previous: list[Issue], current: list[Issue]) -> list[Issue]:
    resolved = {issue.model_dump_json(exclude={"resolved"}) for issue in previous if issue.resolved}
    unique: dict[str, Issue] = {}
    for issue in current:
        identity = issue.model_dump_json(exclude={"resolved"})
        if issue.resolved or identity in resolved:
            unique[identity] = issue.model_copy(update={"resolved": True})
        else:
            unique.setdefault(identity, issue)
    return list(unique.values())


class Service:
    def __init__(self, store: CaseStore, blobs: BlobStore, pipeline: Pipeline, spec: RecordSpec, *,
                 mode: ExtractionMode, approval_manifests: Sequence[str | Path] = ()) -> None:
        if mode not in ("fixture", "real"):
            raise ValueError("Extraction mode must be fixture or real")
        self.store = store
        self.blobs = blobs
        self.pipeline = pipeline
        self.spec = spec
        self._mode = mode
        self.approval_manifests = tuple(Path(p) for p in approval_manifests)

    @property
    def mode(self) -> ExtractionMode:
        return self._mode

    def create_case(self, filename: str, data: bytes, actor: str, *,
                    school_id: str | None = None, cohort_id: str | None = None,
                    institution_id: str | None = None, program_id: str | None = None,
                    dual_credit_participating: bool = True) -> StudentCase:
        if not data:
            raise ValueError("Cannot upload an empty file")
        sha = documents.sha256(data)
        key = self.blobs.put(f"sha256/{sha}", data)
        school = school_id.strip() if school_id and school_id.strip() else None
        cohort = cohort_id.strip() if cohort_id and cohort_id.strip() else None
        inst = institution_id.strip() if institution_id and institution_id.strip() else None
        prog = program_id.strip() if program_id and program_id.strip() else None
        upload = AuditEvent(kind="upload", actor=actor, detail={
            "filename": filename, "sha256": sha, "blob_key": key, "extraction_mode": self.mode,
            **({"school_id": school} if school else {}),
            **({"cohort_id": cohort} if cohort else {}),
            **({"institution_id": inst} if inst else {}),
            **({"program_id": prog} if prog else {}),
        })
        case = StudentCase(id=uuid4().hex, extraction_mode=self.mode, school_id=school, cohort_id=cohort,
                           institution_id=inst, program_id=prog,
                           dual_credit_participating=dual_credit_participating, audit=[upload])
        self.store.save(case, expected_version=None)
        return case

    def _merge_roster_records(self, existing: list[dict], incoming: list[dict]) -> list[dict]:
        """Deduplicate roster rows by (source_file, kind, source_row, key) while keeping newest data."""
        return list({(row.get("source_file"), row.get("kind"), row.get("source_row"), row.get("key")): row
                     for row in existing + incoming}.values())

    def _populate_roster_identity(self, values: dict[str, FieldValue], roster_records: list[dict]) -> dict[str, FieldValue]:
        """Populate missing student identity fields from roster rows without overwriting extracted or corrected values."""
        out = dict(values)
        mapping = {
            "fields.student.first_name": "first_name",
            "fields.student.last_name": "last_name",
            "fields.student.date_of_birth": "date_of_birth",
            "fields.student.student_id": "student_id",
            "fields.application.high_school_name": "high_school",
            "fields.application.graduation_year": "graduation_year",
        }
        for row in roster_records:
            vals = row.get("values") or {}
            src = row.get("source_file") or "roster"
            ev = Evidence(document_id=src, method="roster", snippet=f"roster row {row.get('source_row')}")
            for path, key in mapping.items():
                raw = (vals.get(key) or "").strip()
                if not raw:
                    continue
                cur = out.get(path)
                if cur is not None and (cur.corrected or cur.state == "present"):
                    continue
                norm = normalize(raw, self.spec.type_of(path))
                out[path] = FieldValue(path=path, raw=raw, normalized=to_json(norm), state="present", evidence=[ev])
        return out

    def create_or_update_roster_case(
        self,
        roster_key: str,
        roster_records: list[dict],
        actor: str,
        *,
        school_id: str | None = None,
        cohort_id: str | None = None,
        institution_id: str | None = None,
        program_id: str | None = None,
        existing_case_id: str | None = None,
        import_filename: str = "",
        roster_identity: tuple[str, str] | None = None,
    ) -> tuple[StudentCase, bool]:
        """Idempotently create or update a roster-backed student case.

        Returns `(case, created)`. Re-importing NEVER duplicates students, NEVER erases counselor corrections
        or confirmed identity links, and NEVER resets a processed/in_review/approved case back to roster_only.
        """
        if existing_case_id is not None:
            case, version = self.store.get(existing_case_id)
            created = False
            if case.status == "approved" or case.merged_into:
                return case, created
        else:
            case = StudentCase(
                id=uuid4().hex,
                extraction_mode=self.mode,
                status="roster_only",
                school_id=school_id,
                cohort_id=cohort_id,
                institution_id=institution_id,
                program_id=program_id,
                dual_credit_participating=False,
                roster_id=roster_key,
            )
            version = None
            created = True

        case.roster_records = self._merge_roster_records(case.roster_records, roster_records)
        if not case.roster_id:
            case.roster_id = roster_key
        if school_id and not case.school_id:
            case.school_id = school_id
        if cohort_id and not case.cohort_id:
            case.cohort_id = cohort_id
        if institution_id and not case.institution_id:
            case.institution_id = institution_id
        if program_id and not case.program_id:
            case.program_id = program_id

        # Populate identity + compatible roster fields without ever touching corrected values.
        case.audit.append(AuditEvent(
            kind="import_roster", actor=actor,
            detail={"roster_key": roster_key, "filename": import_filename, "rows": len(roster_records),
                    "created": created},
        ))
        self._refresh_roster_evidence(case, actor)
        self.store.save(case, expected_version=version, roster_identity=roster_identity)
        return case, created

    def _verify_roster_values(self, case: StudentCase, values: dict[str, FieldValue]) -> tuple[list[Issue], dict]:
        roster_issues: list[Issue] = []
        summary = {}
        baselines = {}
        if self.pipeline.roster_verify is not None and case.roster_records:
            verified, roster_issues, summary = self.pipeline.roster_verify(values, case.roster_records, self.spec)
            baselines = {path: value for path, value in values.items()
                         if path in verified and verified[path] != value and not value.corrected}
            values = verified
        case.values = {**values, **{path: value for path, value in case.values.items() if value.corrected}}
        case.roster_baselines = baselines
        return roster_issues, summary

    def _refresh_roster_evidence(self, case: StudentCase, actor: str) -> None:
        values = {path: value if value.corrected else case.roster_baselines.get(path, value)
                  for path, value in case.values.items()
                  if value.corrected or not value.evidence or any(source.method != "roster" for source in value.evidence)}
        values = self._populate_roster_identity(values, case.roster_records)
        roster_issues, _ = self._verify_roster_values(case, values)
        incoming = [issue for issue in roster_issues if not self._superseded(issue, case.values)]
        refresh_rules = case.status in ("processed", "in_review")
        kept = [issue for issue in case.issues if issue.resolved or (
            not (issue.kind == "conflict" and any(source.method == "roster" for source in issue.evidence))
            and (not refresh_rules or issue.kind != "rule_unknown")
        )]
        evaluated = self._evaluate_rules(case, actor) if refresh_rules else []
        case.issues = _keep_resolutions(case.issues, [*kept, *incoming, *evaluated])

    def attach_packet(self, case_id: str, filename: str, data: bytes, actor: str) -> StudentCase:
        """Attach an uploaded packet PDF/PNG/JPEG to an existing student case (roster-first workflow)."""
        if not data:
            raise ValueError("Cannot upload an empty file")
        case, version = self.store.get(case_id)
        if case.status == "approved":
            raise ValueError("Reopen the approved case before attaching a new packet")
        if case.merged_into is not None:
            raise ValueError("Cannot attach a packet to a merged case")
        sha = documents.sha256(data)
        previous = self._latest_upload(case)
        if previous is not None and sha == previous["sha256"]:
            return case
        key = self.blobs.put(f"sha256/{sha}", data)
        detail = {"filename": filename, "sha256": sha, "blob_key": key, "extraction_mode": self.mode}
        case.dual_credit_participating = True
        case.status = "uploaded"
        case.documents = []
        case.values = {}
        case.roster_baselines = {}
        case.issues = []
        case.rules = []
        if case.roster_records:
            self._refresh_roster_evidence(case, actor)
        case.audit.append(AuditEvent(kind="attach_packet", actor=actor, detail=detail))
        case.audit.append(AuditEvent(kind="upload", actor=actor, detail=detail))
        self.store.save(case, expected_version=version)
        return case

    def link_identity(self, case_id: str, linked_key: str, source_kind: str, actor: str, reason: str,
                      extra_roster_records: list[dict] | None = None) -> StudentCase:
        """Record an audited, counselor-confirmed identity link so future re-imports reuse it automatically."""
        _require_reason(reason)
        lk = linked_key.strip()
        if not lk:
            raise ValueError("A linked_key is required")
        case, version = self.store.get(case_id)
        if extra_roster_records and (case.status == "approved" or case.merged_into):
            return case
        link = {"student_key": case.roster_id or case.id, "linked_key": lk,
                "source_kind": source_kind, "actor": actor, "reason": reason}
        if not any(x.get("linked_key") == lk and x.get("source_kind") == source_kind for x in case.identity_links):
            case.identity_links.append(link)
        if extra_roster_records:
            case.roster_records = self._merge_roster_records(case.roster_records, extra_roster_records)
        case.audit.append(AuditEvent(kind="link_identity", actor=actor, new=lk, reason=reason, detail=link))
        if extra_roster_records:
            self._refresh_roster_evidence(case, actor)
        self.store.save(case, expected_version=version,
                        roster_identity=(source_kind, lk) if extra_roster_records else None)
        return case

    def set_dual_credit_participating(self, case_id: str, participating: bool, actor: str, reason: str) -> StudentCase:
        """Explicitly mark whether an enrolled student is participating in dual credit (distinct from enrollment/approval)."""
        _require_reason(reason)
        case, version = self.store.get(case_id)
        old = case.dual_credit_participating
        case.dual_credit_participating = bool(participating)
        case.audit.append(AuditEvent(kind="update_context", actor=actor, old=str(old), new=str(bool(participating)),
                                     reason=reason, detail={"dual_credit_participating": bool(participating)}))
        self.store.save(case, expected_version=version)
        return case

    def get_case(self, case_id: str) -> StudentCase:
        case, _ = self.store.get(case_id)
        return case

    def list_cases(self, *, include_merged: bool = False) -> list[StudentCase]:
        return [case for case in self.store.list() if include_merged or case.merged_into is None]

    @staticmethod
    def _latest_upload(case: StudentCase) -> dict | None:
        return next((event.detail for event in reversed(case.audit) if event.kind == "upload"), None)

    @staticmethod
    def _processing_intent(case: StudentCase) -> AuditEvent | None:
        return next((event for event in reversed(case.audit)
                     if event.kind in ("queue_process", "upload", "label_page")), None)

    def candidate_students_for_packet(self, packet_case_id: str, *, cohort_id: str | None = None,
                                      school_id: str | None = None, q: str | None = None) -> list[dict]:
        from .cohorts import _case_student_name, _existing_primary_rows, case_identifiers
        from .match import match_student
        from .workflow import identity_from

        packet = self.get_case(packet_case_id)
        if school_id is not None and packet.school_id is not None and school_id != packet.school_id:
            raise PermissionError("Cannot look up packet candidates across schools")
        school = school_id if school_id is not None else packet.school_id
        query = (q or "").strip().casefold()
        identity = identity_from(packet.values).model_copy(update=case_identifiers(packet))
        candidates = []
        for case in self.list_cases():
            if case.roster_id is None or case.school_id != school or case.id == packet.id:
                continue
            if cohort_id is not None and case.cohort_id != cohort_id:
                continue
            name = _case_student_name(case)
            identifiers = case_identifiers(case)
            if query and not any(query in str(value).casefold() for value in (name, case.roster_id, *identifiers.values())):
                continue
            rows, _, links = _existing_primary_rows([case])
            scored = match_student(identity, rows, links)
            best = scored.candidates[0] if scored.candidates else None
            candidates.append({
                "case_id": case.id, "student_name": name, "roster_id": case.roster_id,
                "identifiers": identifiers, "has_packet": self._latest_upload(case) is not None,
                "score": best.score if best else 0, "reasons": best.reasons if best else [],
                "status": case.status,
            })
        return sorted(candidates, key=lambda item: (-item["score"], item["student_name"], item["case_id"]))

    def assign_unmatched_packet(self, packet_case_id: str, target_case_id: str, actor: str, reason: str, *,
                                allowed_school_id: str | None = None, allow_cross_cohort: bool = False) -> StudentCase:
        from .cohorts import case_identifiers
        from .domain import now
        from .match import IdentityLink, normalize_id

        _require_reason(reason)
        if packet_case_id == target_case_id:
            raise ValueError("Cannot assign a packet to its own case")
        packet, packet_version = self.store.get(packet_case_id)
        target, target_version = self.store.get(target_case_id)
        if allowed_school_id is not None and any(
            case.school_id is not None and case.school_id != allowed_school_id for case in (packet, target)
        ):
            raise PermissionError("Case belongs to another school")
        if packet.school_id is not None and target.school_id is not None and packet.school_id != target.school_id:
            raise PermissionError("Cannot reassign a packet across schools")
        if (packet.cohort_id is not None and target.cohort_id is not None
                and packet.cohort_id != target.cohort_id and not allow_cross_cohort):
            raise PermissionError("Cannot reassign a packet across cohorts")
        if packet.merged_into == target.id:
            return target
        if packet.merged_into is not None or packet.roster_id is not None or self._latest_upload(packet) is None:
            raise ValueError("Source must be an active unmatched packet")
        if packet.status in ("approved", "processing"):
            raise ValueError("Cannot move an approved packet or a packet being processed")
        if target.merged_into is not None or target.roster_id is None or target.status == "approved":
            raise ValueError("Target must be an active, unapproved roster student")
        if self._latest_upload(target) is not None or target.documents:
            raise ValueError("Target already has a packet")

        event = AuditEvent(kind="assign_packet", actor=actor, old=packet.id, new=target.id, reason=reason,
                           detail={"source_case_id": packet.id, "target_case_id": target.id})
        target.documents.extend(packet.documents)
        for path, incoming in packet.values.items():
            existing = target.values.get(path)
            if existing is None:
                target.values[path] = incoming
                continue
            keep, other = (existing, incoming) if existing.corrected else (incoming, existing)
            readings = list(keep.candidates)
            for reading in [*other.candidates, Candidate(raw=other.raw, state=other.state,
                                                         evidence=other.evidence[0] if other.evidence else None)]:
                if reading.raw != keep.raw and reading not in readings:
                    readings.append(reading)
            target.values[path] = keep.model_copy(update={
                "candidates": readings,
                "evidence": keep.evidence + [item for item in other.evidence if item not in keep.evidence],
            })
        target.issues.extend(issue.model_copy(update={"resolved": True}) if issue.kind == "ambiguous_match" else issue
                             for issue in packet.issues)
        target.participations.extend(packet.participations)
        target.audit = sorted([*target.audit, *packet.audit, event], key=lambda entry: entry.ts)
        target.dual_credit_participating = True
        if target.status == "roster_only" and packet.status != "roster_only":
            target.status = packet.status
        identifiers = case_identifiers(packet)
        for key in ("student_id", "act_id"):
            identifier = normalize_id(identifiers.get(key))
            if identifier:
                linked_key = identifier if key == "student_id" else f"act:{identifier}"
                target.identity_links.append(IdentityLink(
                    student_key=target.roster_id, linked_key=linked_key, source_kind="packet",
                    actor=actor, reason=reason, ts=now(),
                ).model_dump())
        if target.documents:
            previous_issues = target.issues
            target.issues = [issue for issue in target.issues if issue.kind != "rule_unknown"]
            if self.pipeline.roster_verify is not None:
                issues, summary = self._verify_roster_values(target, target.values)
                target.issues.extend(issue for issue in issues if not self._superseded(issue, target.values))
                target.audit.append(AuditEvent(kind="reconcile", actor=actor,
                                               detail={"roster_cross_verify": summary}))
            target.issues.extend(self._completeness(target))
            target.issues.extend(self._evaluate_rules(target, actor))
            target.issues = _keep_resolutions(previous_issues, target.issues)
        packet.merged_into = target.id
        packet.audit.append(event)
        self.store.assign_packet(target, packet, target_version=target_version, packet_version=packet_version)
        return target

    def mark_processing(self, case_id: str, actor: str, *, job_id: str | None = None,
                        reuse: bool = False, expected_intent: AuditEvent | None = None) -> tuple[StudentCase, str]:
        case, version = self.store.get(case_id)
        upload = self._latest_upload(case)
        if upload is None or case.merged_into is not None or case.status == "approved":
            raise ValueError("Only an active, unapproved case with a packet can be queued")
        digest = upload["sha256"]
        current = self._processing_intent(case)
        if expected_intent is not None and current != expected_intent:
            raise StaleCaseError("The packet changed. Refresh the case before reprocessing.")
        if (reuse and case.status in ("processing", "failed") and current is not None and current.kind == "queue_process"
                and current.detail.get("upload_sha256") == digest and current.detail.get("job_id")):
            job_id = current.detail["job_id"]
            if case.status == "processing":
                return case, digest
        case.status = "processing"
        case.audit.append(AuditEvent(kind="queue_process", actor=actor,
                                     detail={"job_id": job_id, "upload_sha256": digest}))
        self.store.save(case, expected_version=version)
        return case, digest

    def mark_failed(self, case_id: str, actor: str, error: str, *, job_id: str | None = None,
                    expected_version: int | None = None) -> StudentCase:
        case, version = self.store.get(case_id)
        if expected_version is not None and version != expected_version:
            raise StaleCaseError(f"Case {case_id} has changed since version {expected_version}")
        if case.merged_into is not None or case.status == "approved":
            return case
        if job_id is not None:
            if any(event.kind == "reconcile" and event.detail.get("job_id") == job_id for event in case.audit):
                return case
            queued = next((event for event in reversed(case.audit) if event.kind == "queue_process"), None)
            if queued and (self._processing_intent(case) is not queued
                           or queued.detail.get("job_id") not in (None, job_id)):
                return case
        case.status = "failed"
        failure = Issue(kind="unreadable", severity="blocking", message=f"Extraction failed: {error}")
        if failure not in case.issues:
            case.issues.append(failure)
        case.audit.append(AuditEvent(kind="extract", actor=actor, detail={"job_id": job_id, "error": error}))
        self.store.save(case, expected_version=version)
        return case

    def _job_completed(self, case: StudentCase, job_id: str, expected_upload_sha256: str | None) -> bool:
        reconciliations = [event for event in case.audit if event.kind == "reconcile"]
        if any(event.detail.get("job_id") == job_id for event in reconciliations):
            return True
        upload = self._latest_upload(case)
        last_change = next((event for event in reversed(case.audit)
                            if event.kind in ("reconcile", "label_page")), None)
        return bool(case.status in ("processed", "in_review", "approved") and last_change is not None
                    and last_change.kind == "reconcile" and reconciliations and upload
                    and expected_upload_sha256 is not None
                    and reconciliations[-1].detail.get("upload_sha256") == expected_upload_sha256 == upload["sha256"])

    def process_case(self, case_id: str, actor: str, *, job_id: str | None = None,
                     expected_upload_sha256: str | None = None, retry_extraction_errors: bool = False,
                     expected_version: int | None = None,
                     expected_intent: AuditEvent | None = None) -> StudentCase:
        case, version = self.store.get(case_id)
        if expected_version is not None and version != expected_version:
            raise StaleCaseError(f"Case {case_id} has changed since version {expected_version}")
        if expected_intent is not None and self._processing_intent(case) != expected_intent:
            raise StaleCaseError("The packet changed. Refresh the case before reprocessing.")
        if case.merged_into is not None:
            raise ValueError("Cannot process a merged packet")
        upload = self._latest_upload(case)
        if job_id is not None and self._job_completed(case, job_id, expected_upload_sha256):
            return case
        if case.status == "approved":
            raise ValueError("Reopen the approved case before processing it again")
        if case.extraction_mode == "unknown":
            raise ValueError("Case extraction mode is unknown. Upload the packet again to process it.")
        if case.extraction_mode != self.mode:
            raise ValueError(f"Case extraction mode is {case.extraction_mode}. Run the app in that mode to process it.")
        if upload is None:
            raise ValueError("Upload or attach a packet before processing this student")
        if expected_upload_sha256 is not None and expected_upload_sha256 != upload["sha256"]:
            raise ValueError("Uploaded packet SHA-256 does not match the processing job")
        filename = upload["filename"]
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / f"packet{Path(filename).suffix}"
            path.write_bytes(self.blobs.get(upload["blob_key"]))
            doc = documents.load(path, doc_id=case.id, approval_manifests=self.approval_manifests)
            records, issues = self._read_packet(
                case, doc, filename, upload["sha256"], actor, retry_extraction_errors=retry_extraction_errors,
            )

        values, conflicts = self.pipeline.reconcile(records, self.spec)
        case.roster_baselines = {}
        case.values = {**values, **{path: value for path, value in case.values.items() if value.corrected}}
        if case.roster_records:
            case.values = self._populate_roster_identity(case.values, case.roster_records)
        issues.extend(issue for issue in conflicts if not self._superseded(issue, case.values))
        reconciliation = {"values": len(case.values), "upload_sha256": upload["sha256"], "job_id": job_id}
        case.audit.append(AuditEvent(kind="reconcile", actor=actor, detail=reconciliation))

        if self.pipeline.roster_verify is not None and case.roster_records:
            r_issues, r_summary = self._verify_roster_values(case, case.values)
            issues.extend(issue for issue in r_issues if not self._superseded(issue, case.values))
            case.audit.append(AuditEvent(kind="reconcile", actor=actor, detail={**reconciliation, "roster_cross_verify": r_summary}))

        completeness = self._completeness(case)
        validation = [issue for record in records
                      for issue in self.pipeline.validation(record.record, record.document_id)]
        case.audit.append(AuditEvent(
            kind="validate", actor=actor,
            detail={"completeness_issues": len(completeness), "validation_issues": len(validation)},
        ))
        evaluated = self._evaluate(case, actor)
        case.issues = _keep_resolutions(case.issues, [*issues, *completeness, *validation, *evaluated])
        case.status = "processed"
        self.store.save(case, expected_version=version)
        return case

    def _read_packet(self, case: StudentCase, doc: documents.Document, filename: str, sha: str,
                     actor: str, *, retry_extraction_errors: bool = False) -> tuple[list[SourceRecord], list[Issue]]:
        classified = {result.page: result for result in self.pipeline.classify(list(doc.pages))}
        previous = [source for source in case.documents if source.sha256 == sha]
        overrides = {event.detail["page"]: event.new for event in case.audit
                     if event.kind == "label_page" and event.detail["upload_sha256"] == sha}
        for page, label in overrides.items():
            classified[page] = PageClass(page=page, label=label, confidence=1, labeled_by_reviewer=True,
                                         signals=["Document type entered by counselor"])
        classes = [classified.get(page.number) or PageClass(page=page.number, label="unknown", confidence=0)
                   for page in doc.pages]
        case.documents = self.pipeline.group(classes, filename, sha)
        if overrides:
            original_ids = {(source.label, tuple(source.pages)): source.id for source in previous}
            for source in case.documents:
                source.id = original_ids.get((source.label, tuple(source.pages)), f"{sha[:8]}-p{source.pages[0]}")
                source.previous_ids = sorted({identifier for old in previous
                                              if not set(old.pages).isdisjoint(source.pages)
                                              for identifier in (old.id, *old.previous_ids)} - {source.id})
        by_page = {page: source for source in case.documents for page in source.pages}
        unknown = [c.page for c in classes
                   if c.label == "unknown" or c.page not in by_page or by_page[c.page].label == "unknown"]
        issues = [Issue(kind="unknown_page", severity="blocking", message=f"Page {page} could not be classified",
                        evidence=[Evidence(document_id=by_page[page].id if page in by_page else doc.id,
                                           page=page, method="classifier",
                                           snippet=(classified[page].signals or [None])[0]
                                           if page in classified else None)]) for page in unknown]
        issues.extend(issue for issue in unknown_page_issues(case.documents) if issue.kind == "validation")
        case.audit.append(AuditEvent(kind="classify", actor=actor, detail={"pages": len(classes), "unknown": unknown}))
        records = []
        for source in case.documents:
            if source.label == "unknown":
                continue
            try:
                extracted = self.pipeline.extract(doc, source)
            except Exception as exc:
                if retry_extraction_errors:
                    raise
                error = f"{type(exc).__name__}: {exc}"
                evidence = [Evidence(document_id=source.id, page=page) for page in source.pages]
                issues.append(Issue(kind="unreadable", severity="blocking", message=f"Extraction failed: {error}",
                                    evidence=evidence))
                case.audit.append(AuditEvent(kind="extract", actor=actor, evidence=evidence,
                                             detail={"document_id": source.id, "error": error}))
                continue
            records.extend(extracted)
            case.audit.append(AuditEvent(kind="extract", actor=actor, detail={"document_id": source.id,
                                         "methods": [record.method for record in extracted]}))
        return records, issues

    def _completeness(self, case: StudentCase) -> list[Issue]:
        labels = {document.label for document in case.documents}
        return [*self.pipeline.completeness(case.values, self.spec, labels), *self._missing_documents(labels)]

    def _missing_documents(self, labels: set[str]) -> list[Issue]:
        return [Issue(kind="missing_document", severity="blocking",
                      message=f"Required document missing: {label.replace('_', ' ')}")
                for label in dict.fromkeys(self.pipeline.required_documents) if label not in labels]

    def set_page_label(self, case_id: str, page: int, label: str, upload_sha: str,
                       actor: str, reason: str) -> StudentCase:
        _require_reason(reason)
        if label not in PAGE_LABELS or label == "unknown":
            raise ValueError("Choose a supported document type")
        case, version = self._reviewable(case_id)
        upload = self._latest_upload(case)
        if upload is None or upload["sha256"] != upload_sha:
            raise StaleCaseError("The packet changed. Refresh the case before labeling this page.")
        source = next((doc for doc in case.documents if page in doc.pages and doc.sha256 == upload_sha), None)
        selected = next((entry for entry in source.page_classes if entry.page == page), None) if source else None
        if source is None or (source.label != "unknown" and not (selected and selected.labeled_by_reviewer)):
            raise ValueError("Only an unclassified or previously labeled page can be labeled")
        last = next((event for event in reversed(case.audit) if event.kind == "label_page"
                     and event.detail == {"page": page, "upload_sha256": upload_sha}), None)
        if last and last.new == label:
            return case
        case.audit.append(AuditEvent(kind="label_page", actor=actor, old=source.label, new=label, reason=reason,
                                     detail={"page": page, "upload_sha256": upload_sha}))
        self.store.save(case, expected_version=version)
        return case

    def _evaluate(self, case: StudentCase, actor: str) -> list[Issue]:
        previous = case.roster_id
        matched = None
        match_issues: list[Issue] = []
        reason = None
        restored_id = previous
        automatic = confirmed = False
        overwritten_ids: set[str] = set()
        for event in reversed(case.audit):
            if event.kind == "import_roster":
                confirmed = True
                roster_key = event.detail.get("roster_key")
                if isinstance(roster_key, str) and roster_key in overwritten_ids:
                    restored_id = roster_key
                if event.detail.get("created"):
                    break
            if event.kind == "assign_packet" and event.new == case.id:
                confirmed = True
                restored_id = previous
                break
            if event.kind == "match":
                if event.detail.get("manual"):
                    confirmed = True
                    restored_id = previous
                    break
                if "automatic_match" in event.detail and event.detail["automatic_match"] == event.new:
                    automatic |= event.new == previous
                    if event.old and event.old != event.new:
                        overwritten_ids.add(event.old)
        if restored_id != previous:
            case.roster_id = restored_id
            reason = "Restored imported roster ID after an automatic match overwrote it"
        elif not case.roster_records and not confirmed and (previous is None or automatic):
            matched, match_issues = self.pipeline.match(case.values)
            case.roster_id = matched
        case.audit.append(AuditEvent(kind="match", actor=actor, old=previous, new=case.roster_id,
                                     reason=reason, detail={"automatic_match": matched}))
        return [*match_issues, *self._evaluate_rules(case, actor)]

    def _evaluate_rules(self, case: StudentCase, actor: str) -> list[Issue]:
        case.institution_id = self.pipeline.institution_id or case.institution_id
        case.program_id = self.pipeline.program_id or case.program_id
        case.rule_version = self.pipeline.rule_version
        case.rules = self.pipeline.rules(case.values)
        case.audit.append(AuditEvent(kind="rules", actor=actor, detail={
            "outcomes": {rule.rule_id: rule.outcome for rule in case.rules},
            "source_name": self.pipeline.rules_source_name,
            "institution_id": case.institution_id,
            "program_id": case.program_id,
            "rule_version": case.rule_version,
        }))
        return self.pipeline.rule_issues(case.rules)

    def reevaluate_rules(self, case_id: str, actor: str) -> StudentCase:
        case, version = self._reviewable(case_id)
        if self.pipeline.rule_version is None or case.rule_version == self.pipeline.rule_version:
            return case
        latest_review = next((event for event in reversed(case.audit)
                              if event.kind in ("reconcile", "label_page", "upload")), None)
        if latest_review is None or latest_review.kind != "reconcile":
            raise ValueError("Process the case before evaluating the current rules")
        kept = [issue for issue in case.issues if issue.kind not in ("rule_unknown", "missing_document")]
        case.issues = [*kept, *self._missing_documents({doc.label for doc in case.documents}),
                       *self._evaluate_rules(case, actor)]
        self.store.save(case, expected_version=version)
        return case

    @staticmethod
    def _superseded(issue: Issue, values: dict[str, FieldValue]) -> bool:
        value = values.get(issue.path) if issue.path is not None else None
        return issue.kind in _FIELD_ISSUES and value is not None and value.corrected and value.state == "present"

    def _reviewable(self, case_id: str) -> tuple[StudentCase, int]:
        case, version = self.store.get(case_id)
        if case.status == "approved":
            raise ValueError("Reopen the approved case before making changes")
        if case.status not in ("processed", "in_review") or case.merged_into is not None:
            raise ValueError("Process the case before reviewing it")
        return case, version

    def correct_value(self, case_id: str, path: str, new_raw: str, actor: str, reason: str,
                      evidence: Evidence | None = None) -> StudentCase:
        _require_reason(reason)
        case, version = self._reviewable(case_id)
        old = case.values.get(path)
        if old is None and not any(issue.path == path for issue in case.issues):
            if not any(path == f"fields.{field.path}" for field in self.spec.fields):
                raise KeyError(path)
        normalized = normalize(new_raw, self.spec.type_of(path))
        if normalized is None:
            raise ValueError(f"The correction for {path} is empty or unparseable")
        old = old if old is not None else FieldValue(path=path)
        supplied_evidence = [evidence] if evidence is not None else []
        if old.corrected and old.raw == new_raw:
            previous = next((event for event in reversed(case.audit)
                             if event.kind == "correct" and event.path == path), None)
            if previous is not None and (previous.actor, previous.reason, previous.evidence) == (
                actor, reason, supplied_evidence,
            ):
                return case
        supporting_evidence = list(old.evidence)
        if evidence is not None and evidence not in supporting_evidence:
            supporting_evidence.append(evidence)
        case.values[path] = old.model_copy(update={
            "raw": new_raw,
            "normalized": to_json(normalized),
            "state": "present",
            "needs_review": False,
            "corrected": True,
            "original_raw": old.original_raw if old.corrected else old.raw,
            "evidence": supporting_evidence,
        })
        case.audit.append(AuditEvent(kind="correct", actor=actor, path=path, old=old.raw, new=new_raw, reason=reason,
                                     evidence=supplied_evidence,
                                     detail={"previous_value": old.model_dump(mode="json")}))
        kept = [issue for issue in case.issues if issue.kind not in ("ambiguous_match", "rule_unknown")
                and not (issue.path == path and self._superseded(issue, case.values))]
        case.issues = _keep_resolutions(case.issues, [*kept, *self._completeness(case), *self._evaluate(case, actor)])
        case.status = "in_review"
        self.store.save(case, expected_version=version)
        return case

    def resolve_issue(self, case_id: str, index: int, actor: str, note: str,
                      *, expected: Issue | None = None) -> StudentCase:
        case, version = self._reviewable(case_id)
        if not 0 <= index < len(case.issues):
            raise IndexError(f"No issue at index {index}")
        issue = case.issues[index]
        if self._requires_recovery(case, issue):
            raise ValueError("Recover the missing evidence, correct the value, or record an approval override")
        if expected is not None and issue.model_copy(update={"resolved": False}) != expected:
            raise StaleCaseError("The issue changed. Refresh the case before resolving it.")
        if issue.resolved:
            return case
        case.issues[index] = issue.model_copy(update={"resolved": True})
        case.audit.append(AuditEvent(
            kind="resolve_issue", actor=actor, path=issue.path, reason=note, evidence=issue.evidence,
            detail={"index": index, "issue": issue.model_dump(mode="json")},
        ))
        case.status = "in_review"
        self.store.save(case, expected_version=version)
        return case

    @staticmethod
    def _requires_recovery(case: StudentCase, issue: Issue) -> bool:
        if issue.kind in ("missing_document", "unknown_page"):
            return True
        if issue.severity != "blocking" or issue.kind not in _FIELD_ISSUES or issue.path is None:
            return False
        value = case.values.get(issue.path)
        return (value is None or value.state != "present" or value.needs_review
                or (issue.path.endswith("signature_present") and value.normalized is not True))

    def _review_issues(self, case: StudentCase) -> list[Issue]:
        if case.status not in ("processed", "in_review"):
            return case.issues
        issues = [
            issue.model_copy(update={"resolved": False})
            if issue.resolved and self._requires_recovery(case, issue) else issue
            for issue in case.issues
        ]
        known_pages = {item.page for issue in issues if issue.kind == "unknown_page" and issue.severity == "blocking"
                       for item in issue.evidence}
        issues.extend(issue.model_copy(update={"severity": "blocking"})
                      for issue in unknown_page_issues(case.documents)
                      if issue.kind == "unknown_page" and issue.evidence[0].page not in known_pages)
        observed = {(issue.kind, issue.path, issue.message if issue.path is None else None) for issue in issues}
        completeness = (self._completeness(case) if case.documents
                        else self._missing_documents(set()))
        issues.extend(issue for issue in completeness
                      if (issue.kind, issue.path, issue.message if issue.path is None else None) not in observed)
        return issues

    def set_match(self, case_id: str, roster_id: str, actor: str, reason: str) -> StudentCase:
        _require_reason(reason)
        if not roster_id.strip():
            raise ValueError("A roster ID is required")
        case, version = self._reviewable(case_id)
        previous = next((event for event in reversed(case.audit)
                         if event.kind == "match" and event.detail.get("manual")), None)
        if previous is not None and (previous.new, previous.actor, previous.reason) == (roster_id, actor, reason):
            return case
        case.audit.append(AuditEvent(kind="match", actor=actor, old=case.roster_id, new=roster_id, reason=reason,
                                     detail={"manual": True}))
        case.roster_id = roster_id
        case.issues = [issue.model_copy(update={"resolved": True}) if issue.kind == "ambiguous_match" else issue
                       for issue in case.issues]
        case.status = "in_review"
        self.store.save(case, expected_version=version)
        return case

    def approve(self, case_id: str, actor: str, note: str, override: bool = False, *,
                expected_blockers: list[Issue] | None = None, expected_upload_sha256: str | None = None) -> StudentCase:
        case, version = self.store.get(case_id)
        if case.status == "approved":
            return case
        if case.status not in ("processed", "in_review") or case.merged_into is not None:
            raise ValueError("Process the case before approving it")
        if self.pipeline.rule_version is not None and case.rule_version != self.pipeline.rule_version:
            raise ValueError("Evaluate the current rules before approving the case")
        upload = self._latest_upload(case)
        if expected_upload_sha256 is not None and (upload is None or upload["sha256"] != expected_upload_sha256):
            raise StaleCaseError("The packet changed. Refresh the case before approving.")
        if upload is not None:
            decision = next((event for event in reversed(case.audit)
                             if event.kind in ("reconcile", "label_page", "upload")), None)
            if decision is None or decision.kind != "reconcile":
                raise ValueError("Process the case before approving the current packet")
        blocking = [issue for issue in self._review_issues(case) if issue.severity == "blocking" and not issue.resolved]
        if expected_blockers is not None and blocking != expected_blockers:
            raise StaleCaseError("The blocking issues changed. Review the case before approving.")
        if blocking and not override:
            raise ValueError(f"Cannot approve a case with {len(blocking)} unresolved blocking issue(s)")
        if override and not note.strip():
            raise ValueError("An approval override requires a note")
        case.audit.append(AuditEvent(kind="approve", actor=actor, reason=note, old=case.status, new="approved",
                                     detail={"override": override,
                                             "blocking_issues": [issue.model_dump(mode="json") for issue in blocking]}))
        case.status = "approved"
        self.store.save(case, expected_version=version)
        return case

    def reopen(self, case_id: str, actor: str, reason: str) -> StudentCase:
        _require_reason(reason)
        case, version = self.store.get(case_id)
        if case.status != "approved":
            last = next((event for event in reversed(case.audit) if event.kind in ("approve", "reopen")), None)
            if last is not None and last.kind == "reopen":
                return case
            raise ValueError("Only an approved case can be reopened")
        case.status = "in_review"
        case.audit.append(AuditEvent(kind="reopen", actor=actor, reason=reason, old="approved", new="in_review"))
        self.store.save(case, expected_version=version)
        return case

    def update_context(self, case_id: str, actor: str, reason: str, *,
                       cohort_id: str | None = None, institution_id: str | None = None,
                       program_id: str | None = None) -> StudentCase:
        _require_reason(reason)
        case, version = self.store.get(case_id)
        before = {"cohort_id": case.cohort_id, "institution_id": case.institution_id, "program_id": case.program_id}
        if cohort_id is not None:
            case.cohort_id = cohort_id.strip() or None
        if institution_id is not None:
            case.institution_id = institution_id.strip() or None
        if program_id is not None:
            case.program_id = program_id.strip() or None
        after = {"cohort_id": case.cohort_id, "institution_id": case.institution_id, "program_id": case.program_id}
        if after == before:
            return case
        case.audit.append(AuditEvent(kind="update_context", actor=actor, reason=reason,
                                     detail={"before": before, "after": after}))
        self.store.save(case, expected_version=version)
        return case

    def upsert_participation(self, case_id: str, course_id: str, status: ParticipationStatus, actor: str,
                             reason: str, *, title: str | None = None, partner_course_id: str | None = None,
                             term: str | None = None, evidence: Evidence | None = None) -> StudentCase:
        """Record an evidence-backed course participation state (applied, eligible, enrolled, in_progress,
        completed, credit_confirmed). Distinct from case approval: approval never mutates participation."""
        _require_reason(reason)
        cid = course_id.strip()
        if not cid:
            raise ValueError("A course_id is required")
        case, version = self.store.get(case_id)
        existing_idx = next((i for i, p in enumerate(case.participations) if p.course_id == cid), None)
        old_status = case.participations[existing_idx].status if existing_idx is not None else None
        ev_list = list(case.participations[existing_idx].evidence) if existing_idx is not None else []
        if evidence is not None and evidence not in ev_list:
            ev_list.append(evidence)
        entry = CourseParticipation(
            course_id=cid,
            title=title.strip() if title and title.strip() else (case.participations[existing_idx].title if existing_idx is not None else None),
            partner_course_id=partner_course_id.strip() if partner_course_id and partner_course_id.strip() else (case.participations[existing_idx].partner_course_id if existing_idx is not None else None),
            term=term.strip() if term and term.strip() else (case.participations[existing_idx].term if existing_idx is not None else None),
            status=status,
            evidence=ev_list,
        )
        if existing_idx is not None:
            case.participations[existing_idx] = entry
        else:
            case.participations.append(entry)
        case.audit.append(AuditEvent(
            kind="update_participation", actor=actor, path=f"participations.{cid}",
            old=old_status, new=status, reason=reason,
            evidence=[evidence] if evidence is not None else [],
            detail=entry.model_dump(mode="json"),
        ))
        self.store.save(case, expected_version=version)
        return case

    def set_follow_up(self, case_id: str, kind: FollowUpKind, due_at: str, actor: str,
                      note: str | None = None, *, expected: FollowUp | None | Literal["any"] = "any") -> StudentCase:
        """Schedule or reschedule a follow-up, optionally checking the caller's snapshot."""
        follow_up = FollowUp(kind=kind, due_at=due_at, note=note)
        case, version = self.store.get(case_id)
        if case.follow_up == follow_up:
            return case
        if expected != "any" and case.follow_up != expected:
            raise StaleCaseError("The follow-up changed. Refresh the case before rescheduling it.")
        previous = case.follow_up
        case.follow_up = follow_up
        case.audit.append(AuditEvent(
            kind="follow_up", actor=actor,
            old=previous.due_at if previous is not None else None,
            new=follow_up.due_at,
            detail={
                "action": "reschedule" if previous is not None else "schedule",
                "previous": previous.model_dump(mode="json") if previous is not None else None,
                "follow_up": follow_up.model_dump(mode="json"),
            },
        ))
        self.store.save(case, expected_version=version)
        return case

    def clear_follow_up(self, case_id: str, actor: str, *, expected: FollowUp | None = None) -> StudentCase:
        """Clear the case's active follow-up. Clearing an already clear case is a no-op."""
        case, version = self.store.get(case_id)
        if case.follow_up is None:
            return case
        if expected is not None and case.follow_up != expected:
            raise StaleCaseError("The follow-up changed. Refresh the case before clearing it.")
        previous = case.follow_up
        case.follow_up = None
        case.audit.append(AuditEvent(
            kind="follow_up", actor=actor, old=previous.due_at, new=None,
            detail={"action": "clear", "previous": previous.model_dump(mode="json")},
        ))
        self.store.save(case, expected_version=version)
        return case

    def review_summary(self, case_id: str) -> ReviewSummary:
        case = self.get_case(case_id)
        student = {path.removeprefix("fields.student."): value for path, value in case.values.items()
                   if path.startswith("fields.student.")}
        open_issues = [ReviewIssue(index=index, requires_recovery=self._requires_recovery(case, issue),
                                   **issue.model_dump()) for index, issue in enumerate(self._review_issues(case))
                       if not issue.resolved]
        rules_source_name = next((event.detail.get("source_name") for event in reversed(case.audit)
                                  if event.kind == "rules"), None)
        has_packet = any(event.kind == "upload" for event in case.audit)
        can_retry = False
        if case.status == "processing":
            queued = next((event for event in reversed(case.audit) if event.kind == "queue_process"), None)
            if queued is not None:
                now_seconds = datetime.now(timezone.utc).timestamp()
                leases = [event.detail.get("lease_until", 0) for event in case.audit
                          if event.kind == "extract" and event.detail.get("job_id") == queued.detail.get("job_id")]
                can_retry = (now_seconds >= datetime.fromisoformat(queued.ts).timestamp()
                             + _PROCESSING_RETRY_DELAY_SECONDS and max(leases, default=0) <= now_seconds)
        return ReviewSummary(case_id=case.id, status=case.status, extraction_mode=case.extraction_mode,
                             school_id=case.school_id, cohort_id=case.cohort_id,
                             institution_id=case.institution_id, program_id=case.program_id,
                             rule_version=case.rule_version,
                             rule_version_stale=(self.pipeline.rule_version is not None
                                                 and case.rule_version != self.pipeline.rule_version),
                             processing_retry_available=can_retry,
                             dual_credit_participating=case.dual_credit_participating,
                             has_packet=has_packet, roster_id=case.roster_id,
                             identity_links=case.identity_links, student=student,
                             documents=case.documents, values=case.values, open_issues=open_issues,
                             rules=case.rules, rules_source_name=rules_source_name,
                             participations=case.participations, follow_up=case.follow_up, audit=case.audit)
