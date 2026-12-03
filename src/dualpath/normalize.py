"""Deterministic value normalization and institution-independent consistency checks.

`normalize(value, type)` maps a verbatim string to a canonical, hashable value (or None when it does not
parse). The `validate` step uses it to flag records whose own numbers disagree; it assumes no grade scale."""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal
from fractions import Fraction
from typing import Any, Literal, NamedTuple

from .pipeline import Context, StepResult, step
from .schema import CourseRow, DocumentRecord, Reading, TermBlock, flatten

_NUM = r"\d+(?:\.\d+)?|\.\d+"
_DECIMAL = re.compile(rf"[+-]?(?:{_NUM})")
_INT = re.compile(r"[+-]?\d+")
_ORDINAL = re.compile(r"(?<=\d)(st|nd|rd|th)$", re.I)
_MARK = re.compile(rf"({_NUM})\s*/\s*([A-Za-z]{{1,2}}[+-]?)")
_LETTER = re.compile(r"[A-Za-z]{1,2}[+-]?")
_CREDIT = re.compile(rf"({_NUM})(?:\s*/\s*({_NUM}))?")
_ZIP = re.compile(r"(\d{5})(?:[-\s]?(\d{4}))?")
_DATE_PREFIX = r"^[^\d]*"
_DATES = (
    (re.compile(_DATE_PREFIX + r"(\d{4})-(\d{1,2})-(\d{1,2})\s*$"), "ymd"),
    (re.compile(_DATE_PREFIX + r"(\d{4})-(\d{1,2})\s*$"), "ym"),
    (re.compile(_DATE_PREFIX + r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})\s*$"), "mdy"),
    (re.compile(_DATE_PREFIX + r"(\d{1,2})[/-](\d{4})\s*$"), "my"),
)
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                       "dec"), 1)}
_NAMED_DATE = re.compile(r"^\W*(?:(\d{1,2})\s+)?([A-Za-z]{3,9})\.?\s+(?:(\d{1,2}),?\s+)?(\d{4})\s*$")
_TRUE = {"true", "yes", "y", "x", "checked", "t", "1", "✓", "✔"}
_FALSE = {"false", "no", "n", "unchecked", "f", "0"}


class Normalized(NamedTuple):
    raw: str | None
    canonical: Any
    type: str


def collapse(s: str | None) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _text(s: str) -> str | None:
    t = collapse(unicodedata.normalize("NFKC", s).casefold())
    t = re.sub(r"^[\W_]+|[\W_]+$", "", t)
    return t or None


def _dec(s: str) -> Decimal | None:
    s = s.strip().replace(",", "")
    return Decimal(s) if _DECIMAL.fullmatch(s) else None


def _int(s: str) -> int | None:
    s = _ORDINAL.sub("", s.strip().replace(",", ""))
    if _INT.fullmatch(s):
        return int(s)
    d = _dec(s)
    return int(d) if d is not None and d == d.to_integral_value() else None


def _number(s: str) -> int | Decimal:
    d = Decimal(s)
    return int(d) if d == d.to_integral_value() else d


def _date(s: str) -> str | None:
    m = _NAMED_DATE.match(s)
    if m and m.group(2)[:3].lower() in _MONTHS and not (m.group(1) and m.group(3)):
        y, mo, d = int(m.group(4)), _MONTHS[m.group(2)[:3].lower()], int(day) if (day := m.group(1) or m.group(3)) else None
        try:
            date(y, mo, 1 if d is None else d)
        except ValueError:
            return None
        return f"{y:04d}-{mo:02d}" + (f"-{d:02d}" if d else "")
    for rx, kind in _DATES:
        m = rx.match(s)
        if not m:
            continue
        n = [int(g) for g in m.groups()]
        y, mo, d = {"ymd": lambda: (n[0], n[1], n[2]), "ym": lambda: (n[0], n[1], None),
                    "mdy": lambda: (n[2], n[0], n[1]), "my": lambda: (n[1], n[0], None)}[kind]()
        try:
            date(y, mo, 1 if d is None else d)
        except ValueError:
            return None
        return f"{y:04d}-{mo:02d}" + (f"-{d:02d}" if d else "")
    return None


def _school_year(s: str) -> str | None:
    if match := re.fullmatch(r"Fall (\d{4})", s, re.I):
        start = int(match[1])
        end = start + 1
    elif match := re.fullmatch(r"(\d{4})\s*[-–—/]\s*(\d{4})", s):
        start, end = map(int, match.groups())
    elif match := (re.fullmatch(r"TERM (\d{2})(\d{2})", s, re.I)
                   or re.fullmatch(r"(\d{2})[/-](\d{2})", s)):
        first, last = match.groups()
        start = 2000 + int(first)
        end = start + 1
        if end % 100 != int(last):
            return None
    else:
        return None
    return f"{start:04d}-{end:04d}" if 0 < start < end <= 9999 and end == start + 1 else None


