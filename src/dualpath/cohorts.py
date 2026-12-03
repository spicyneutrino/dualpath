"""School and academic cohort persistence plus roster-first import preview, idempotent commit, and dashboard queries."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, Protocol
from uuid import uuid4

from pydantic import BaseModel, Field

from .documents import sha256
from .domain import StudentCase, now
from .match import IdentityLink, link_roster_sources
from .roster import RosterRow, read_roster
from .service import Service


class RosterImportRecord(BaseModel):
    import_id: str = Field(default_factory=lambda: uuid4().hex[:12])
    ts: str = Field(default_factory=now)
    actor: str
    filename: str
    sha256: str
    kind: str
    row_count: int
    students_created: int = 0
    students_updated: int = 0
    students_with_conflicts: int = 0
    students_skipped_approved: int = 0
    students_skipped_merged: int = 0
    ambiguous_count: int = 0
    pending_match_count: int | None = None
    unmapped_headers: list[str] = Field(default_factory=list)


class Cohort(BaseModel):
    """One school + academic year cohort (optionally scoped to a partner institution/program)."""

    id: str
    school_id: str
    school_name: str
    academic_year: str
    partner_institution_id: str | None = None
    program_id: str | None = None
    created_at: str = Field(default_factory=now)
    imports: list[RosterImportRecord] = Field(default_factory=list)


class SqliteCohortStore:
    """Lightweight SQLite store for schools/cohorts and their roster import audit logs."""

    def __init__(self, path: str | Path) -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._lock = Lock()
        with self._conn:
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS cohorts (
                    id TEXT PRIMARY KEY,
                    school_id TEXT NOT NULL,
                    snapshot TEXT NOT NULL
                )
            """)

    def get(self, cohort_id: str) -> Cohort:
        with self._lock:
            row = self._conn.execute("SELECT snapshot FROM cohorts WHERE id = ?", (cohort_id,)).fetchone()
        if row is None:
            raise KeyError(cohort_id)
        return Cohort.model_validate_json(row[0])

    def save(self, cohort: Cohort) -> Cohort:
        snap = cohort.model_dump_json()
        with self._lock, self._conn:
            result = self._conn.execute(
                "INSERT INTO cohorts (id, school_id, snapshot) VALUES (?, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET snapshot = excluded.snapshot "
                "WHERE cohorts.school_id = excluded.school_id",
                (cohort.id, cohort.school_id, snap),
            )
            if not result.rowcount:
                raise PermissionError("Access denied for another school's cohort")
        return cohort

    def list(self, *, school_id: str | None = None) -> list[Cohort]:
        with self._lock:
            if school_id is not None:
                rows = self._conn.execute(
                    "SELECT snapshot FROM cohorts WHERE school_id = ? ORDER BY id", (school_id,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT snapshot FROM cohorts ORDER BY id").fetchall()
        return [Cohort.model_validate_json(s) for (s,) in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class StagedImport(BaseModel):
    """Preview of a roster import awaiting counselor review and confirmation."""

    preview_id: str = Field(default_factory=lambda: uuid4().hex[:12])
    cohort_id: str
    filename: str
    sha256: str
    kind: str
    row_count: int
    student_count: int
    mapped_columns: list[dict[str, str]] = Field(default_factory=list)
    unmapped_headers: list[str] = Field(default_factory=list)
    new_students: list[dict[str, Any]] = Field(default_factory=list)
    updated_students: list[dict[str, Any]] = Field(default_factory=list)
    duplicate_rows: list[dict[str, Any]] = Field(default_factory=list)
    ambiguous_matches: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    grouped_rows: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)


class ImportPreviewStore(Protocol):
    def put(self, staged: StagedImport, *, school_id: str, actor: str, ttl_seconds: int = 1800) -> dict: ...

    def get(self, preview_id: str, *, cohort_id: str, school_id: str | None,
            actor: str) -> tuple[StagedImport, dict]: ...

    def mark_confirmed(self, preview_id: str, *, cohort_id: str, school_id: str | None,
                       actor: str, expected_sha256: str, result: dict) -> dict: ...

    def purge_expired(self) -> int: ...


class SqliteImportPreviewStore:
    def __init__(self, path: str | Path) -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = Lock()
        with self._conn:
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS import_previews (
                    id TEXT PRIMARY KEY, cohort_id TEXT NOT NULL, school_id TEXT NOT NULL,
                    actor TEXT NOT NULL, source_sha256 TEXT NOT NULL, expires_at REAL NOT NULL,
                    snapshot TEXT NOT NULL, confirmed_at TEXT, confirm_result TEXT
                )
            """)

    def put(self, staged: StagedImport, *, school_id: str, actor: str, ttl_seconds: int = 1800) -> dict:
        expires_at = time.time() + ttl_seconds
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO import_previews VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
                (staged.preview_id, staged.cohort_id, school_id, actor, staged.sha256,
                 expires_at, staged.model_dump_json()),
            )
        return {"preview_id": staged.preview_id, "cohort_id": staged.cohort_id, "school_id": school_id,
                "actor": actor, "source_sha256": staged.sha256, "expires_at": expires_at}

    def _load(self, preview_id: str, cohort_id: str, school_id: str | None, actor: str) -> sqlite3.Row | None:
        row = self._conn.execute("SELECT * FROM import_previews WHERE id = ?", (preview_id,)).fetchone()
        if row is None:
            raise KeyError(preview_id)
        if row["expires_at"] <= time.time():
            self._conn.execute("DELETE FROM import_previews WHERE id = ?", (preview_id,))
            return None
        if (row["cohort_id"] != cohort_id or row["actor"] != actor
                or (school_id is not None and row["school_id"] != school_id)):
            raise PermissionError("Import preview belongs to another cohort, school or actor")
        return row

    def get(self, preview_id: str, *, cohort_id: str, school_id: str | None,
            actor: str) -> tuple[StagedImport, dict]:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._load(preview_id, cohort_id, school_id, actor)
        if row is None:
            raise ValueError("Import preview has expired")
        meta = {key: row[key] for key in ("confirmed_at", "source_sha256", "expires_at", "school_id", "actor")}
        meta["confirm_result"] = json.loads(row["confirm_result"]) if row["confirmed_at"] else None
        return StagedImport.model_validate_json(row["snapshot"]), meta

    def mark_confirmed(self, preview_id: str, *, cohort_id: str, school_id: str | None,
                       actor: str, expected_sha256: str, result: dict) -> dict:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._load(preview_id, cohort_id, school_id, actor)
            if row is not None:
                if row["source_sha256"] != expected_sha256:
                    raise ValueError("Import preview SHA-256 mismatch")
                if row["confirmed_at"]:
                    return json.loads(row["confirm_result"])
                staged = StagedImport.model_validate_json(row["snapshot"])
                staged.grouped_rows.clear()
                self._conn.execute(
                    "UPDATE import_previews SET confirmed_at = ?, confirm_result = ?, snapshot = ? WHERE id = ?",
                    (now(), json.dumps(result), staged.model_dump_json(), preview_id),
                )
        if row is None:
            raise ValueError("Import preview has expired")
        return result

    def purge_expired(self) -> int:
        with self._lock, self._conn:
            return self._conn.execute("DELETE FROM import_previews WHERE expires_at <= ?", (time.time(),)).rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _display_name(vals: dict[str, str]) -> str:
    first = (vals.get("first_name") or "").strip()
    last = (vals.get("last_name") or "").strip()
    if first or last:
        return " ".join(p for p in (first, last) if p)
    return (vals.get("full_name") or "").strip()


def _existing_primary_rows(cases: list[StudentCase]) -> tuple[list[RosterRow], dict[str, StudentCase], list[IdentityLink]]:
    """Build primary RosterRows, key -> StudentCase map, and confirmed IdentityLinks for a cohort's existing cases."""
    primary_rows: list[RosterRow] = []
    by_key: dict[str, StudentCase] = {}
    links: list[IdentityLink] = []
    for case in cases:
        primary_key = case.roster_id or f"case:{case.id}"
        by_key[primary_key] = case
        for raw_link in case.identity_links:
            try:
                links.append(IdentityLink.model_validate({
                    "student_key": primary_key,
                    "linked_key": raw_link["linked_key"],
                    "source_kind": raw_link.get("source_kind", ""),
                    "actor": raw_link.get("actor", ""),
                    "reason": raw_link.get("reason", ""),
                    "ts": raw_link.get("ts", ""),
                }))
            except Exception:
                pass
        if case.roster_records:
            for rec in case.roster_records:
                row = RosterRow.model_validate(rec)
                primary_rows.append(row.model_copy(update={"key": primary_key}))
        else:
            # Packet-only case inside the cohort: synthesize identity row from extracted/corrected values.
            vals = {}
            for dst, src in (
                ("first_name", "fields.student.first_name"),
                ("last_name", "fields.student.last_name"),
                ("date_of_birth", "fields.student.date_of_birth"),
                ("student_id", "fields.student.student_id"),
                ("high_school", "fields.application.high_school_name"),
                ("grade_level", "fields.transcript.student_grade_level"),
                ("graduation_year", "fields.application.graduation_year"),
            ):
                fv = case.values.get(src)
                if fv and fv.raw and fv.state in ("present", "conflicting"):
                    vals[dst] = fv.raw
            if vals:
                primary_rows.append(RosterRow(key=primary_key, kind="unknown", values=vals, source_row=0))
    return primary_rows, by_key, links


def preview_roster_import(
    cohort: Cohort,
    filename: str,
    data: bytes,
    existing_cases: list[StudentCase],
) -> StagedImport:
    """Parse an uploaded CSV/XLSX/Numbers file and preview matches, duplicates, and ambiguities without mutating state."""
    if not data:
        raise ValueError("Cannot import an empty roster file")
    suffix = Path(filename).suffix.lower()
    if suffix not in {".csv", ".xlsx", ".numbers"}:
        raise ValueError("Use a .csv, .xlsx, or .numbers roster file.")
    digest = sha256(data)
    with TemporaryDirectory(prefix="dualpath-roster-") as tmp:
        path = Path(tmp) / Path(filename).name
        path.write_bytes(data)
        table = read_roster(path)

    mapped = [{"header": c.header, "canonical": c.canonical} for c in table.columns if c.canonical is not None]
    unmapped = [c.header for c in table.columns if c.canonical is None and c.header]

    # Group incoming rows by student key and track repeated rows (e.g. multiple Grade Scripts or repeated sittings).
    grouped: dict[str, list[RosterRow]] = defaultdict(list)
    for row in table.rows:
        if row.key.startswith("row:"):
            _, _, position = row.key.split(":", 2)
            row = row.model_copy(update={"key": f"row:{digest}:{position}"})
        grouped[row.key].append(row)

    duplicate_rows: list[dict[str, Any]] = []
    warnings: list[str] = []
    representative_rows: list[RosterRow] = []
    for key, rows in grouped.items():
        representative_rows.append(rows[0])
        if len(rows) > 1:
            # Check if exact same script+calc_date or test_date appears twice.
            seen_sigs = set()
            for r in rows:
                sig = (r.kind, r.values.get("script"), r.values.get("calc_date"), r.values.get("test_date"))
                if sig in seen_sigs:
                    duplicate_rows.append({
                        "key": key, "name": _display_name(r.values), "source_row": r.source_row,
                        "detail": f"Repeated {r.kind} row for the same student and date",
                    })
                seen_sigs.add(sig)
        for r in rows:
            ada, chrono = r.values.get("ada_grade", "").strip(), r.values.get("chrono_grade", "").strip()
            if ada and chrono and ada != chrono:
                warnings.append(f"Row {r.source_row}: ADA Grade ({ada}) differs from Chrono Grade ({chrono}).")

    cohort_cases = [c for c in existing_cases if c.cohort_id == cohort.id and c.merged_into is None]
    primary_rows, by_key, links = _existing_primary_rows(cohort_cases)

    new_students: list[dict[str, Any]] = []
    updated_students: list[dict[str, Any]] = []
    ambiguous_matches: list[dict[str, Any]] = []

    if primary_rows:
        linked = link_roster_sources(primary_rows, representative_rows, confirmed_links=links)
        for item in linked["auto_linked"]:
            sec_key = item["secondary_key"]
            pri_key = item["primary_key"]
            case = by_key[pri_key]
            sample = grouped[sec_key][0]
            updated_students.append({
                "secondary_key": sec_key,
                "case_id": case.id,
                "primary_key": pri_key,
                "name": _display_name(sample.values),
                "rows": len(grouped[sec_key]),
                "reasons": item["reasons"],
            })
        for item in linked["ambiguous"]:
            sec_key = item["secondary_key"]
            sample = grouped[sec_key][0]
            cands = []
            for cand in item["candidates"]:
                target_case = by_key.get(cand["key"])
                cands.append({
                    **cand,
                    "case_id": target_case.id if target_case else None,
                    "student_name": _case_student_name(target_case) if target_case else cand["key"],
                    "identifiers": case_identifiers(target_case) if target_case else {},
                })
            ambiguous_matches.append({
                "secondary_key": sec_key,
                "name": _display_name(sample.values),
                "identifiers": {k: sample.values[k] for k in ("student_id", "local_student_id", "act_id", "date_of_birth") if sample.values.get(k)},
                "rows": len(grouped[sec_key]),
                "reasons": item["reasons"],
                "candidates": cands,
            })
        for item in linked["unmatched"]:
            sec_key = item["secondary_key"]
            sample = grouped[sec_key][0]
            new_students.append({
                "secondary_key": sec_key,
                "name": _display_name(sample.values),
                "identifiers": {k: sample.values[k] for k in ("student_id", "local_student_id", "act_id", "date_of_birth") if sample.values.get(k)},
                "rows": len(grouped[sec_key]),
            })
    else:
        for sec_key, rows in grouped.items():
            sample = rows[0]
            new_students.append({
                "secondary_key": sec_key,
                "name": _display_name(sample.values),
                "identifiers": {k: sample.values[k] for k in ("student_id", "local_student_id", "act_id", "date_of_birth") if sample.values.get(k)},
                "rows": len(rows),
            })

    return StagedImport(
        cohort_id=cohort.id,
        filename=filename,
        sha256=digest,
        kind=table.kind,
        row_count=len(table.rows),
        student_count=len(grouped),
        mapped_columns=mapped,
        unmapped_headers=unmapped,
        new_students=new_students,
        updated_students=updated_students,
        duplicate_rows=duplicate_rows,
        ambiguous_matches=ambiguous_matches,
        warnings=warnings,
        grouped_rows={k: [r.model_dump() for r in rows] for k, rows in grouped.items()},
    )


def confirm_roster_import(
    cohort: Cohort,
    staged: StagedImport,
    service: Service,
    actor: str,
    *,
    link_decisions: list[dict[str, str]] | None = None,
    create_unmatched: bool = True,
    allow_unassigned: bool = True,
) -> tuple[Cohort, RosterImportRecord]:
    """Idempotently apply a previewed roster import, honoring counselor link confirmations."""
    decisions = {d["secondary_key"]: d for d in (link_decisions or []) if d.get("secondary_key") and d.get("case_id")}
    created = 0
    updated = 0
    remaining_ambiguous = 0
    pending_matches = 0
    conflicts: set[str] = set()
    approved: set[str] = set()
    merged: set[str] = set()

    def count_applied(case: StudentCase, is_new: bool) -> None:
        nonlocal created, updated
        if case.merged_into:
            merged.add(case.id)
        elif case.status == "approved":
            approved.add(case.id)
        else:
            created += int(is_new)
            updated += int(not is_new)
            if any(issue.kind == "conflict" and not issue.resolved for issue in case.issues):
                conflicts.add(case.id)

    for item in staged.updated_students:
        sec_key = item["secondary_key"]
        rows = staged.grouped_rows.get(sec_key, [])
        applied = service.create_or_update_roster_case(
            item["primary_key"], rows, actor,
            school_id=cohort.school_id, cohort_id=cohort.id,
            institution_id=cohort.partner_institution_id, program_id=cohort.program_id,
            existing_case_id=item["case_id"], import_filename=staged.filename,
            roster_identity=(staged.kind, sec_key),
        )
        count_applied(*applied)

    for item in staged.ambiguous_matches:
        sec_key = item["secondary_key"]
        rows = staged.grouped_rows.get(sec_key, [])
        choice = decisions.get(sec_key)
        if choice:
            case = service.link_identity(
                choice["case_id"], sec_key, staged.kind, actor,
                choice.get("reason") or f"Counselor confirmed match during import of {staged.filename}",
                extra_roster_records=rows,
            )
            count_applied(case, False)
            if case.status == "approved" or case.merged_into:
                remaining_ambiguous += 1
                pending_matches += 1
        elif create_unmatched:
            # Never silently merge an unconfirmed ambiguous match; keep it separate and track ambiguity.
            applied = service.create_or_update_roster_case(
                sec_key, rows, actor,
                school_id=cohort.school_id, cohort_id=cohort.id,
                institution_id=cohort.partner_institution_id, program_id=cohort.program_id,
                import_filename=staged.filename, roster_identity=(staged.kind, sec_key),
            )
            count_applied(*applied)
            remaining_ambiguous += 1
        else:
            remaining_ambiguous += 1
            pending_matches += 1

    if create_unmatched:
        # Check whether an identical roster_key already exists in this cohort (idempotent re-confirm safety).
        schools = (None, cohort.school_id) if allow_unassigned else (cohort.school_id,)
        existing_by_key = {
            c.roster_id: c.id for c in service.list_cases()
            if c.cohort_id == cohort.id and c.school_id in schools and c.roster_id
        }
        for item in staged.new_students:
            sec_key = item["secondary_key"]
            rows = staged.grouped_rows.get(sec_key, [])
            applied = service.create_or_update_roster_case(
                sec_key, rows, actor,
                school_id=cohort.school_id, cohort_id=cohort.id,
                institution_id=cohort.partner_institution_id, program_id=cohort.program_id,
                existing_case_id=existing_by_key.get(sec_key), import_filename=staged.filename,
                roster_identity=(staged.kind, sec_key),
            )
            count_applied(*applied)

    record = RosterImportRecord(
        actor=actor,
        filename=staged.filename,
        sha256=staged.sha256,
        kind=staged.kind,
        row_count=staged.row_count,
        students_created=created,
        students_updated=updated,
        students_with_conflicts=len(conflicts),
        students_skipped_approved=len(approved),
        students_skipped_merged=len(merged),
        ambiguous_count=remaining_ambiguous,
        pending_match_count=pending_matches,
        unmapped_headers=staged.unmapped_headers,
    )
    cohort.imports.append(record)
    return cohort, record


def _case_student_name(case: StudentCase) -> str:
    first = case.values.get("fields.student.first_name")
    last = case.values.get("fields.student.last_name")
    parts = [v.raw.strip() for v in (first, last) if v and v.raw and v.raw.strip()]
    if parts:
        return " ".join(parts)
    for r in case.roster_records:
        name = _display_name(r.get("values") or {})
        if name:
            return name
    return case.roster_id or case.id


def case_identifiers(case: StudentCase) -> dict[str, str]:
    identifiers = {}
    for key, path in (
        ("student_id", "fields.student.student_id"),
        ("local_student_id", "fields.student.local_student_id"),
        ("act_id", "fields.student.act_id"),
        ("grade_level", "fields.transcript.student_grade_level"),
        ("date_of_birth", "fields.student.date_of_birth"),
    ):
        field = case.values.get(path)
        raw = field.raw if field and field.raw else next(
            (row["values"][key] for row in case.roster_records if row.get("values", {}).get(key)), None,
        )
        if raw:
            identifiers[key] = raw
    return identifiers


def summarize_cohort_student(case: StudentCase) -> dict[str, Any]:
    """Compact row summary for the searchable/filterable cohort dashboard."""
    vals = {}
    for rec in case.roster_records:
        for k, v in (rec.get("values") or {}).items():
            if v and k not in vals:
                vals[k] = v
    upload = next((e.detail for e in reversed(case.audit) if e.kind == "upload"), None)
    open_issues = [i for i in case.issues if not i.resolved]
    blocking = [i for i in open_issues if i.severity == "blocking"]
    rules_current = next((event.kind for event in reversed(case.audit)
                          if event.kind in {"rules", "import_roster", "upload"}), None) == "rules"
    wgpa = case.values.get("fields.transcript.weighted_gpa")
    ugpa = case.values.get("fields.transcript.cumulative_gpa")
    grade = case.values.get("fields.transcript.student_grade_level")
    act_comp = next((v.raw for p, v in case.values.items() if p.startswith("tests[act@") and p.endswith(".scores.composite") and v.raw), None)
    return {
        "case_id": case.id,
        "student_name": _case_student_name(case),
        "roster_id": case.roster_id,
        "student_id": (case.values.get("fields.student.student_id").raw if case.values.get("fields.student.student_id") and case.values["fields.student.student_id"].raw else vals.get("student_id")),
        "local_student_id": vals.get("local_student_id"),
        "act_id": vals.get("act_id"),
        "grade_level": (grade.raw if grade and grade.raw else vals.get("grade_level") or vals.get("ada_grade") or vals.get("chrono_grade")),
        "weighted_gpa": (wgpa.raw if wgpa and wgpa.raw else vals.get("weighted_gpa")),
        "unweighted_gpa": (ugpa.raw if ugpa and ugpa.raw else vals.get("unweighted_gpa")),
        "act_composite": act_comp or vals.get("act_composite"),
        "status": case.status,
        "school_id": case.school_id,
        "cohort_id": case.cohort_id,
        "institution_id": case.institution_id,
        "program_id": case.program_id,
        "dual_credit_participating": case.dual_credit_participating,
        "has_packet": upload is not None,
        "filename": upload["filename"] if upload else "",
        "documents_count": len(case.documents),
        "participations_count": len(case.participations),
        "participation_states": [p.status for p in case.participations],
        "follow_up": case.follow_up.model_dump(mode="json") if case.follow_up else None,
        "open_issue_count": len(open_issues),
        "program_rules": [
            {"title": rule.title, "outcome": rule.outcome} for rule in case.rules
        ] if rules_current else [],
        "ambiguous_identity": any(i.kind == "ambiguous_match" for i in open_issues),
        "blocking_issue_count": len(blocking),
        # Roster-first students carry roster records without a roster_id; either one links the case to a student.
        "roster_linked": bool(case.roster_id or case.roster_records),
    }
