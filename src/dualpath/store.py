"""Persistence contracts for case snapshots and uploaded packet bytes."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, Protocol

from .documents import sha256
from .domain import StudentCase


class StaleCaseError(ValueError):
    """The case changed since it was loaded."""


ROSTER_LINK_CONFLICT = "This roster identity is already assigned to another student. Preview the roster again."


class CaseStore(Protocol):
    def get(self, case_id: str) -> tuple[StudentCase, int]:
        """Return the case and its version. Raise KeyError for an unknown ID."""
        ...

    def save(self, case: StudentCase, *, expected_version: int | None,
             roster_identity: tuple[str, str] | None = None) -> int:
        """Save and return the new version. Use None to insert a new case."""
        ...

    def assign_packet(self, target: StudentCase, packet: StudentCase, *,
                      target_version: int, packet_version: int) -> None:
        """Save both existing cases atomically, or raise StaleCaseError if either version changed."""
        ...

    def list(self) -> list[StudentCase]: ...

    def query_cohort_summaries(self, cohort_id: str, *, school_id: str | None = None, limit: int = 100,
                               cursor: str | None = None, **filters: Any) -> tuple[list[dict[str, Any]], str | None]:
        """Dashboard rows for one cohort, sorted by student name, one page at a time."""
        ...

    def query_school_summaries(self, school_id: str | None, *, unmatched_only: bool = False, status: str | None = None,
                               limit: int = 100, cursor: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
        """Rows for one school's cases, one page at a time."""
        ...


class BlobStore(Protocol):
    def put(self, key: str, data: bytes) -> str: ...

    def get(self, key: str) -> bytes: ...


