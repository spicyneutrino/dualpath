"""Application-level data shapes shared by classification, reconciliation, rules, roster matching, storage,
the API and the UI. Extraction output stays `schema.DocumentRecord`; value paths are `schema.flatten` paths.
No AWS, HTTP or storage imports belong here."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, field_validator

from .schema import DocumentRecord, RecordSpec

# What the reader should believe about one value. `Reading.status` maps in via `state_of`.
FieldState = Literal["present", "missing", "redacted", "unreadable", "conflicting", "not_applicable"]

# Three-valued outcome. Anything uncertain is `unknown` or `needs_review`, never a silent pass or fail.
Outcome = Literal["met", "not_met", "unknown", "needs_review"]

IssueKind = Literal["missing", "missing_document", "conflict", "unreadable", "redacted", "validation", "ambiguous_match",
                    "unknown_page", "rule_unknown"]
Severity = Literal["info", "warning", "blocking"]
CaseStatus = Literal["roster_only", "uploaded", "processing", "processed", "failed", "in_review", "approved"]
ParticipationStatus = Literal["applied", "eligible", "enrolled", "in_progress", "completed", "credit_confirmed"]
ExtractionMode = Literal["fixture", "real"]
StoredExtractionMode = ExtractionMode | Literal["unknown"]
FollowUpKind = Literal["snooze", "reminder"]


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def utc_timestamp(value: str | datetime) -> str:
    """Normalize an ISO-8601 timestamp to UTC. Reject naive datetimes so a counselor's due date is unambiguous."""
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("due_at must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("due_at must include a timezone offset")
    return parsed.astimezone(timezone.utc).isoformat()


class Evidence(BaseModel):
    """Where a value came from. `bbox` is (x0, y0, x1, y1) in page pixels when known."""

    document_id: str
    page: int | None = None
    bbox: tuple[int, int, int, int] | None = None
    snippet: str | None = None
    method: str = ""  # extractor id, "roster", or "counselor"


class Candidate(BaseModel):
    """One competing reading of a value, kept so a reviewer can see every source."""

    raw: str | None
    state: FieldState = "present"
    evidence: Evidence | None = None


class FieldValue(BaseModel):
    """The reconciled value at one `flatten` path. `raw` is verbatim; `normalized` is JSON from `normalize.to_json`.
    `original_raw` keeps what the pipeline produced after a correction replaces `raw`."""

    path: str
    raw: str | None = None
    normalized: Any = None
    state: FieldState = "missing"
    evidence: list[Evidence] = Field(default_factory=list)
    candidates: list[Candidate] = Field(default_factory=list)
    needs_review: bool = False
    corrected: bool = False
    original_raw: str | None = None


class PageClass(BaseModel):
    """Result of classifying one page. `label` is a document-type id, or "unknown" when confidence is low."""

    page: int
    label: str
    confidence: float
    labeled_by_reviewer: bool = False
    signals: list[str] = Field(default_factory=list)  # human-readable reasons, e.g. matched keywords


class SourceDocument(BaseModel):
    """One logical document inside an uploaded packet: consecutive pages that share a label."""

    id: str
    filename: str
    sha256: str
    label: str
    pages: list[int]  # 1-based page numbers in the uploaded file
    page_classes: list[PageClass] = Field(default_factory=list)
    previous_ids: list[str] = Field(default_factory=list)


class Issue(BaseModel):
    kind: IssueKind
    severity: Severity = "warning"
    path: str | None = None
    message: str
    evidence: list[Evidence] = Field(default_factory=list)
    resolved: bool = False


class RuleResult(BaseModel):
    """Outcome of one documented rule for one student. `inputs` lists the value paths it read."""

    rule_id: str
    title: str
    outcome: Outcome
    reason: str
    inputs: list[str] = Field(default_factory=list)
    source: str = ""  # citation of the documented rule, from the rules file


class AuditEvent(BaseModel):
    """Append-only history. A correction records the previous value and the evidence the reviewer relied on."""

    ts: str = Field(default_factory=now)
    actor: str
    kind: Literal["upload", "classify", "extract", "reconcile", "validate", "rules", "match", "correct",
                  "resolve_issue", "approve", "reopen", "export", "update_context", "update_participation",
                  "import_roster", "attach_packet", "link_identity", "assign_packet", "queue_process", "follow_up",
                  "label_page"]
    path: str | None = None
    old: str | None = None
    new: str | None = None
    reason: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    detail: dict[str, Any] = Field(default_factory=dict)


class CourseParticipation(BaseModel):
    """Evidence-backed participation state for one requested or active dual-credit course.
    Kept distinct from review/approval status: approval never implies enrollment or confirmed credit."""

    course_id: str
    title: str | None = None
    partner_course_id: str | None = None
    term: str | None = None
    status: ParticipationStatus = "applied"
    evidence: list[Evidence] = Field(default_factory=list)


class FollowUp(BaseModel):
    """One active counselor follow-up. A snooze moves the case to the Snoozed lane until its due time."""

    kind: FollowUpKind
    due_at: str
    note: str | None = Field(default=None, max_length=500)

    @field_validator("due_at", mode="before")
    @classmethod
    def _normalize_due_at(cls, value: str | datetime) -> str:
        return utc_timestamp(value)

    @field_validator("note")
    @classmethod
    def _blank_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class StudentCase(BaseModel):
    """The aggregate a counselor reviews: one student, their packet, everything derived from it."""

    id: str
    # Snapshots written before modes were recorded have no trustworthy provenance.
    extraction_mode: StoredExtractionMode = Field(default="unknown", frozen=True)
    status: CaseStatus = "uploaded"
    school_id: str | None = None
    cohort_id: str | None = None
    institution_id: str | None = None
    program_id: str | None = None
    rule_version: str | None = None
    dual_credit_participating: bool = False
    merged_into: str | None = None
    roster_id: str | None = None  # matched roster row key, None until matched
    roster_records: list[dict[str, Any]] = Field(default_factory=list)
    identity_links: list[dict[str, Any]] = Field(default_factory=list)
    documents: list[SourceDocument] = Field(default_factory=list)
    values: dict[str, FieldValue] = Field(default_factory=dict)
    roster_baselines: dict[str, FieldValue] = Field(default_factory=dict)
    issues: list[Issue] = Field(default_factory=list)
    rules: list[RuleResult] = Field(default_factory=list)
    participations: list[CourseParticipation] = Field(default_factory=list)
    # Snapshots written before follow-ups existed simply omit this field and read as None.
    follow_up: FollowUp | None = None
    audit: list[AuditEvent] = Field(default_factory=list)


class SourceRecord(BaseModel):
    """One extractor's reading of one logical document, the unit reconciliation consumes."""

    document_id: str
    label: str
    method: str
    record: DocumentRecord


class ExtractionResult(BaseModel):
    """What every extraction method returns, whether it is Python, Textract, Nova or a future model."""

    method: str
    record: DocumentRecord
    cost_usd: float = 0.0
    notes: dict[str, Any] = Field(default_factory=dict)


class Extractor(Protocol):
    """Model-independent extraction interface. Implementations wrap existing pipeline steps; none may import
    another extractor. `pages` are the 1-based pages of the source file that belong to the logical document."""

    name: str

    def extract(self, source: Any, pages: list[int], label: str, spec: RecordSpec) -> ExtractionResult: ...


def state_of(status: str, has_alternatives: bool = False) -> FieldState:
    """Map `schema.Status` (+ competing readings) to `FieldState`."""
    if has_alternatives:
        return "conflicting"
    return {"present": "present", "blank": "missing", "redacted": "redacted", "illegible": "unreadable",
            "not_applicable": "not_applicable"}[status]