def _mark(s: str) -> tuple | None:
    m = _MARK.fullmatch(s)
    if m:
        return (_number(m.group(1)), m.group(2).upper())
    if _LETTER.fullmatch(s):
        return (None, s.upper())
    if _DECIMAL.fullmatch(s):
        return (_number(s), None)
    return None


def _credit(s: str) -> tuple | None:
    m = _CREDIT.fullmatch(s)
    if not m:
        return None
    return (Decimal(m.group(1)), Decimal(m.group(2)) if m.group(2) else None)


def _phone(s: str) -> str | None:
    digits = re.sub(r"\D", "", s)
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    return digits or None


def _zip(s: str) -> str | None:
    m = _ZIP.fullmatch(s)
    return f"{m.group(1)}-{m.group(2)}" if m and m.group(2) else (m.group(1) if m else None)


def _bool(s: str) -> bool | None:
    t = s.casefold().strip(" .")
    return True if t in _TRUE else False if t in _FALSE else None


_PARSERS = {"text": _text, "integer": _int, "decimal": _dec, "date": _date, "bool": _bool,
            "mark": _mark, "credit": _credit, "phone": _phone, "zip": _zip, "school_year": _school_year}


def normalize(value: str | None, type: str = "text") -> Any:
    """Canonical value, or None if empty or unparseable. Text is casefolded; integers are int; decimals are
    Decimal (equality is numeric, `str()` keeps the written precision); dates are ISO `YYYY-MM[-DD]`;
    marks are (number|None, LETTER|None); credits are (attempted, earned|None) Decimals."""
    s = collapse(value)
    if not s:
        return None
    return _PARSERS[type](s)


def normalize_with_raw(value: str | None, type: str = "text") -> Normalized:
    return Normalized(value, normalize(value, type), type)


def comparison_key(value: str | None, type: str = "text") -> Any:
    """Hashable key for equality: the canonical value, or the normalized text when the value does not parse."""
    c = normalize(value, type)
    if type == "text" and c is not None:
        return re.sub(r"[\W_]+", "", c)  # spacing and punctuation inside names are scan noise, not content
    return c if c is not None else ("raw", _text(collapse(value)))


def to_json(canon: Any) -> Any:
    if isinstance(canon, Decimal):
        return str(canon)
    if isinstance(canon, tuple):
        return [to_json(c) for c in canon]
    return canon


# ---------------------------------------------------------------------------------------------- validate

SUM_TOLERANCE = Decimal("0.005")
GPA_TOLERANCE = Decimal("0.0005")
SUBSCORES = ("english", "math", "reading", "science")
_UNAWARDED_MARKS = {"ip", "in progress", "in-progress", "pending", "not yet awarded"}
_EMPTY_STATUSES = {"blank", "not_applicable"}
_ATTEMPTED_ONLY = re.compile(r"\b(?:in[- ]progress|attempted[- ]only|no credit awarded yet)\b", re.I)


def _present(r: Reading | None) -> bool:
    return r is not None and r.status == "present" and bool(r.value)


def _component(credit: tuple, which: str) -> Decimal:
    return credit[0] if which == "attempted" or credit[1] is None else credit[1]


def _unawarded(final: Reading) -> bool:
    return final.status in _EMPTY_STATUSES or (_present(final) and collapse(final.value).casefold() in _UNAWARDED_MARKS)


def _has_final(final: Reading) -> bool:
    return _present(final) and not _unawarded(final) and normalize(final.value, "mark") is not None


def course_status(row: CourseRow, term: TermBlock | None = None) -> Literal["completed", "in_progress", "unknown"]:
    """A readable final and earned credit indicate completion, and conflicting or unreadable evidence is unknown.
    A blank or pending final indicates progress when credit is attempted only or the term has no totals."""
    credit = normalize(row.credit.value, "credit") if _present(row.credit) else None
    if row.final.alternatives or row.credit.alternatives:
        return "unknown"
    earned = credit[1] if credit is not None else None
    if earned is not None and earned > credit[0]:
        return "unknown"
    attempted_only = _ATTEMPTED_ONLY.search(row.credit.evidence or "") is not None
    if not _unawarded(row.final):
        return "completed" if _has_final(row.final) and credit is not None and not attempted_only else "unknown"
    if credit is None and row.credit.status not in _EMPTY_STATUSES:
        return "unknown"
    if earned or row.quality_points.status not in _EMPTY_STATUSES:
        return "unknown"
    no_totals = term is not None and all(
        r.status in _EMPTY_STATUSES for r in (term.credits_total, term.quality_points_total, term.gpa)
    )
    single_attempted = credit is not None and earned is None and (term is None or attempted_only)
    explicit_pending = _present(row.final) and _unawarded(row.final)
    return "in_progress" if no_totals or single_attempted or explicit_pending else "unknown"


