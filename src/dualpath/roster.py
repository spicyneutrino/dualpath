"""Local roster import with source row and header reporting."""

from __future__ import annotations

import csv
import math
import re
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

from openpyxl import load_workbook
from pydantic import BaseModel

RosterKind = Literal["gpa", "act", "accuplacer", "unknown"]

_ALIASES = {
    "synthetic": (),
    "student_id": ("student identifier", "id", "student id number", "local student id"),
    "student_number": ("student no", "student #", "student num", "school student id"),
    "first_name": ("first", "given name", "student first name", "legal first name"),
    "last_name": ("last", "surname", "family name", "student last name", "legal last name"),
    "middle_name": ("middle", "middle initial", "mi"),
    "full_name": ("name", "student", "student name", "last first", "name last first", "last name first name",
                  "student name last first", "first last"),
    "date_of_birth": ("dob", "d o b", "birth date", "birthdate", "student dob"),
    "grade_level": ("grade", "student grade", "current grade"),
    "graduation_year": ("grad year", "grad yr", "class of", "expected graduation year", "cohort"),
    "high_school": ("school", "school name", "hs", "high school name", "campus"),
    "unweighted_gpa": ("gpa", "cumulative gpa", "gpa unweighted", "unweighted cumulative gpa", "uw gpa"),
    "weighted_gpa": ("gpa weighted", "weighted cumulative gpa", "w gpa"),
    "credits_attempted": ("attempted credits", "total credits attempted"),
    "credits_earned": ("earned credits", "total credits", "total credits earned"),
    "class_rank": ("rank", "student rank"),
    "class_size": ("rank out of", "class count"),
    "act_id": (),
    "last_updated": ("last updated (ct)",),
    "state_org_number": (),
    "district_org_number": (),
    "school_org_number": (),
    "ada_grade": (),
    "chrono_grade": (),
    "calc_date": (),
    "homeroom": (),
    "script": (),
    "average": (),
    "bucket": (),
    "test_date": ("date tested", "date of test", "exam date", "act test date", "accuplacer test date"),
    "act_composite_percentile": ("composite percentile",),
    "act_composite_rule": ("composite rule",),
}
_ACT = ("english", "math", "reading", "science", "composite", "writing", "stem")
_ACCUPLACER = ("arithmetic", "qas", "aaf", "reading", "writing")
for _score in _ACT:
    _ALIASES[f"act_{_score}"] = (f"{_score} act", f"act {_score} score")
for _score in _ACCUPLACER:
    _ALIASES[f"accuplacer_{_score}"] = (f"{_score} accuplacer", f"accuplacer {_score} score")
_ALIASES["accuplacer_qas"] += ("quantitative reasoning algebra and statistics", "quantitative reasoning algebra statistics")
_ALIASES["accuplacer_aaf"] += ("advanced algebra and functions", "advanced algebra functions")


def _label(header: str) -> str:
    return " ".join(re.sub(r"[^\w]+|_", " ", header.casefold().replace("#", " number ")).split())


_COLUMNS = {_label(label): key for key, aliases in _ALIASES.items() for label in (key, *aliases)}
# Keep the packet-facing number distinct when an export includes both IDs.
_COLUMNS["student number"] = "student_number"
_COLUMNS["studentid"] = "local_student_id"
_GPA_SCRIPTS = {
    "weighted cumulative gpa": "weighted_gpa",
    "weighted gpa": "weighted_gpa",
    "unweighted cumulative gpa": "unweighted_gpa",
    "unweighted gpa": "unweighted_gpa",
}


class RosterRow(BaseModel):
    key: str
    kind: RosterKind
    values: dict[str, str]
    source_row: int
    source_file: str | None = None


class MetricReading(BaseModel):
    script: str
    canonical_field: str | None
    value: str
    calc_date: str | None
    source_file: str | None
    source_row: int


class TestSitting(BaseModel):
    test: str
    test_date_raw: str | None
    test_date_ym: str | None
    act_id: str | None
    scores: dict[str, str]
    nonnumeric_scores: dict[str, str]
    source_file: str | None
    source_row: int


class RosterColumn(BaseModel):
    table: str
    header: str
    canonical: str | None


class RosterTable(BaseModel):
    kind: RosterKind
    rows: list[RosterRow]
    columns: list[RosterColumn]


def _cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime) and value.time() == datetime.min.time():
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        rounded = round(value, 6)
        if abs(rounded - value) <= 2 * math.ulp(value):
            value = rounded
        if value.is_integer():
            return str(int(value))
    return str(value)


