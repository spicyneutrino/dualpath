"""Same-origin HTTP adapter for the DualPath counselor workflow (local dev + AWS Cognito JWT Lambda)."""

from __future__ import annotations

import base64
import json
import re
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal
from urllib.parse import quote
from uuid import uuid4

import pymupdf
from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field, StringConstraints

from . import auth, cohorts, documents
from .cohorts import Cohort, ImportPreviewStore, RosterImportRecord, SqliteCohortStore, SqliteImportPreviewStore
from .courses import CourseConfig, CourseEligibility, CoursesUnconfigured, course_eligibility
from .domain import AuditEvent, CaseStatus, Evidence, ExtractionMode, FollowUp, FollowUpKind, Issue, ParticipationStatus, StudentCase
from .roster import RosterRow, RosterTable
from .service import ReviewSummary, Service
from .store import all_pages, BlobStore, FsBlobStore, ROSTER_LINK_CONFLICT, StaleCaseError

_UPLOAD_LIMIT = 25 * 1024 * 1024
_PREVIEW_SIDE = 1600
_UPLOAD_TYPES = {
    "application/pdf": (b"%PDF-", (".pdf",)),
    "image/png": (b"\x89PNG\r\n\x1a\n", (".png",)),
    "image/jpeg": (b"\xff\xd8\xff", (".jpg", ".jpeg")),
}
_SOURCE_TYPES = {suffix: media_type for media_type, (_, suffixes) in _UPLOAD_TYPES.items() for suffix in suffixes}
_STATE_ERRORS = (
    "Reopen the approved case",
    "Process the case before",
    "Evaluate the current rules",
    "Only an approved case can be reopened",
    "Cannot approve a case with",
    "Case extraction mode is",
    "Upload or attach a packet",
    "already has",
    "already merged",
)
NonBlank = Annotated[str, StringConstraints(pattern=r"\S")]


class CaseListEntry(BaseModel):
    id: str
    status: CaseStatus
    cohort_id: str | None = None
    institution_id: str | None = None
    program_id: str | None = None
    roster_id: str | None
    open_issue_count: int
    blocking_issue_count: int
    follow_up: FollowUp | None = None
    filename: str


class CaseSummary(ReviewSummary):
    dev_auth_insecure: bool = True


class AppSettings(BaseModel):
    extraction_mode: ExtractionMode
    auth_mode: auth.AuthMode = "local_dev"
    actor: str = ""
    display_name: str = ""
    email: str | None = None
    school_id: str | None = None
    async_processing: bool = False
    presigned_uploads: bool = False


class ContextUpdate(BaseModel):
    cohort_id: str | None = None
    institution_id: str | None = None
    program_id: str | None = None
    reason: NonBlank


class ParticipationUpdate(BaseModel):
    course_id: NonBlank
    status: ParticipationStatus
    title: str | None = None
    partner_course_id: str | None = None
    term: str | None = None
    reason: NonBlank
    evidence: Evidence | None = None


class FollowUpBody(BaseModel):
    kind: FollowUpKind
    due_at: str
    note: str | None = None
    expected_follow_up: FollowUp | None = None


class FollowUpResponse(BaseModel):
    follow_up: FollowUp | None = None


class Correction(BaseModel):
    path: NonBlank
    new_raw: str
    reason: NonBlank
    evidence: Evidence | None = None


class Resolution(BaseModel):
    note: str
    expected_issue: Issue | None = None


class PageLabel(BaseModel):
    label: NonBlank
    upload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: NonBlank = Field(max_length=500)


class Match(BaseModel):
    roster_id: NonBlank
    reason: NonBlank


class Approval(BaseModel):
    note: str
    override: bool = False
    expected_blockers: list[Issue] | None = None
    expected_upload_sha256: str | None = None


class Reopen(BaseModel):
    reason: NonBlank


class CohortCreate(BaseModel):
    id: NonBlank | None = None
    school_id: NonBlank
    school_name: NonBlank
    academic_year: NonBlank
    partner_institution_id: str | None = None
    program_id: str | None = None


class LinkDecision(BaseModel):
    secondary_key: NonBlank
    case_id: NonBlank
    reason: str = ""


class ImportConfirm(BaseModel):
    link_decisions: list[LinkDecision] = []
    create_unmatched: bool = True
    expected_sha256: str | None = None
    review_import_id: str | None = None


class IdentityLinkBody(BaseModel):
    linked_key: NonBlank
    source_kind: str = "roster"
    reason: NonBlank


class ParticipatingBody(BaseModel):
    participating: bool
    reason: NonBlank


class AssignPacketBody(BaseModel):
    target_case_id: NonBlank
    reason: NonBlank