class _Checks:
    def __init__(self, record: DocumentRecord):
        self.labels = {id(r): k for k, r in flatten(record).items()}
        self.results: list[dict] = []
        self.failed: list[Reading] = []

    def add(self, cid: str, name: str, result: str, detail: str, readings: list[Reading]) -> None:
        paths = [self.labels.get(id(r), "?") for r in readings]
        evidence = [
            {"path": path, "page": r.page, "evidence": r.evidence}
            for path, r in zip(paths, readings) if r.page is not None or r.evidence is not None
        ]
        self.results.append({"id": cid, "check": name, "result": result, "detail": detail, "fields": paths,
                             "evidence": evidence})
        if result == "fail":
            self.failed += readings


def _sum_check(chk: _Checks, cid: str, name: str, total: Reading, rows: list[Reading], type: str) -> None:
    involved = [total, *rows]
    if not _present(total):
        return chk.add(cid, name, "skip", "term total not present", involved)
    if not rows:
        return chk.add(cid, name, "skip", "no applicable course rows", involved)
    tv = normalize(total.value, type)
    parsed, missing = [], 0
    for r in rows:
        if not _present(r):
            missing += 1
            continue
        parsed.append(normalize(r.value, type))
    if tv is None or any(p is None for p in parsed):
        return chk.add(cid, name, "fail", "unparseable value", involved)
    if missing:
        return chk.add(cid, name, "skip", f"{missing} row(s) without a value", involved)
    if type == "credit":
        pairs = [(sum(_component(p, w) for p in parsed), _component(tv, w)) for w in ("attempted", "earned")]
    else:
        pairs = [(sum(parsed), tv)]
    ok = all(abs(a - b) <= SUM_TOLERANCE for a, b in pairs)
    detail = "; ".join(f"rows {a} vs total {b}" for a, b in pairs)
    chk.add(cid, name, "pass" if ok else "fail", detail, involved)


def validate_record(record: DocumentRecord) -> tuple[DocumentRecord, list[dict]]:
    """Copy of `record` with needs_review set on fields involved in failed checks, plus every check's result."""
    rec = record.model_copy(deep=True)
    chk = _Checks(rec)
    cumulative_terms = []
    for ti, term in enumerate(rec.terms):
        base = f"terms[{ti}]"
        statuses = [course_status(row, term) for row in term.courses]
        rows = [row for row, status in zip(term.courses, statuses) if status != "in_progress"]
        if rows or not term.courses:
            cumulative_terms.append(term)
            if _present(term.gpa):
                _gpa_check(chk, f"{base}.gpa", "term quality points / attempted credits matches term GPA",
                           term.gpa, [term.quality_points_total], [term.credits_total], precision_aware=True)
        _sum_check(chk, f"{base}.credits_sum", "row credits sum to credits_total", term.credits_total,
                   [c.credit for c in rows], "credit")
        _sum_check(chk, f"{base}.qp_sum", "row quality points sum to quality_points_total",
                   term.quality_points_total, [c.quality_points for c in rows], "decimal")
        for ci, (row, status) in enumerate(zip(term.courses, statuses)):
            cid, name = f"{base}.courses[{ci}].final_present", "final mark present when credit is earned"
            involved = [row.final, row.credit]
            credit = normalize(row.credit.value, "credit") if _present(row.credit) else None
            if status == "in_progress":
                chk.add(cid, name, "skip", "course in progress", involved)
            elif credit is None:
                chk.add(cid, name, "skip", "credit not present or unparseable", involved)
            elif _component(credit, "earned") <= 0:
                chk.add(cid, name, "skip", "no credit earned", involved)
            else:
                ok = _has_final(row.final)
                chk.add(cid, name, "pass" if ok else "fail",
                        "final mark present" if ok else "final mark missing or unreadable", involved)
    _cumulative_checks(chk, rec, cumulative_terms)
    for i, test in enumerate(rec.tests):
        _composite_check(chk, f"tests[{i}].composite", test.scores)
    for r in chk.failed:
        r.needs_review = True
    return rec, chk.results


