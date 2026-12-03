"""Binds the real components into the service's injected Pipeline. Local by default: extractors are chosen by the
caller, and cloud extractors stay behind the privacy gate inside their steps."""

from __future__ import annotations

import io
from pathlib import Path

import pymupdf
from PIL import Image

from . import classify, reconcile, roster_reconcile, rules
from .documents import Document
from .domain import Evidence, ExtractionMode, Extractor, FieldValue, Issue, SourceDocument, SourceRecord
from .extractors.adapters import FIXTURE_STAMP, FixtureExtractor
from .match import StudentIdentity, match_issues, match_student
from .roster import RosterRow, read_roster
from .schema import RecordSpec
from .service import Pipeline, Service
from .store import FsBlobStore, SqliteCaseStore

_IDENTITY = {"first_name": "student.first_name", "last_name": "student.last_name",
             "date_of_birth": "student.date_of_birth", "student_id": "student.student_id",
             "high_school": "application.high_school_name", "grade_level": "transcript.student_grade_level",
             "graduation_year": "application.graduation_year"}


def identity_from(values: dict[str, FieldValue]) -> StudentIdentity:
    def raw(path: str) -> str | None:
        v = values.get(f"fields.{path}")
        return v.raw if v and v.state in ("present", "conflicting") else None
    return StudentIdentity(**{k: raw(p) for k, p in _IDENTITY.items()})


_PROGRAM_BY_LABEL = {"application_academic": "academic", "application_cte": "cte"}
PROGRAM_PATH = "fields.application.program_type"


def derive_program_type(values: dict[str, FieldValue], records: list[SourceRecord]) -> dict[str, FieldValue]:
    """The application form type is the program type when the form does not print it. Derived from the document
    label, marked method='classifier', never from an extractor reading, and not applied over a present reading."""
    have = values.get(PROGRAM_PATH)
    if have is not None and have.state != "missing":
        return values
    programs = {_PROGRAM_BY_LABEL[r.label] for r in records if r.label in _PROGRAM_BY_LABEL}
    if len(programs) != 1:
        return values
    program = programs.pop()
    doc = next(r.document_id for r in records if _PROGRAM_BY_LABEL.get(r.label) == program)
    return {**values, PROGRAM_PATH: FieldValue(
        path=PROGRAM_PATH, raw=program, normalized=program, state="present",
        evidence=[Evidence(document_id=doc, method="classifier", snippet="derived from application form type")])}


def build_pipeline(extractors: list[Extractor], ruleset: rules.RuleSet | None = None,
                   roster: list[RosterRow] | None = None, spec: RecordSpec | None = None, *,
                   mode: ExtractionMode) -> Pipeline:
    readers = tuple(extractors)
    if mode == "fixture":
        if len(readers) != 1 or not isinstance(readers[0], FixtureExtractor) or readers[0].name != "fixture":
            raise ValueError("Fixture mode requires exactly one fixture extractor")
    elif mode == "real":
        if not readers:
            raise ValueError("Real mode requires an extractor")
        if any(isinstance(reader, FixtureExtractor) or reader.name == "fixture" for reader in readers):
            raise ValueError("Real mode cannot use the fixture extractor")
    else:
        raise ValueError("Extraction mode must be fixture or real")

    def extract(doc: Document, source: SourceDocument) -> list[SourceRecord]:
        out = []
        for ex in readers:
            result = ex.extract(doc, source.pages, source.label, spec)
            if result.notes.get("error"):
                raise RuntimeError(f"{ex.name}: {result.notes['error']}")
            record = result.record
            if mode == "real":
                if result.method == "fixture" or result.notes.get("fixture"):
                    raise RuntimeError(f"{ex.name}: Fixture readings cannot be used in real mode")
                if not (record.fields or record.terms or record.tests):
                    raise RuntimeError(f"{ex.name}: No readings returned")
            out.append(SourceRecord(document_id=source.id, label=source.label, method=result.method,
                                    record=record))
        return out

    def reconcile_all(records: list[SourceRecord], spec_: RecordSpec):
        values, issues = reconcile.reconcile(records, spec_)
        return derive_program_type(values, records), issues

    def match(values: dict[str, FieldValue]) -> tuple[str | None, list[Issue]]:
        result = match_student(identity_from(values), roster or [])
        return result.matched_key, match_issues(result, "this case")

    def verify_roster(values: dict[str, FieldValue], roster_records: list[dict], spec_: RecordSpec):
        rows = [RosterRow.model_validate(r) for r in roster_records]
        return roster_reconcile.cross_verify_with_roster(values, rows, spec_)

    return Pipeline(
        classify=classify.classify_pages, group=classify.group_documents, extract=extract,
        reconcile=reconcile_all, completeness=reconcile.completeness_issues, match=match,
        rules=(lambda v: rules.evaluate(ruleset, v)) if ruleset else (lambda v: []),
        rule_issues=rules.rule_issues, validation=reconcile.validation_issues,
        roster_verify=verify_roster,
        rules_source_name=rules.ruleset_label(ruleset) if ruleset else None,
        institution_id=ruleset.institution_id if ruleset else None,
        program_id=ruleset.program_id if ruleset else None,
        rule_version=ruleset.version if ruleset else None,
        required_documents=tuple(ruleset.required_documents) if ruleset else (),
    )


def build_service(data_dir: str | Path, spec: RecordSpec, extractors: list[Extractor],
                  ruleset: rules.RuleSet | None = None, roster: list[RosterRow] | None = None, *,
                  mode: ExtractionMode, approval_manifests: tuple[str | Path, ...] | list[str | Path] = ()) -> Service:
    pipeline = build_pipeline(extractors, ruleset, roster, spec, mode=mode)
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    return Service(SqliteCaseStore(data_dir / "cases.db"), FsBlobStore(data_dir / "blobs"),
                   pipeline, spec, mode=mode, approval_manifests=approval_manifests)


def demo_upload(dataset_dir: str | Path, packet_id: str) -> bytes:
    """One PDF from a synthetic dev packet's page images, stamped so the dev-only FixtureExtractor can find its
    ground truth. Real mode reads stamped packets the same way it reads other uploads."""
    pages = sorted((Path(dataset_dir) / "packets" / packet_id / "pages").glob("p*.png"))
    if not pages:
        raise FileNotFoundError(f"packet {packet_id} not found")
    pdf = pymupdf.open()
    for p in pages:
        w, h = Image.open(p).size
        page = pdf.new_page(width=w * 72 / 200, height=h * 72 / 200)
        page.insert_image(page.rect, stream=p.read_bytes())
    pdf.set_metadata({"subject": f"{FIXTURE_STAMP}{packet_id}"})
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()