class PresignUploadBody(BaseModel):
    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    content_type: NonBlank
    filename: NonBlank


class S3CaseCreateBody(BaseModel):
    blob_key: NonBlank
    filename: NonBlank
    school_id: str | None = None
    cohort_id: str | None = None
    institution_id: str | None = None
    program_id: str | None = None


class S3AttachBody(BaseModel):
    blob_key: NonBlank
    filename: NonBlank


def _upload_event(case: StudentCase) -> AuditEvent | None:
    return next((event for event in reversed(case.audit) if event.kind == "upload"), None)


def _staged_upload_prefix(school_id: str | None) -> str:
    if school_id is None:
        return "sha256/"
    return f"schools/{documents.sha256(school_id.encode())}/sha256/"


def _read_packet_upload(file: UploadFile) -> tuple[str, bytes]:
    if file.size is not None and file.size > _UPLOAD_LIMIT:
        raise HTTPException(413, "File exceeds 25 MB")
    if file.content_type not in _UPLOAD_TYPES:
        raise HTTPException(415, "Upload a PDF, PNG or JPEG file")
    data = file.file.read(_UPLOAD_LIMIT + 1)
    if len(data) > _UPLOAD_LIMIT:
        raise HTTPException(413, "File exceeds 25 MB")
    if not data:
        raise HTTPException(422, "Cannot upload an empty file")
    signature, suffixes = _UPLOAD_TYPES[file.content_type]
    if not data.startswith(signature):
        raise HTTPException(415, "File content does not match its media type")
    filename = Path((file.filename or "packet").replace("\\", "/")).name or "packet"
    if Path(filename).suffix.lower() not in suffixes:
        filename += suffixes[0]
    return filename, data


def _preview(blobs: BlobStore, blob_key: str, suffix: str, number: int) -> bytes:
    if number < 1:
        raise HTTPException(404, "Page not found")
    cache = None
    if isinstance(blobs, FsBlobStore):
        source_path = blobs._path(blob_key)
        cache = source_path.with_name(f"{source_path.name}.page-{number}.png")
        if cache.is_file():
            return cache.read_bytes()

    with TemporaryDirectory() as directory:
        source = Path(directory) / f"source{suffix}"
        source.write_bytes(blobs.get(blob_key))
        doc = documents.load(source)
        if number > len(doc.pages):
            raise HTTPException(404, "Page not found")
        try:
            with doc.page(number).image() as image:
                image.thumbnail((_PREVIEW_SIDE, _PREVIEW_SIDE))
                buffer = BytesIO()
                image.save(buffer, "PNG")
                png = buffer.getvalue()
        except (OSError, Image.DecompressionBombError) as exc:
            raise HTTPException(422, "Could not render the uploaded document") from exc

    if cache is not None:
        with TemporaryDirectory(dir=cache.parent) as directory:
            staged = Path(directory) / "preview.png"
            staged.write_bytes(png)
            staged.replace(cache)
    return png


def _pdf_attachment(data: bytes, name: str) -> Response:
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}"})


class _ReviewUI(StaticFiles):
    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; connect-src 'self' https:; img-src 'self' blob:; "
            "object-src 'none'; frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response


