"""Common extraction record shared by every pipeline, the ground truth, and the scorer."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

Status = Literal["present", "blank", "redacted", "illegible", "not_applicable"]
FieldType = Literal["text", "integer", "decimal", "date", "bool", "mark", "credit", "phone", "zip"]


class Reading(BaseModel):
    """One value as read from the document. `value` is verbatim; normalization happens in code."""

    value: str | None = None
    status: Status = "present"
    page: int | None = None
    evidence: str | None = None
    alternatives: list[str] = Field(default_factory=list)
    needs_review: bool = False

    @model_validator(mode="before")
    @classmethod
    def _shorthand(cls, data: Any) -> Any:
        # Models may emit a bare string or null for a cell; null means blank.
        if data is None:
            return {"status": "blank"}
        if isinstance(data, (str, int, float, bool)):
            return {"value": str(data)}
        return data

    @model_validator(mode="after")
    def _status_consistent(self) -> Reading:
        if self.status == "present" and self.value and re.fullmatch(r"[-‐-―_\s]+", self.value):
            self.evidence = self.evidence or f"placeholder {self.value!r}"
            self.status, self.value = "not_applicable", None
        if self.status != "present" and self.value == "":
            self.value = None
        if self.status == "present" and self.value in (None, ""):
            self.status = "blank"
            self.value = None
        return self


def _blank() -> Reading:
    return Reading(status="blank")


class CourseRow(BaseModel):
    name: Reading
    marks: dict[str, Reading] = Field(default_factory=dict)
    final: Reading = Field(default_factory=_blank)
    credit: Reading = Field(default_factory=_blank)
    quality_points: Reading = Field(default_factory=_blank)


class TermBlock(BaseModel):
    label: Reading = Field(default_factory=_blank)
    school_year: Reading = Field(default_factory=_blank)
    grade_level: Reading = Field(default_factory=_blank)
    courses: list[CourseRow] = Field(default_factory=list)
    credits_total: Reading = Field(default_factory=_blank)
    quality_points_total: Reading = Field(default_factory=_blank)
    gpa: Reading = Field(default_factory=_blank)


class TestRecord(BaseModel):
    test: Reading = Field(default_factory=_blank)
    date: Reading = Field(default_factory=_blank)
    location: Reading = Field(default_factory=_blank)
    scores: dict[str, Reading] = Field(default_factory=dict)


class DocumentRecord(BaseModel):
    fields: dict[str, Reading] = Field(default_factory=dict)
    terms: list[TermBlock] = Field(default_factory=list)
    tests: list[TestRecord] = Field(default_factory=list)


class FieldSpec(BaseModel):
    path: str
    type: FieldType = "text"
    critical: bool = False
    description: str = ""


class TableColumn(BaseModel):
    name: str
    type: FieldType = "text"
    critical: bool = False
    description: str = ""


class RecordSpec(BaseModel):
    """Which fields a document type should yield. Institution-independent."""

    name: str
    fields: list[FieldSpec]
    course_columns: list[TableColumn] = Field(default_factory=list)
    term_columns: list[TableColumn] = Field(default_factory=list)
    test_scores: list[TableColumn] = Field(default_factory=list)
    test_columns: list[TableColumn] = Field(default_factory=list)

    @classmethod
    def load(cls, path: str | Path) -> RecordSpec:
        """`extends: <file>` (relative to this file) appends this spec's fields and columns to the base spec's."""
        path = Path(path)
        data = yaml.safe_load(path.read_text())
        base = data.pop("extends", None)
        if base:
            parent = cls.load(path.parent / base).model_dump()
            for k in ("fields", "course_columns", "term_columns", "test_scores", "test_columns"):
                data[k] = parent[k] + data.get(k, [])
        return cls.model_validate(data)

    def type_of(self, path: str) -> FieldType:
        return self._lookup(path).type

    def is_critical(self, path: str) -> bool:
        return self._lookup(path).critical

    def _lookup(self, path: str) -> FieldSpec | TableColumn:
        if path.startswith("fields."):
            key = path.removeprefix("fields.")
            for f in self.fields:
                if f.path == key:
                    return f
            return FieldSpec(path=key)
        leaf = path.rsplit(".", 1)[-1]
        if path.startswith("terms[") and ".courses[" in path:
            cols = self.course_columns
            if leaf not in {c.name for c in cols}:
                leaf = "mark"  # any marks.<header> column
            for c in cols:
                if c.name == leaf:
                    return c
        pool = self.term_columns if path.startswith("terms[") else self.test_scores + self.test_columns
        for c in pool:
            if c.name == leaf:
                return c
        return TableColumn(name=leaf)


def norm_key(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def flatten(record: DocumentRecord) -> dict[str, Reading]:
    """Map natural table keys to readings, numbering blocks and rows that share a key."""
    out: dict[str, Reading] = {f"fields.{k}": v for k, v in record.fields.items()}
    years = [norm_key(term.school_year.value) for term in record.terms]
    counts = Counter(years)
    seen_terms = Counter()
    for term, year in zip(record.terms, years):
        label = norm_key(term.label.value)
        if year:
            tkey = f"{year}@{label}" if label and counts[year] > 1 else year
        else:
            tkey = label or "unknown"
            if counts[tkey]:
                tkey = f"{tkey}@nodate"
        seen_terms[tkey] += 1
        if seen_terms[tkey] > 1:
            tkey = f"{tkey}#{seen_terms[tkey]}"
        base = f"terms[{tkey}]"
        for col in ("label", "grade_level", "credits_total", "quality_points_total", "gpa"):
            out[f"{base}.{col}"] = getattr(term, col)
        seen: dict[str, int] = {}
        for row in term.courses:
            ck = norm_key(row.name.value) or "unnamed"
            seen[ck] = seen.get(ck, 0) + 1
            if seen[ck] > 1:
                ck = f"{ck}#{seen[ck]}"
            rbase = f"{base}.courses[{ck}]"
            out[f"{rbase}.name"] = row.name
            for hdr, mark in row.marks.items():
                out[f"{rbase}.marks.{hdr.strip().upper()}"] = mark
            out[f"{rbase}.final"] = row.final
            out[f"{rbase}.credit"] = row.credit
            out[f"{rbase}.quality_points"] = row.quality_points
    for test in record.tests:
        tk = f"{norm_key(test.test.value) or 'test'}@{norm_key(test.date.value) or 'nodate'}"
        base = f"tests[{tk}]"
        out[f"{base}.location"] = test.location
        for name, r in test.scores.items():
            out[f"{base}.scores.{name.strip().lower()}"] = r
    return out