def _tables(path: Path):
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as file:
            yield path.stem, list(enumerate(csv.reader(file), 1))
    elif suffix == ".xlsx":
        workbook = load_workbook(path, data_only=True)
        try:
            for sheet in workbook.worksheets:
                title_rows = {span.min_row for span in sheet.merged_cells.ranges if span.max_col > span.min_col}
                rows = []
                for number, cells in enumerate(sheet.iter_rows(), 1):
                    values = [
                        str(cell.value).zfill(len(cell.number_format))
                        if type(cell.value) is int and re.fullmatch("0{2,}", cell.number_format)
                        else _cell(cell.value)
                        for cell in cells
                    ]
                    if number in title_rows and sum(bool(value.strip()) for value in values) == 1:
                        continue
                    rows.append((number, values))
                yield sheet.title, rows
        finally:
            workbook.close()
    elif suffix == ".numbers":
        try:
            from numbers_parser import Document
        except ImportError:
            raise ValueError("Numbers import needs numbers-parser. Export the workbook to .xlsx or .csv and retry.") from None
        try:
            workbook = Document(str(path))
            tables = [
                (f"{sheet.name}/{table.name}", list(enumerate(
                    ([_cell(value) for value in row] for row in table.rows(values_only=True)), 1
                )))
                for sheet in workbook.sheets for table in sheet.tables
            ]
        except Exception:
            raise ValueError("Could not read this Numbers workbook. Export it to .xlsx or .csv and retry.") from None
        yield from tables
    else:
        raise ValueError("Use a .csv, .xlsx, or .numbers roster.")


def _score_label(label: str) -> str:
    return label.removesuffix(" score")


def _column_keys(headers: list[str]) -> tuple[RosterKind, list[str | None]]:
    labels = [_label(header) for header in headers]
    keys = [_COLUMNS.get(label) for label in labels]
    scores = {_score_label(label) for label in labels}
    accuplacer = any(key and key.startswith("accuplacer_") for key in keys) or bool(
        scores & {"arithmetic", "qas", "aaf"}
    )
    act = any(key and key.startswith("act_") for key in keys if key != "act_id") or bool(
        scores & {"english", "math", "science", "composite"}
    )
    grade_script = "average" in labels and bool({"script", "bucket"}.intersection(labels))
    if grade_script:
        kind, sections = "gpa", ()
    elif accuplacer and not act:
        kind, sections = "accuplacer", _ACCUPLACER
    elif act and not accuplacer:
        kind, sections = "act", _ACT
    elif not (act or accuplacer) and any(key and ("gpa" in key or key.startswith("credits_")
                                                   or key in {"class_rank", "class_size"}) for key in keys):
        kind, sections = "gpa", ()
    else:
        kind, sections = "unknown", ()
    return kind, [
        key or (f"{kind}_{score}" if (score := _score_label(label)) in sections else None)
        for label, key in zip(labels, keys)
    ]


def _read_tables(path: Path):
    for table, raw_rows in _tables(path):
        rows = [(number, row) for number, row in raw_rows if any(value.strip() for value in row)]
        if not rows:
            continue
        index = 0
        if path.suffix.lower() != ".csv":
            # Skip single-cell titles without mistaking student values for header aliases.
            index = next((i for i, (_, row) in enumerate(rows)
                          if sum(bool(value.strip()) for value in row) >= 2
                          or any(key is not None for key in _column_keys(row)[1])), 0)
        _, header = rows[index]
        width = max(len(row) for _, row in rows[index:])
        headers = [header[i].strip() if i < len(header) else "" for i in range(width)]
        yield table, headers, rows[index + 1:]