class SqliteCaseStore:
    def __init__(self, path: str | Path) -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._lock = Lock()
        with self._conn:
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS cases (
                    id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    snapshot TEXT NOT NULL
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS roster_identity_owners (
                    cohort_id TEXT NOT NULL, source_kind TEXT NOT NULL, roster_key TEXT NOT NULL, case_id TEXT NOT NULL,
                    PRIMARY KEY (cohort_id, source_kind, roster_key)
                )
            """)

    def get(self, case_id: str) -> tuple[StudentCase, int]:
        with self._lock:
            row = self._conn.execute("SELECT snapshot, version FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            raise KeyError(case_id)
        snapshot, version = row
        return StudentCase.model_validate_json(snapshot), version

    def save(self, case: StudentCase, *, expected_version: int | None,
             roster_identity: tuple[str, str] | None = None) -> int:
        snapshot = case.model_dump_json()
        with self._lock, self._conn:
            if roster_identity and case.cohort_id:
                claim = self._conn.execute(
                    "INSERT INTO roster_identity_owners VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (cohort_id, source_kind, roster_key) DO UPDATE SET case_id = excluded.case_id "
                    "WHERE roster_identity_owners.case_id = excluded.case_id",
                    (case.cohort_id, *roster_identity, case.id),
                )
                if not claim.rowcount:
                    raise StaleCaseError(ROSTER_LINK_CONFLICT)
            if expected_version is None:
                version = 1
                saved = self._conn.execute(
                    "INSERT INTO cases VALUES (?, ?, ?) ON CONFLICT (id) DO NOTHING", (case.id, version, snapshot)
                )
            else:
                version = expected_version + 1
                saved = self._conn.execute(
                    "UPDATE cases SET snapshot = ?, version = ? WHERE id = ? AND version = ?",
                    (snapshot, version, case.id, expected_version),
                )
            if not saved.rowcount:
                raise StaleCaseError(f"Case {case.id} has changed since version {expected_version}")
        return version

    def assign_packet(self, target: StudentCase, packet: StudentCase, *,
                      target_version: int, packet_version: int) -> None:
        with self._lock, self._conn:
            for case, version in ((target, target_version), (packet, packet_version)):
                saved = self._conn.execute(
                    "UPDATE cases SET snapshot = ?, version = version + 1 WHERE id = ? AND version = ?",
                    (case.model_dump_json(), case.id, version),
                )
                if not saved.rowcount:
                    raise StaleCaseError(f"Case {case.id} has changed since version {version}")

    def list(self) -> list[StudentCase]:
        with self._lock:
            rows = self._conn.execute("SELECT snapshot FROM cases ORDER BY id").fetchall()
        return [StudentCase.model_validate_json(snapshot) for (snapshot,) in rows]

    # ponytail: filters in Python over a full read; fine for local dev and a few thousand cases.
    def query_cohort_summaries(
        self, cohort_id: str, *, school_id: str | None = None, q: str | None = None,
        participating: bool | None = None, has_packet: bool | None = None, status: str | None = None,
        has_issues: bool | None = None, institution_id: str | None = None, grade_level: str | None = None,
        ambiguous_identity: bool | None = None, unmatched_only: bool = False, limit: int = 100, cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        from .cohorts import summarize_cohort_student
        filters = {
            "school_id": school_id, "dual_credit_participating": participating, "has_packet": has_packet,
            "status": status, "institution_id": institution_id, "grade_level": grade_level,
            "ambiguous_identity": ambiguous_identity,
        }
        query = (q or "").strip().casefold()
        rows = []
        for case in self.list():
            if case.cohort_id != cohort_id or case.merged_into:
                continue
            row = summarize_cohort_student(case)
            if any(expected is not None and row[field] != expected for field, expected in filters.items()):
                continue
            if has_issues is not None and (row["open_issue_count"] > 0) != has_issues:
                continue
            if unmatched_only and (row["roster_linked"] or not row["has_packet"]):
                continue
            if query and query not in " ".join(str(row[field] or "") for field in (
                "student_name", "student_id", "local_student_id", "act_id", "roster_id", "filename",
            )).casefold():
                continue
            rows.append((f"{row['student_name'].casefold()}#{case.id}", row))
        return _page(rows, limit, cursor)

    def query_school_summaries(
        self, school_id: str | None, *, unmatched_only: bool = False, status: str | None = None,
        limit: int = 100, cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """school_id None means every case (local dev only; cloud principals always carry a school)."""
        from .cohorts import summarize_cohort_student
        rows = []
        for case in self.list():
            if case.merged_into or (school_id is not None and case.school_id != school_id):
                continue
            row = summarize_cohort_student(case)
            if status is not None and row["status"] != status:
                continue
            if unmatched_only and (row["roster_linked"] or not row["has_packet"]):
                continue
            rows.append((case.id, row))
        return _page(rows, limit, cursor)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _page(rows: list[tuple[str, dict[str, Any]]], limit: int, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
    if limit < 1:
        raise ValueError("limit must be positive")
    rows.sort(key=lambda item: item[0])
    remaining = [item for item in rows if cursor is None or item[0] > cursor]
    next_cursor = remaining[limit - 1][0] if len(remaining) > limit else None
    return [row for _, row in remaining[:limit]], next_cursor


def all_pages(query, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    """Follow a store query's cursors to the end."""
    rows, cursor = query(*args, **kwargs)
    while cursor is not None:
        page, cursor = query(*args, **kwargs, cursor=cursor)
        rows.extend(page)
    return rows


class FsBlobStore:
    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)

    def _path(self, key: str) -> Path:
        if re.fullmatch(r"sha256/[0-9a-f]{64}", key) is None:
            raise ValueError(f"Invalid blob key {key!r}")
        return self._root / key

    def put(self, key: str, data: bytes) -> str:
        path = self._path(key)
        if key != f"sha256/{sha256(data)}":
            raise ValueError("Blob key does not match the content SHA-256")
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=path.parent) as staging:
                temp = Path(staging) / "blob"
                temp.write_bytes(data)
                temp.replace(path)
        return key

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()
