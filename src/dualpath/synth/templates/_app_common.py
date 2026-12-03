"""Helpers shared by the application-form templates (A1-A3, C1-C2). Private to those modules."""

from __future__ import annotations

from ..records import TERMS_REQUESTED
from ._common import date, field_value, ssn_value

TITLE = "Dual Enrollment Application (Synthetic Sample)"
GENERIC = "Print clearly. Complete all sections."
PROGRAM_LABELS = {"academic": "Academic", "cte": "Career & Technical Education"}
YES_NO = ["Yes", "No"]


def hand_on(s) -> bool:
    return s.scenario.handwritten_application


def resolve(s, path, raw, fmt=None, conflict=True):
    """(display value | None, redact?) for an applicant-entered field."""
    if path == "student.ssn":
        v, red = ssn_value(s)
    else:
        v, red = field_value(s, path, raw, conflict)
    if v is not None and fmt:
        v = fmt(v)
    return v, red


def put(p, s, path, raw, x, y, size=9, fmt=None, conflict=True, min_w=60, font="sans", **kw):
    """Applicant-entered value at (x, y), recorded under `path`."""
    v, red = resolve(s, path, raw, fmt, conflict)
    hand = hand_on(s) and v is not None
    return p.value(("field", path), v, x, y, size=size * 0.85 if hand else size, font=font, hand=hand,
                   redact=red, min_w=min_w, **kw)


def box(p, s, path, label, raw, r, size=9, fmt=None, font="sans", border=0.5, lsize=5.5):
    """Boxed cell: tiny label top-left, value inside."""
    x, y, x1, y1 = r
    if border:
        p.rect(r, w=border)
    p.text(x + 2.5, y + 6.5, label, lsize, font)
    return put(p, s, path, raw, x + 4, y1 - 5.5, size, fmt, font=font, min_w=x1 - x - 12)


def under(p, s, path, label, raw, x, y, w, size=8.5, fmt=None, font="sans"):
    """Label followed by a fill-in rule from the label to x+w."""
    v, red = resolve(s, path, raw, fmt)
    hand = hand_on(s) and v is not None
    lw = p.width(label, size, font, True)
    return p.label_value(("field", path), label, v, x, y, size=size * 0.85 if hand else size, line_to=x + w, font=font,
                         hand=hand, redact=red, min_w=max(20, w - lw - 10))


def letterhead(p, s, y, font="sans", x=306, align="center", size=15, title_size=11):
    """College name (recorded) and title; returns the y below them."""
    p.value(("field", "application.college_name"), s.application.college, x, y, size=size, font=font, bold=True, align=align)
    p.text(x, y + size + 1, TITLE, title_size, font, bold=True, align=align)
    return y + size + 1


def rev_line(p, s, right_x, y, size=7, font="sans", style="mdy"):
    """`Rev. <date>` right-aligned at right_x; the date is recorded."""
    d = date(s.application.form_revision_date, style)
    x = right_x - p.width(d, size, font)
    lr = p.text(x - 2, y, "Rev.", size, font, align="right")
    p.value(("field", "application.form_revision_date"), d, x, y, size=size, font=font)
    return lr


def gpa_put(p, s, rng, x, y, size=9, font="sans", min_w=40, hand=None):
    gpa = s.scenario.conflicts.get("certification.reported_gpa", s.application.reported_gpa)
    hand = rng.random() < 0.7 if hand is None else hand
    return p.value(("field", "certification.reported_gpa"), gpa, x, y, size=size * 0.9 if hand else size, font=font,
                   hand=hand, min_w=min_w)


def certifier_put(p, s, x, y, size=9, font="sans", min_w=80):
    return p.value(("field", "certification.certifier_name"), s.application.counselor_name, x, y, size=size, font=font,
                   min_w=min_w)


def term_choice(p, s, x, y, size=8, gap=10, shape="box"):
    v, _ = resolve(s, "application.term_requested", s.application.term_requested)
    return p.choice(("field", "application.term_requested"), TERMS_REQUESTED, v, x, y, size, gap, shape, hand_on(s))


def employee_choice(p, s, x, y, size=8, gap=10, shape="box"):
    sel, _ = resolve(s, "application.guardian_is_college_employee",
                     "Yes" if s.application.guardian_is_college_employee else "No")
    return p.choice(("field", "application.guardian_is_college_employee"), YES_NO, sel, x, y, size, gap, shape, hand_on(s))


def student_sig(p, s, rng, r):
    return p.signature(("field", "application.student_signature_present"), r, s.application.student_signed, rng)


def guardian_sig(p, s, rng, r):
    return p.signature(("field", "application.guardian_signature_present"), r, s.application.guardian_signed, rng)


def counselor_sig(p, s, rng, r):
    return p.signature(("field", "certification.certifier_signature_present"), r, s.application.counselor_signed, rng)


def plain_date(p, s, x, y, size=9, font="sans", style="mdy"):
    """A repeated copy of the signing date, drawn but not recorded."""
    d = date(s.application.signed_date, style)
    if hand_on(s):
        return p.handwriting(x, y, d, size=size * 1.05)
    return p.text(x, y, d, size, font)


def course_cells(s, i):
    """(code, title, crn) of course i, or (None, None, None)."""
    return s.application.courses[i] if i < len(s.application.courses) else (None, None, None)


def course_loc(i, kind):
    return ("field", f"application.course_{i + 1}_{kind}")


def band(p, x, y, w, text, h=12, size=8, fill=(0.2, 0.2, 0.25), font="sans"):
    p.rect((x, y, x + w, y + h), w=0, fill=fill)
    p.text(x + 4, y + h - 3.2, text, size, font, bold=True, color=(1, 1, 1))
    return y + h