def create_app(
    service: Service,
    roster: RosterTable | list[RosterRow] | None = None,
    *,
    principal_dependency=None,
    auth_mode: auth.AuthMode = "local_dev",
    cohort_store: Any = None,
    preview_store: ImportPreviewStore | None = None,
    job_queue: Any = None,
    cognito_config: dict[str, Any] | None = None,
    course_configs: dict[str, CourseConfig] | None = None,
    workspace_home: bool = False,
    packet_pdf_max_bytes: int | None = None,
) -> FastAPI:
    if auth_mode == "cognito_jwt" and principal_dependency is None:
        raise ValueError("cognito_jwt auth_mode requires an explicit verified principal_dependency")
    principal_dep = principal_dependency or auth.make_principal_dependency(auth_mode)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    course_configs = course_configs or {}
    roster_rows = roster.rows if isinstance(roster, RosterTable) else roster
    dev_auth_insecure = auth_mode == "local_dev"
    if cohort_store is None:
        if isinstance(service.blobs, FsBlobStore):
            cohort_store = SqliteCohortStore(service.blobs._root.parent / "cohorts.db")
        else:
            cohort_store = SqliteCohortStore(":memory:")
    if preview_store is None:
        if isinstance(service.blobs, FsBlobStore):
            preview_store = SqliteImportPreviewStore(service.blobs._root.parent / "cohorts.db")
        else:
            preview_store = SqliteImportPreviewStore(":memory:")

    def _check_case_access(case: StudentCase, principal: auth.Principal) -> StudentCase:
        if principal.auth_mode == "cognito_jwt":
            school = auth.require_school_access(principal, case.school_id)
            if case.school_id != school:
                raise HTTPException(403, "Access denied for another school's case")
        return case

    def _get_authorized_case(case_id: str, principal: auth.Principal) -> StudentCase:
        return _check_case_access(service.get_case(case_id), principal)

    def _get_authorized_cohort(cohort_id: str, principal: auth.Principal) -> Cohort:
        cohort = cohort_store.get(cohort_id)
        auth.require_school_access(principal, cohort.school_id)
        return cohort

    def _get_staged_upload(blob_key: str, principal: auth.Principal) -> bytes:
        if principal.auth_mode == "cognito_jwt":
            school = auth.require_school_access(principal, None)
            prefix = _staged_upload_prefix(school)
            if not blob_key.startswith(prefix) or re.fullmatch(r"[0-9a-f]{64}", blob_key[len(prefix):]) is None:
                raise HTTPException(403, "Upload key is outside the authenticated school's staging namespace")
        if not hasattr(service.blobs, "exists") or not service.blobs.exists(blob_key):
            raise HTTPException(404, "Uploaded object not found in S3")
        return service.blobs.get(blob_key)

    def _maybe_check_cohort(cohort_id: str | None, principal: auth.Principal) -> Cohort | None:
        if not cohort_id:
            return None
        try:
            cohort = cohort_store.get(cohort_id)
        except KeyError:
            if principal.auth_mode == "cognito_jwt":
                raise
            return None
        auth.require_school_access(principal, cohort.school_id)
        return cohort

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        error = exc.errors()[0]
        field = ".".join(map(str, error["loc"]))
        return JSONResponse({"detail": f"{field}: {error['msg']}"}, status_code=422)

    @app.exception_handler(KeyError)
    async def missing_key(request: Request, exc: KeyError) -> JSONResponse:
        return JSONResponse({"detail": "Case or field not found"}, status_code=404)

    @app.exception_handler(PermissionError)
    async def forbidden(request: Request, exc: PermissionError) -> JSONResponse:
        return JSONResponse({"detail": str(exc) or "Forbidden"}, status_code=403)

    @app.exception_handler(ValueError)
    async def invalid_value(request: Request, exc: ValueError) -> JSONResponse:
        message = str(exc)
        conflict = isinstance(exc, StaleCaseError) or message.startswith(_STATE_ERRORS)
        return JSONResponse({"detail": message}, status_code=409 if conflict else 422)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": "Internal server error"}, status_code=500)

    # Public non-secret auth bootstrap endpoint so the browser knows how to sign in.
    @app.get("/auth/config")
    def auth_config() -> dict[str, Any]:
        return {
            "auth_mode": auth_mode,
            "extraction_mode": service.mode,
            "cognito": cognito_config if auth_mode == "cognito_jwt" else None,
        }

    @app.get("/settings")
    def settings(principal: auth.Principal = Depends(principal_dep)) -> AppSettings:
        school = auth.require_school_access(principal, None)
        return AppSettings(
            extraction_mode=service.mode,
            auth_mode=auth_mode,
            actor=principal.actor,
            display_name=principal.display_name,
            email=principal.email,
            school_id=school,
            async_processing=job_queue is not None,
            presigned_uploads=hasattr(service.blobs, "presign_put"),
        )

    @app.post("/cohorts")
    def create_cohort(body: CohortCreate, principal: auth.Principal = Depends(principal_dep)) -> Cohort:
        auth.require_school_access(principal, body.school_id)
        cid = body.id or f"{body.school_id.strip().lower()}-{body.academic_year.strip().lower().replace(' ', '-')}"
        try:
            existing = cohort_store.get(cid)
            auth.require_school_access(principal, existing.school_id)
            updated = existing.model_copy(update={
                "school_name": body.school_name.strip(),
                "partner_institution_id": body.partner_institution_id or existing.partner_institution_id,
                "program_id": body.program_id or existing.program_id,
            })
            return cohort_store.save(updated)
        except KeyError:
            cohort = Cohort(
                id=cid,
                school_id=body.school_id.strip(),
                school_name=body.school_name.strip(),
                academic_year=body.academic_year.strip(),
                partner_institution_id=body.partner_institution_id.strip() if body.partner_institution_id and body.partner_institution_id.strip() else None,
                program_id=body.program_id.strip() if body.program_id and body.program_id.strip() else None,
            )
            return cohort_store.save(cohort)

    @app.get("/cohorts")
    def list_cohorts(
        school_id: str | None = None,
        institution_id: str | None = None,
        principal: auth.Principal = Depends(principal_dep),
    ) -> list[dict]:
        scoped_school = auth.require_school_access(principal, school_id)
        out = []
        for c in cohort_store.list(school_id=scoped_school):
            if institution_id is not None and c.partner_institution_id != institution_id:
                continue
            rows = all_pages(service.store.query_cohort_summaries, c.id, school_id=scoped_school, limit=500)
            out.append({
                **c.model_dump(mode="json"),
                "student_count": len(rows),
                "participating_count": sum(bool(r["dual_credit_participating"]) for r in rows),
                "packet_count": sum(bool(r["has_packet"]) for r in rows),
                "open_blocking_count": sum(int(r["blocking_issue_count"]) > 0 for r in rows),
            })
        return out

    @app.post("/cohorts/{cohort_id}/imports/preview")
    def preview_import(
        cohort_id: str,
        file: UploadFile,
        principal: auth.Principal = Depends(principal_dep),
    ) -> dict:
        cohort = _get_authorized_cohort(cohort_id, principal)
        data = file.file.read(_UPLOAD_LIMIT + 1)
        if len(data) > _UPLOAD_LIMIT:
            raise HTTPException(413, "File exceeds 25 MB")
        filename = Path((file.filename or "roster.csv").replace("\\", "/")).name or "roster.csv"
        school_ids = (None, cohort.school_id) if dev_auth_insecure else (cohort.school_id,)
        list_cohort_cases = getattr(service.store, "list_cohort_cases_for_preview", None)
        cases = list_cohort_cases(cohort.id) if list_cohort_cases else service.list_cases()
        existing = [c for c in cases if c.cohort_id == cohort.id and c.school_id in school_ids]
        staged = cohorts.preview_roster_import(cohort, filename, data, existing)
        meta = preview_store.put(staged, school_id=cohort.school_id, actor=principal.actor)
        return {**staged.model_dump(mode="json", exclude={"grouped_rows"}),
                "expires_at": meta.get("expires_at"), "source_sha256": staged.sha256}

    @app.post("/cohorts/{cohort_id}/imports/{preview_id}/confirm")
    def confirm_import(
        cohort_id: str,
        preview_id: str,
        body: ImportConfirm,
        principal: auth.Principal = Depends(principal_dep),
    ) -> RosterImportRecord:
        cohort = _get_authorized_cohort(cohort_id, principal)
        staged, meta = preview_store.get(preview_id, cohort_id=cohort.id,
                                         school_id=cohort.school_id, actor=principal.actor)
        if body.expected_sha256 and body.expected_sha256 != staged.sha256:
            raise HTTPException(409, "Preview source digest does not match expected_sha256")
        receipt = meta.get("confirm_result") if meta.get("confirmed_at") else None
        target_ids = [d.case_id for d in body.link_decisions]
        if body.review_import_id and not receipt:
            original = next((item for item in cohort.imports if item.import_id == body.review_import_id
                             and item.ambiguous_count), None)
            if original is None or original.sha256 != staged.sha256:
                raise HTTPException(409, "Choose the original roster file to review its unresolved matches.")
            candidates = {(item["secondary_key"], candidate.get("case_id"))
                          for item in staged.ambiguous_matches for candidate in item["candidates"]}
            if not body.link_decisions or any((item.secondary_key, item.case_id) not in candidates
                                              for item in body.link_decisions):
                raise HTTPException(422, "Select at least one candidate from the current roster preview.")
            staged = staged.model_copy(update={"updated_students": [], "new_students": []})
        elif not receipt:
            target_ids.extend(item["case_id"] for item in staged.updated_students)
        for target_id in target_ids:
            target = _get_authorized_case(target_id, principal)
            if target.cohort_id != cohort.id or (target.school_id and target.school_id != cohort.school_id):
                raise HTTPException(403, "Cannot link roster records across schools or cohorts")
        if receipt:
            return RosterImportRecord.model_validate(receipt)
        decisions = {d.secondary_key: d.case_id for d in body.link_decisions}
        if len(decisions) != len(body.link_decisions):
            raise HTTPException(422, "Choose only one student per roster identity.")
        if decisions:
            list_cohort_cases = getattr(service.store, "list_cohort_cases_for_preview", None)
            cases = list_cohort_cases(cohort.id) if list_cohort_cases else service.list_cases()
            school_ids = (None, cohort.school_id) if dev_auth_insecure else (cohort.school_id,)
            for case in cases:
                if case.cohort_id != cohort.id or case.school_id not in school_ids or case.merged_into:
                    continue
                owned = {row.get("key") for row in case.roster_records if row.get("kind") == staged.kind}
                owned.update(link.get("linked_key") for link in case.identity_links if link.get("source_kind") == staged.kind)
                if any(key in decisions and decisions[key] != case.id for key in owned):
                    raise StaleCaseError(ROSTER_LINK_CONFLICT)
        updated_cohort, record = cohorts.confirm_roster_import(
            cohort, staged, service, principal.actor,
            link_decisions=[d.model_dump() for d in body.link_decisions],
            create_unmatched=body.create_unmatched and not body.review_import_id,
            allow_unassigned=dev_auth_insecure,
        )
        saved_result = preview_store.mark_confirmed(
            preview_id, cohort_id=cohort.id, school_id=cohort.school_id, actor=principal.actor,
            expected_sha256=staged.sha256, result=record.model_dump(mode="json"),
        )
        cohort_store.save(updated_cohort)
        return RosterImportRecord.model_validate(saved_result)

    @app.get("/cohorts/{cohort_id}/students")
    def cohort_students(
        cohort_id: str,
        response: Response,
        q: str | None = None,
        participating: bool | None = None,
        has_packet: bool | None = None,
        status: CaseStatus | None = None,
        has_issues: bool | None = None,
        school_id: str | None = None,
        institution_id: str | None = None,
        grade_level: str | None = None,
        ambiguous_identity: bool | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        principal: auth.Principal = Depends(principal_dep),
    ) -> list[dict]:
        cohort = _get_authorized_cohort(cohort_id, principal)
        scoped_school = auth.require_school_access(principal, school_id or cohort.school_id)
        if limit is not None and not 1 <= limit <= 200:
            raise HTTPException(422, "limit must be between 1 and 200")
        scope = [scoped_school, cohort.id]
        continuation = None
        if cursor is not None:
            try:
                saved_scope, continuation = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
                if saved_scope != scope or not isinstance(continuation, str) or not continuation:
                    raise ValueError("Invalid cursor scope or key")
            except (ValueError, TypeError) as exc:
                raise HTTPException(400, "Invalid dashboard cursor") from exc
        filters = dict(
            school_id=scoped_school, q=q, participating=participating, has_packet=has_packet, status=status,
            has_issues=has_issues, institution_id=institution_id, grade_level=grade_level,
            ambiguous_identity=ambiguous_identity, limit=500 if limit is None else limit, cursor=continuation,
        )
        try:
            rows, next_cursor = service.store.query_cohort_summaries(cohort_id, **filters)
        except ValueError as exc:
            if continuation is None:
                raise
            raise HTTPException(400, "Invalid dashboard cursor") from exc
        if next_cursor is not None:
            response.headers["X-Next-Cursor"] = base64.urlsafe_b64encode(
                json.dumps([scope, next_cursor]).encode()
            ).decode()
        return rows

    @app.get("/packets/unmatched")
    def unmatched_packets(
        school_id: str | None = None,
        cohort_id: str | None = None,
        principal: auth.Principal = Depends(principal_dep),
    ) -> list[dict]:
        scoped_school = auth.require_school_access(principal, school_id)
        if cohort_id:
            cohort = _get_authorized_cohort(cohort_id, principal)
            return all_pages(service.store.query_cohort_summaries, cohort_id,
                             school_id=scoped_school or cohort.school_id, unmatched_only=True, limit=200)
        return all_pages(service.store.query_school_summaries, scoped_school, unmatched_only=True, limit=200)

    @app.post("/uploads/presign")
    def presign_upload(body: PresignUploadBody, principal: auth.Principal = Depends(principal_dep)) -> dict:
        school = auth.require_school_access(principal, None)
        if not hasattr(service.blobs, "presign_put"):
            raise HTTPException(400, "Presigned uploads are only available with S3 storage")
        if body.content_type not in _UPLOAD_TYPES:
            raise HTTPException(415, "Upload a PDF, PNG or JPEG file")
        key = f"{_staged_upload_prefix(school)}{body.sha256}"
        return service.blobs.presign_put(key, body.content_type)

    @app.post("/cases/from-s3")
    def create_case_from_s3(body: S3CaseCreateBody, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        scoped_school = auth.require_school_access(principal, body.school_id)
        if body.cohort_id:
            cohort = _get_authorized_cohort(body.cohort_id, principal)
            scoped_school = scoped_school or cohort.school_id
        data = _get_staged_upload(body.blob_key, principal)
        return service.create_case(body.filename, data, principal.actor, school_id=scoped_school,
                                   cohort_id=body.cohort_id, institution_id=body.institution_id,
                                   program_id=body.program_id)

    @app.post("/cases")
    def upload(
        file: UploadFile,
        principal: auth.Principal = Depends(principal_dep),
        school_id: str | None = Form(default=None),
        cohort_id: str | None = Form(default=None),
        institution_id: str | None = Form(default=None),
        program_id: str | None = Form(default=None),
    ) -> StudentCase:
        scoped_school = auth.require_school_access(principal, school_id)
        cohort = _maybe_check_cohort(cohort_id, principal)
        if cohort is not None:
            scoped_school = scoped_school or cohort.school_id
        filename, data = _read_packet_upload(file)
        return service.create_case(filename, data, principal.actor, school_id=scoped_school, cohort_id=cohort_id,
                                   institution_id=institution_id, program_id=program_id)

    @app.get("/cases")
    def list_cases(
        school_id: str | None = None,
        cohort_id: str | None = None,
        institution_id: str | None = None,
        status: CaseStatus | None = None,
        principal: auth.Principal = Depends(principal_dep),
    ) -> list[CaseListEntry]:
        scoped_school = auth.require_school_access(principal, school_id)
        _maybe_check_cohort(cohort_id, principal)
        if cohort_id:
            rows = all_pages(service.store.query_cohort_summaries, cohort_id, school_id=scoped_school,
                             status=status, institution_id=institution_id, limit=500)
        else:
            rows = all_pages(service.store.query_school_summaries, scoped_school, status=status, limit=500)
        return [
            CaseListEntry(
                id=r["case_id"], status=r["status"], cohort_id=r.get("cohort_id"),
                institution_id=r.get("institution_id"), program_id=r.get("program_id"),
                roster_id=r.get("roster_id"), open_issue_count=int(r.get("open_issue_count", 0)),
                blocking_issue_count=int(r.get("blocking_issue_count", 0)),
                follow_up=r.get("follow_up"),
                filename=r.get("filename") or "",
            )
            for r in rows if institution_id is None or r.get("institution_id") == institution_id
        ]

    @app.post("/cases/{case_id}/attach")
    def attach_packet(case_id: str, file: UploadFile, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        filename, data = _read_packet_upload(file)
        return service.attach_packet(case_id, filename, data, principal.actor)

    @app.post("/cases/{case_id}/attach-s3")
    def attach_packet_s3(case_id: str, body: S3AttachBody, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        data = _get_staged_upload(body.blob_key, principal)
        return service.attach_packet(case_id, body.filename, data, principal.actor)

    @app.get("/cases/{case_id}/candidates")
    def packet_candidates(
        case_id: str,
        cohort_id: str | None = None,
        q: str | None = None,
        principal: auth.Principal = Depends(principal_dep),
    ) -> list[dict]:
        case = _get_authorized_case(case_id, principal)
        _maybe_check_cohort(cohort_id, principal)
        scoped_school = auth.require_school_access(principal, case.school_id)
        return service.candidate_students_for_packet(case_id, cohort_id=cohort_id or case.cohort_id,
                                                     school_id=scoped_school, q=q)

    @app.post("/cases/{case_id}/assign")
    def assign_packet(case_id: str, body: AssignPacketBody, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        _get_authorized_case(body.target_case_id, principal)
        scoped_school = auth.require_school_access(principal, None)
        return service.assign_unmatched_packet(
            case_id, body.target_case_id, principal.actor, body.reason,
            allowed_school_id=scoped_school,
        )

    @app.post("/cases/{case_id}/link-identity")
    def link_identity(case_id: str, body: IdentityLinkBody, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        return service.link_identity(case_id, body.linked_key, body.source_kind, principal.actor, body.reason)

    @app.post("/cases/{case_id}/participating")
    def set_participating(case_id: str, body: ParticipatingBody, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        return service.set_dual_credit_participating(case_id, body.participating, principal.actor, body.reason)

    def _process_packet(case_id: str, actor: str, *, sync: bool = False,
                        expected_intent: AuditEvent | None = None) -> StudentCase:
        if job_queue is not None and not sync:
            job_id = uuid4().hex[:12]
            queued_case, upload_sha = service.mark_processing(case_id, actor, job_id=job_id, reuse=True,
                                                               expected_intent=expected_intent)
            queued = next(event for event in reversed(queued_case.audit) if event.kind == "queue_process")
            job_id = queued.detail["job_id"]
            try:
                job_queue.enqueue_process(case_id, actor,
                                          detail={"job_id": job_id, "upload_sha256": upload_sha})
            except Exception as exc:
                current, version = service.store.get(case_id)
                attempts = current.audit[current.audit.index(queued) + 1:] if queued in current.audit else []
                if not any(event.kind == "extract" and event.detail.get("job_id") == job_id for event in attempts):
                    try:
                        service.mark_failed(case_id, actor, "The processing queue could not be reached.",
                                            job_id=job_id, expected_version=version)
                    except StaleCaseError:
                        pass
                raise HTTPException(503, "The packet could not be queued. Retry processing from the case.") from exc
            return queued_case
        try:
            return service.process_case(case_id, actor, expected_intent=expected_intent)
        except (pymupdf.FileDataError, pymupdf.EmptyFileError) as exc:
            raise HTTPException(422, "Could not read the uploaded PDF") from exc

    @app.post("/cases/{case_id}/process")
    def process(case_id: str, sync: bool = False, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        return _process_packet(case_id, principal.actor, sync=sync)

    @app.post("/cases/{case_id}/pages/{n}/classify")
    def classify_page(case_id: str, n: int, body: PageLabel,
                      principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        labeled = service.set_page_label(case_id, n, body.label, body.upload_sha256, principal.actor, body.reason)
        return _process_packet(case_id, principal.actor, expected_intent=service._processing_intent(labeled))

    @app.get("/cases/{case_id}")
    def review(case_id: str, principal: auth.Principal = Depends(principal_dep)) -> CaseSummary:
        _get_authorized_case(case_id, principal)
        return CaseSummary(**service.review_summary(case_id).model_dump(), dev_auth_insecure=dev_auth_insecure)

    @app.get("/cases/{case_id}/courses")
    def courses(case_id: str, term: str | None = None,
                principal: auth.Principal = Depends(principal_dep)) -> CourseEligibility | CoursesUnconfigured:
        case = _get_authorized_case(case_id, principal)
        config = course_configs.get(case.school_id) if case.school_id else None
        if config is None:
            return CoursesUnconfigured(reason="Course eligibility is not configured for this school.")
        try:
            return course_eligibility(config, case.values, term)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/cases/{case_id}/rules/reevaluate")
    def reevaluate_rules(case_id: str, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        return service.reevaluate_rules(case_id, principal.actor)

    @app.get("/cases/{case_id}/source")
    def source(case_id: str, principal: auth.Principal = Depends(principal_dep)) -> Response:
        case = _get_authorized_case(case_id, principal)
        ev = _upload_event(case)
        if ev is None:
            raise HTTPException(404, "No packet uploaded for this case")
        detail = ev.detail
        media_type = _SOURCE_TYPES.get(Path(detail["filename"]).suffix.lower(), "application/octet-stream")
        return Response(service.blobs.get(detail["blob_key"]), media_type=media_type,
                        headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/cases/{case_id}/pages/{n}.png")
    def page(case_id: str, n: int, sha256: str | None = None, rotation: int = 0,
             principal: auth.Principal = Depends(principal_dep)) -> Response:
        case = _get_authorized_case(case_id, principal)
        ev = _upload_event(case)
        if ev is None:
            raise HTTPException(404, "No packet uploaded for this case")
        detail = ev.detail
        if sha256 is not None and detail.get("sha256") != sha256:
            raise HTTPException(409, "The packet changed. Refresh the case before opening this page.")
        if rotation not in (0, 90, 180, 270):
            raise HTTPException(422, "Preview rotation must be 0, 90, 180 or 270 degrees")
        suffix = Path(detail["filename"]).suffix.lower()
        try:
            png = _preview(service.blobs, detail["blob_key"], suffix, n)
            if rotation:
                rotated = BytesIO()
                with Image.open(BytesIO(png)) as image:
                    image.rotate(-rotation, expand=True).save(rotated, format="PNG")
                png = rotated.getvalue()
        except (pymupdf.FileDataError, pymupdf.EmptyFileError) as exc:
            raise HTTPException(422, "Could not render the uploaded document") from exc
        return Response(png, media_type="image/png")

    @app.post("/cases/{case_id}/corrections")
    def correct(case_id: str, body: Correction, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        return service.correct_value(case_id, body.path, body.new_raw, principal.actor, body.reason, body.evidence)

    @app.post("/cases/{case_id}/issues/{index}/resolve")
    def resolve(case_id: str, index: int, body: Resolution, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        try:
            return service.resolve_issue(case_id, index, principal.actor, body.note, expected=body.expected_issue)
        except IndexError as exc:
            raise HTTPException(404, "Issue not found") from exc

    @app.post("/cases/{case_id}/match")
    def match(case_id: str, body: Match, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        case = _get_authorized_case(case_id, principal)
        if principal.auth_mode == "cognito_jwt":
            if not any(row.school_id == case.school_id and row.roster_id == body.roster_id
                       for row in service.list_cases()):
                raise HTTPException(404, "Roster ID not found")
        elif roster_rows is not None and all(row.key != body.roster_id for row in roster_rows):
            raise HTTPException(422, "Roster ID not found")
        return service.set_match(case_id, body.roster_id, principal.actor, body.reason)

    @app.post("/cases/{case_id}/context")
    def update_context(case_id: str, body: ContextUpdate, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        _maybe_check_cohort(body.cohort_id, principal)
        return service.update_context(case_id, principal.actor, body.reason, cohort_id=body.cohort_id,
                                      institution_id=body.institution_id, program_id=body.program_id)

    @app.post("/cases/{case_id}/participations")
    def upsert_participation(case_id: str, body: ParticipationUpdate, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        return service.upsert_participation(
            case_id, body.course_id, body.status, principal.actor, body.reason,
            title=body.title, partner_course_id=body.partner_course_id,
            term=body.term, evidence=body.evidence,
        )

    @app.post("/cases/{case_id}/follow-up")
    def set_follow_up(case_id: str, body: FollowUpBody,
                      principal: auth.Principal = Depends(principal_dep)) -> FollowUpResponse:
        _get_authorized_case(case_id, principal)
        expected = body.expected_follow_up if "expected_follow_up" in body.model_fields_set else "any"
        case = service.set_follow_up(case_id, body.kind, body.due_at, principal.actor, body.note, expected=expected)
        return FollowUpResponse(follow_up=case.follow_up)

    @app.delete("/cases/{case_id}/follow-up")
    def clear_follow_up(case_id: str,
                        body: FollowUpResponse | None = None,
                        principal: auth.Principal = Depends(principal_dep)) -> FollowUpResponse:
        _get_authorized_case(case_id, principal)
        if body is None or body.follow_up is None:
            raise HTTPException(422, "Provide the displayed follow-up before clearing it.")
        case = service.clear_follow_up(case_id, principal.actor, expected=body.follow_up)
        return FollowUpResponse(follow_up=case.follow_up)

    @app.post("/cases/{case_id}/approve")
    def approve(case_id: str, body: Approval, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        return service.approve(case_id, principal.actor, body.note, body.override,
                               expected_blockers=body.expected_blockers,
                               expected_upload_sha256=body.expected_upload_sha256)

    @app.post("/cases/{case_id}/reopen")
    def reopen(case_id: str, body: Reopen, principal: auth.Principal = Depends(principal_dep)) -> StudentCase:
        _get_authorized_case(case_id, principal)
        return service.reopen(case_id, principal.actor, body.reason)

    @app.get("/cases/{case_id}/audit")
    def audit(case_id: str, principal: auth.Principal = Depends(principal_dep)) -> list[AuditEvent]:
        return _get_authorized_case(case_id, principal).audit

    @app.get("/cases/{case_id}/summary.pdf")
    def summary_pdf(case_id: str, principal: auth.Principal = Depends(principal_dep)) -> Response:
        _get_authorized_case(case_id, principal)
        summary = service.review_summary(case_id)
        from .packet_pdf import build_summary_pdf

        return _pdf_attachment(build_summary_pdf(summary), f"{case_id}-summary.pdf")

    @app.get("/cases/{case_id}/packet.pdf")
    def packet_pdf(case_id: str, principal: auth.Principal = Depends(principal_dep)) -> Response:
        case = _get_authorized_case(case_id, principal)
        ev = _upload_event(case)
        if ev is None:
            raise HTTPException(404, "No packet uploaded for this case")
        detail = ev.detail
        summary = service.review_summary(case_id)
        from .packet_pdf import PacketPdfTooLarge, build_packet_pdf

        try:
            pdf = build_packet_pdf(summary, service.blobs.get(detail["blob_key"]), detail["filename"],
                                   max_bytes=packet_pdf_max_bytes)
        except PacketPdfTooLarge as exc:
            raise HTTPException(413, str(exc)) from exc
        return _pdf_attachment(pdf, f"{case_id}-packet.pdf")

    web = Path(__file__).with_name("web")
    if web.is_dir():
        if workspace_home:
            if not (web / "workspace" / "index.html").is_file():
                raise ValueError("Build the workspace first with npm --prefix frontend run build:workspace")
            assets = _ReviewUI(directory=web, html=True)

            @app.get("/", include_in_schema=False)
            async def workspace_index(request: Request) -> Response:
                return await assets.get_response("workspace/index.html", request.scope)

        app.mount("/", _ReviewUI(directory=web, html=True), name="review")

    return app
