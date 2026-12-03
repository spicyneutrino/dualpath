"""Formatting helpers shared by templates. Displayed strings are what the ground truth records, so every format
here must stay parseable by dualpath.normalize (marks: "90", "A", "90/A"; dates: numeric or month-name)."""

from __future__ import annotations

import random

from ..records import CourseResult, Student, Term, letter, periods_for  # noqa: F401

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]


def date(iso: str, style: str) -> str:
    """iso YYYY-MM-DD or YYYY-MM. styles: mdy (11/05/2026), mdy2 (11-05-2026), iso, long (November 5, 2026),
    short (Nov 5, 2026), my (11/2026), month_year (November 2026)."""
    parts = [int(p) for p in iso.split("-")]
    y, m, d = parts[0], parts[1], parts[2] if len(parts) > 2 else None
    if style == "iso":
        return iso
    if d is None or style in ("my", "month_year"):
        return f"{MONTHS[m - 1]} {y}" if style in ("month_year", "long", "short") else f"{m:02d}/{y}"
    return {"mdy": f"{m:02d}/{d:02d}/{y}", "mdy2": f"{m:02d}-{d:02d}-{y}", "long": f"{MONTHS[m - 1]} {d}, {y}",
            "short": f"{MONTHS[m - 1][:3]} {d}, {y}"}[style]


def school_year(sy: str, style: str) -> str:
    a, b = sy.split("-")
    return {"full": sy, "short": f"{a}-{b[2:]}", "slash": f"{a[2:]}/{b[2:]}", "sy": f"SY {a}-{b}"}[style]


def mark(value: int | None, scale: str, style: str) -> str | None:
    """style: num (90), letter (A), both (90/A). scale is the school's (Student.school.scale)."""
    if value is None:
        return None
    ltr = letter(value, scale)
    return {"num": str(value), "letter": ltr, "both": f"{value}/{ltr}"}[style]


def union(*rects):
    return (min(r[0] for r in rects), min(r[1] for r in rects), max(r[2] for r in rects), max(r[3] for r in rects))


def credit_pair(r: CourseResult, places: int = 1) -> str:
    """GT convention when attempted and earned are both printed: "attempted/earned" (attempted only while in progress)."""
    att = credit(r.attempted, places)
    return att if r.earned is None else f"{att}/{credit(r.earned, places)}"


def credit(v: str | None, places: int = 1) -> str | None:
    return None if v is None else f"{float(v):.{places}f}"


def gpa(v: str | None, places: int) -> str | None:
    return None if v is None else f"{float(v):.{places}f}"


def full_name(s: Student, order: str = "last_first") -> str:
    return {"last_first": f"{s.last}, {s.first} {s.middle}.", "first_last": f"{s.first} {s.middle}. {s.last}",
            "caps": f"{s.last.upper()}, {s.first.upper()} {s.middle}"}[order]


def name_value(s: Student, field: str) -> str:
    """first_name honours a planned conflict (nickname) on the documents that show it."""
    if field == "first_name":
        return s.scenario.conflicts.get("student.first_name", s.first)
    return s.last


def field_value(s: Student, path: str, value: str | None, conflict: bool = False) -> tuple[str | None, bool]:
    """(value to show, redact?) for a student/application field, applying the scenario. `conflict` documents show
    the scenario's conflicting value instead."""
    sc = s.scenario
    if path in sc.redacted:
        return value, True
    if path in sc.blank:
        return None, False
    if conflict and path in sc.conflicts:
        return sc.conflicts[path], False
    return value, False


def ssn_value(s: Student) -> tuple[str | None, bool]:
    if s.scenario.ssn_display == "redacted":
        return s.ssn, True
    if s.scenario.ssn_display == "masked":
        return f"XXX-XX-{s.ssn[-4:]}", False
    return None, False


def completed_terms(s: Student) -> list[Term]:
    return [t for t in s.terms if not t.in_progress]


def pick(rng: random.Random, *options):
    return rng.choice(options)