def _row_values(headers: list[str], keys: list[str | None], row: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    reserved = set(keys)
    for i, header in enumerate(headers):
        key = keys[i]
        if key is None or key in values:
            label = header or f"Column {i + 1}"
            key = label
            n = 2
            while key in values or key in reserved:
                key = f"{label} ({n})"
                n += 1
        values[key] = row[i] if i < len(row) else ""
    return values


def read_table(path: str | Path) -> list[dict[str, str]]:
    """Read rows from all tables with their original column labels."""
    return [
        _row_values(headers, [None] * len(headers), row)
        for _, headers, rows in _read_tables(Path(path)) for _, row in rows
    ]


def split_name(value: str) -> tuple[str, str]:
    """Split a roster full name. Use a comma to preserve compound surnames."""
    if "," in value:
        last, first = value.split(",", 1)
        return first.strip(), last.strip()
    parts = value.split()
    suffixes = {"jr", "sr", "ii", "iii", "iv", "v"}
    if len(parts) > 2 and parts[-1].lower().strip(".") in suffixes:
        parts.pop()
    if len(parts) < 2:
        return value.strip(), ""
    surname = len(parts) - 1
    while surname > 1 and parts[surname - 1].casefold() in {"da", "de", "del", "di", "la", "van", "von"}:
        surname -= 1
    return " ".join(parts[:surname]), " ".join(parts[surname:])


def normalize_id(value: str | None) -> str:
    return re.sub(r"[\s\-‐‑–—]+", "", value or "").casefold()


def read_roster(path: str | Path) -> RosterTable:
    path = Path(path)
    rows, columns, kinds = [], [], set()
    namespace = sha256(str(path.resolve()).encode()).hexdigest()[:16]
    for table_index, (table, headers, raw_rows) in enumerate(_read_tables(path)):
        kind, keys = _column_keys(headers)
        kinds.add(kind)
        columns.extend(RosterColumn(table=table, header=label, canonical=key) for label, key in zip(headers, keys))
        for source_row, row in raw_rows:
            values = _row_values(headers, keys, row)
            if values.get("full_name"):
                first, last = split_name(values["full_name"])
                if not values.get("first_name") and first:
                    values["first_name"] = first
                if not values.get("last_name") and last:
                    values["last_name"] = last
            if kind == "gpa" and (field := _script_field(values.get("script", ""))):
                if values.get("average", "").strip() and not values.get(field, "").strip():
                    values[field] = values["average"]
            key = (normalize_id(values.get("student_id"))
                   or normalize_id(values.get("local_student_id"))
                   or normalize_id(values.get("student_number")))
            if not key and (act_id := normalize_id(values.get("act_id"))):
                key = f"act:{act_id}"
            if not key:
                key = f"row:{namespace}:{table_index}:{source_row}"
            rows.append(RosterRow(key=key, kind=kind, values=values, source_row=source_row, source_file=path.name))
    return RosterTable(kind=kinds.pop() if len(kinds) == 1 else "unknown", rows=rows, columns=columns)


def _script_field(script: str) -> str | None:
    return _GPA_SCRIPTS.get(" ".join(script.casefold().split()))


def group_grade_script_rows(rows: list[RosterRow]) -> dict[str, list[MetricReading]]:
    grouped: dict[str, list[MetricReading]] = {}
    for row in rows:
        script = row.values.get("script", "")
        value = row.values.get("average", "")
        if row.kind == "gpa" and script.strip() and value.strip():
            grouped.setdefault(row.key, []).append(MetricReading(
                script=script,
                canonical_field=_script_field(script),
                value=value,
                calc_date=row.values.get("calc_date") or None,
                source_file=row.source_file,
                source_row=row.source_row,
            ))
    return grouped


def normalize_dob(value: str | date | None) -> str | None:
    """Return an ISO birth date while leaving imported cell values intact."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not value:
        return None
    for pattern in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(value.strip(), pattern).date().isoformat()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(value.strip()).date().isoformat()
    except ValueError:
        return None


def parse_month_year(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    for pattern in ("%B %Y", "%b %Y", "%m/%Y", "%Y-%m"):
        try:
            parsed = datetime.strptime(value, pattern)
        except ValueError:
            continue
        return f"{parsed.year:04d}-{parsed.month:02d}"
    try:
        return date.fromisoformat(value).isoformat()[:7]
    except ValueError:
        try:
            return datetime.fromisoformat(value).date().isoformat()[:7]
        except ValueError:
            return None


def extract_test_sittings(rows: list[RosterRow]) -> list[TestSitting]:
    sittings = []
    for row in rows:
        if row.kind not in ("act", "accuplacer"):
            continue
        sections = _ACT if row.kind == "act" else _ACCUPLACER
        scores, nonnumeric = {}, {}
        for section in sections:
            field = f"{row.kind}_{section}"
            raw = row.values.get(field, "")
            value = raw.strip()
            if not value:
                continue
            maximum = 12 if row.kind == "act" and section == "writing" else 36
            if re.fullmatch(r"[0-9]{1,3}", value) and (
                1 <= int(value) <= maximum if row.kind == "act" else 200 <= int(value) <= 300
            ):
                scores[field] = value
            else:
                nonnumeric[field] = raw
        test_date = row.values.get("test_date") or None
        sittings.append(TestSitting(
            test=row.kind,
            test_date_raw=test_date,
            test_date_ym=parse_month_year(test_date),
            act_id=row.values.get("act_id") or None,
            scores=scores,
            nonnumeric_scores=nonnumeric,
            source_file=row.source_file,
            source_row=row.source_row,
        ))
    return sittings