def _gpa_check(chk: _Checks, cid: str, name: str, gpa: Reading | None,
               qps: list[Reading], crs: list[Reading], *, precision_aware: bool = False) -> None:
    involved = [r for r in [gpa, *qps, *crs] if r is not None]
    if not _present(gpa) or not crs or not all(_present(r) for r in qps + crs):
        return chk.add(cid, name, "skip", "GPA or a term total missing", involved)
    qp_vals = [normalize(r.value, "decimal") for r in qps]
    cr_vals = [normalize(r.value, "credit") for r in crs]
    if None in qp_vals or None in cr_vals:
        return chk.add(cid, name, "skip", "unparseable term total", involved)
    if (g := normalize(gpa.value, "decimal")) is None:
        return chk.add(cid, name, "fail", "unparseable GPA", [gpa])
    attempted = sum(_component(c, "attempted") for c in cr_vals)
    if attempted <= 0:
        return chk.add(cid, name, "skip", "zero attempted credits", involved)
    computed = sum(qp_vals) / attempted
    # Term GPAs are often rounded twice (4 dp, then 3 dp), so allow one unit of the printed precision there.
    tolerance = max(GPA_TOLERANCE, Decimal(1).scaleb(g.as_tuple().exponent)) if precision_aware else GPA_TOLERANCE
    ok = abs(computed - g) <= tolerance
    chk.add(cid, name, "pass" if ok else "fail", f"computed {computed:.4f} vs written {g}", involved)


def _cumulative_checks(chk: _Checks, rec: DocumentRecord, terms: list[TermBlock]) -> None:
    cum = rec.fields.get("transcript.cumulative_gpa")
    dated = all(_present(t.school_year) and normalize(t.school_year.value, "school_year") for t in terms)
    crs = [t.credits_total for t in terms] if dated else []
    _gpa_check(chk, "cumulative_gpa", "total quality points / total credits matches cumulative GPA",
               cum, [t.quality_points_total for t in terms], crs)

    rep = rec.fields.get("certification.reported_gpa")
    cid, name = "reported_gpa", "GPA reported on the certification matches the transcript cumulative GPA"
    if not (_present(rep) and _present(cum)):
        chk.add(cid, name, "skip", "reported or cumulative GPA missing", [r for r in (rep, cum) if r is not None])
    else:
        a, b = normalize(rep.value, "decimal"), normalize(cum.value, "decimal")
        ok = a is not None and b is not None and abs(a - b) <= SUM_TOLERANCE
        chk.add(cid, name, "pass" if ok else "fail", f"reported {rep.value} vs transcript {cum.value}", [rep, cum])

    tc = rec.fields.get("transcript.total_credits")
    cr_vals = [normalize(r.value, "credit") if _present(r) else None for r in crs]
    cid, name = "total_credits", "sum of earned term credits matches transcript total_credits"
    if not _present(tc) or not cr_vals or None in cr_vals:
        chk.add(cid, name, "skip", "transcript total_credits or a readable term credit total missing",
                [r for r in [tc, *crs] if r is not None])
    elif (t := normalize(tc.value, "decimal")) is None:
        chk.add(cid, name, "fail", "unparseable total_credits", [tc])
    else:
        total = sum(_component(c, "earned") for c in cr_vals)
        ok = abs(total - t) <= SUM_TOLERANCE
        chk.add(cid, name, "pass" if ok else "fail", f"terms {total} vs written {t}", [tc, *crs])


def _composite_check(chk: _Checks, cid: str, scores: dict[str, Reading]) -> None:
    # Some tests changed rules over time (e.g. a composite that dropped science), so either mean is accepted.
    name = "composite is the rounded mean of the four subscores, or of the first three"
    s = {k.strip().lower(): v for k, v in scores.items()}
    parts = [s.get(k) for k in (*SUBSCORES, "composite")]
    if not all(_present(p) for p in parts):
        return chk.add(cid, name, "skip", "a subscore or the composite is missing", [r for r in parts if r is not None])
    vals = [normalize(p.value, "integer") for p in parts]
    if None in vals:
        return chk.add(cid, name, "fail", "unparseable score", parts)
    means = [Fraction(sum(vals[:4]), 4), Fraction(sum(vals[:3]), 3)]
    ok = any(abs(vals[4] - m) <= Fraction(1, 2) for m in means)
    chk.add(cid, name, "pass" if ok else "fail",
            f"composite {vals[4]} vs means {', '.join(f'{float(m):.2f}' for m in means)}", parts)


@step("validate")
def validate(ctx: Context, cfg: dict) -> StepResult:
    """cfg: record_from (step id of a DocumentRecord). Output is a copy of that record with needs_review set."""
    record = ctx.get(cfg["record_from"]).output
    out, checks = validate_record(record)
    count = lambda r: sum(c["result"] == r for c in checks)  # noqa: E731
    return StepResult(output=out, notes={"checks": checks, "passed": count("pass"), "failed": count("fail"),
                                         "skipped": count("skip")})
