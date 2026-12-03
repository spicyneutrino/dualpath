"""T4: legacy SIS / dot-matrix style transcript. Monospace everywhere, no table borders, columns at fixed x
positions, ASCII rule lines. One long chronological list (term-code line, course rows, term subtotal, running
cumulative) that spans pages; the page header and column header repeat on every page."""

from __future__ import annotations

from decimal import Decimal

from . import template
from ._common import credit_pair, date, field_value, gpa, union
from ..records import q

LEFT, RIGHT, TOP, BOTTOM = 36, 576, 44, 752
FRAC = {"title": 0.17, "mark": 0.50, "ltr": 0.575, "att": 0.69, "ern": 0.80, "qpts": 0.915}
COLS = [("COURSE", "code", "left"), ("TITLE", "title", "left"), ("MARK", "mark", "right"), ("LTR", "ltr", "center"),
        ("ATT", "att", "right"), ("ERN", "ern", "right"), ("QPTS", "qpts", "right"), ("ST", "st", "right")]


class _Cursor:
    p = None
    y = 0.0
    rows = 0


@template(id="T4-mono-chrono", family="transcript", version="1.0", title="Monospace chronological transcript",
          description="Portrait letter; legacy dot-matrix look: monospace text, no borders, fixed-position columns, "
                      "ASCII rules; one chronological list of terms with TERM and CUM subtotal lines; header and "
                      "column header repeat on each page; IP status column; end-of-record block with signature.",
          inspiration="Generic layout of line-printer transcripts from older student information systems.")
def render(doc, s, rng):
    sch, c = s.school, s.cumulative
    sz = rng.choice([8, 8.5, 9, 9.5])
    lh = sz * rng.choice([1.3, 1.38, 1.46])
    cw = sz * 0.6
    max_rows = rng.randint(28, 44)
    w = RIGHT - LEFT
    X = {"code": LEFT, "st": RIGHT, **{k: LEFT + v * w for k, v in FRAC.items()}}
    eq, dash = "=" * int(w / cw), "-" * int(w / cw)
    cur = _Cursor()

    def txt(p, x, y, t, **k):
        return p.text(x, y, t, size=k.pop("size", sz), font="mono", **k)

    def val(p, loc, v, x, y, **k):
        return p.value(loc, v, x, y, size=k.pop("size", sz), font="mono", **k)

    def lv(p, loc, label, v, x, y, **k):
        return p.label_value(loc, label, v, x, y, size=sz, font="mono", **k)

    def header(p, first: bool) -> float:
        y = TOP
        name = sch.name.upper()
        if first:
            val(p, ("field", "transcript.school_name"), name, LEFT, y, size=sz + 2, bold=True)
        else:
            txt(p, LEFT, y, name, size=sz + 2, bold=True)
        txt(p, RIGHT, y, f"PAGE {p.n}", bold=True, align="right")
        y += lh * 1.25
        if first:
            r = val(p, ("field", "transcript.school_address"),
                    f"{sch.street}, {sch.city}, {sch.state} {sch.zip}".upper(), LEFT, y)
            r = lv(p, ("field", "transcript.school_phone"), "TEL", sch.phone, r[2] + cw * 3, y)
            lv(p, ("field", "transcript.school_code"), "CODE", sch.code, r[2] + cw * 3, y)
            y += lh * 0.95
        txt(p, LEFT, y, eq)
        y += lh * 1.2
        txt(p, LEFT, y, "STUDENT", bold=True)
        nx = LEFT + cw * 8
        if first:
            r = val(p, ("field", "student.last_name"), s.last.upper(), nx, y)
            txt(p, r[2], y, ", ")
            r = val(p, ("field", "student.first_name"), s.first.upper(), r[2] + cw * 2, y)
            txt(p, r[2] + cw, y, s.middle.upper())
            r = lv(p, ("field", "student.student_id"), "STUDENT NO", s.student_number, LEFT + w * 0.62, y)
        else:
            txt(p, nx, y, f"{s.last.upper()}, {s.first.upper()} {s.middle.upper()}")
            txt(p, LEFT + w * 0.62, y, "STUDENT NO", bold=True)
            txt(p, LEFT + w * 0.62 + cw * 11, y, s.student_number)
        y += lh
        if first:
            v, red = field_value(s, "student.date_of_birth", date(s.dob, "mdy"))
            r = lv(p, ("field", "student.date_of_birth"), "BIRTH DATE", v, LEFT, y, redact=red)
            r = lv(p, ("field", "transcript.student_grade_level"), "GRADE", str(s.grade_level), r[2] + cw * 4, y)
            lv(p, ("field", "transcript.graduation_date"), "EXPECTED GRAD", f"05/{s.grad_year}", r[2] + cw * 4, y)
            y += lh
            red = "student.street_address" in s.scenario.redacted
            r = lv(p, ("field", "student.street_address"), "ADDRESS", s.street.upper(), LEFT, y, redact=red)
            r = val(p, ("field", "student.city"), s.city.upper(), r[2] + cw * 2, y)
            r = val(p, ("field", "student.state"), s.state, r[2] + cw * 2, y)
            val(p, ("field", "student.zip"), s.zip, r[2] + cw * 2, y)
            y += lh
            txt(p, LEFT, y, "SYNTHETIC ACADEMIC RECORD - CHRONOLOGICAL BY TERM", bold=True)
            y += lh * 0.95
        txt(p, LEFT, y, eq)
        y += lh * 1.2
        for label, key, align in COLS:
            txt(p, X[key], y, label, bold=True, align=align)
        txt(p, LEFT, y + lh * 0.7, dash)
        return y + lh * 1.55

    def new_page(first: bool = False) -> None:
        cur.p = doc.page()
        cur.y = header(cur.p, first)
        cur.rows = 0

    def need(n: int) -> None:
        if cur.rows + n > max_rows or cur.y + n * lh > BOTTOM:
            new_page()

    def advance(k: float = 1.0) -> None:
        cur.y += lh * k
        cur.rows += k

    new_page(first=True)
    run_att = run_qp = run_ern = Decimal(0)
    for t in s.terms:
        n = len(t.results)
        need(1 + min(n, 2))
        p = cur.p
        a, b = t.school_year.split("-")
        lbl = f"TERM {a[2:]}{b[2:]}  GR {t.grade_level:02d}"
        ti = doc.gt.new_term(t.school_year)
        lr = txt(p, LEFT, cur.y, lbl, bold=True)
        doc.gt.set(("term", ti, "label"), lbl, p.n, lr)
        gx = LEFT + p.width(f"TERM {a[2:]}{b[2:]}  GR ", sz, "mono", True)
        doc.gt.set(("term", ti, "grade_level"), f"{t.grade_level:02d}", p.n,
                   (gx, lr[1], gx + p.width("00", sz, "mono", True), lr[3]))
        advance()
        for k, r in enumerate(t.results):
            need(3 if k == n - 1 and not t.in_progress else 1)
            p, y = cur.p, cur.y
            ci = doc.gt.new_course(ti)
            txt(p, X["code"], y, r.course.code)
            val(p, ("course", ti, ci, "name"), r.course.abbrev.upper(), X["title"], y)
            val(p, ("course", ti, ci, "final"), None if r.final is None else str(r.final), X["mark"], y, align="right")
            if r.letter:
                txt(p, X["ltr"], y, r.letter, align="center")
            ra = txt(p, X["att"], y, f"{float(r.attempted):.2f}", align="right")
            if r.earned is not None:
                re_ = txt(p, X["ern"], y, f"{float(r.earned):.2f}", align="right")
                doc.gt.set(("course", ti, ci, "credit"), credit_pair(r, 2), p.n, union(ra, re_),
                           mode="composite", note="attempted/earned")
            else:
                doc.gt.set(("course", ti, ci, "credit"), credit_pair(r, 2), p.n, ra, note="attempted; in progress")
                doc.gt.annotate("in_progress", ("course", ti, ci, "final"), "current-term course, no final mark")
                txt(p, X["st"], y, "IP", align="right")
            val(p, ("course", ti, ci, "quality_points"),
                None if r.quality_points is None else f"{float(r.quality_points):.2f}", X["qpts"], y, align="right")
            advance()
        p = cur.p
        if t.in_progress:
            txt(p, LEFT, cur.y, "TERM IN PROGRESS - NO CREDIT AWARDED")
            advance(1.6)
            continue
        att, ern, qp = Decimal(t.credits_attempted), Decimal(t.credits_earned), Decimal(t.quality_points)
        run_att, run_ern, run_qp = run_att + att, run_ern + ern, run_qp + qp
        y = cur.y
        x = LEFT
        txt(p, x, y, "TERM ATT", bold=True)
        ra = txt(p, x + cw * 9, y, f"{att:.2f}")
        txt(p, ra[2] + cw, y, "ERN", bold=True)
        re_ = txt(p, ra[2] + cw * 5, y, f"{ern:.2f}")
        doc.gt.set(("term", ti, "credits_total"), f"{att:.2f}/{ern:.2f}", p.n, union(ra, re_),
                   mode="composite", note="attempted/earned")
        txt(p, re_[2] + cw, y, "QPTS", bold=True)
        rq = val(p, ("term", ti, "quality_points_total"), f"{qp:.2f}", re_[2] + cw * 6, y)
        txt(p, rq[2] + cw, y, "GPA", bold=True)
        val(p, ("term", ti, "gpa"), gpa(t.gpa, 3), rq[2] + cw * 5, y)
        advance()
        txt(p, LEFT, cur.y, f"CUM  ATT {run_att:.2f} ERN {run_ern:.2f} QPTS {run_qp:.2f} "
                            f"GPA {q(run_qp / run_att, Decimal('0.001'))}")
        advance(1.6)

    need(14)
    p = cur.p
    txt(p, LEFT, cur.y, dash)
    advance()
    txt(p, LEFT, cur.y, "*** END OF RECORD ***", bold=True)
    advance(1.3)
    half = LEFT + w * 0.5
    lv(p, ("field", "transcript.cumulative_gpa"), "CUM UNWEIGHTED GPA", gpa(c["unweighted_gpa"], 4), LEFT, cur.y)
    lv(p, ("field", "transcript.weighted_gpa"), "WEIGHTED GPA", gpa(c["weighted_gpa"], 4), half, cur.y)
    advance()
    lv(p, ("field", "transcript.credits_attempted"), "CREDITS ATTEMPTED", f"{float(c['credits_attempted']):.2f}", LEFT, cur.y)
    lv(p, ("field", "transcript.total_credits"), "CREDITS EARNED", f"{float(c['credits_earned']):.2f}", half, cur.y)
    advance()
    lv(p, ("field", "transcript.total_quality_points"), "QUALITY POINTS", f"{float(c['quality_points']):.2f}", LEFT, cur.y)
    txt(p, half, cur.y, "RANK", bold=True)
    r = val(p, ("field", "transcript.class_rank"), str(s.class_rank), half + cw * 5, cur.y)
    txt(p, r[2] + cw, cur.y, "OF", bold=True)
    val(p, ("field", "transcript.class_size"), str(s.class_size), r[2] + cw * 4, cur.y)
    advance(1.6)
    txt(p, LEFT, cur.y, "THIS IS A TRUE AND COMPLETE COPY OF THE ACADEMIC RECORD OF THE")
    advance()
    txt(p, LEFT, cur.y, "STUDENT NAMED ABOVE AS MAINTAINED BY THIS SCHOOL.")
    advance(2.2)
    sy = cur.y
    p.signature(("field", "transcript.signature_present"), (LEFT, sy - 14, LEFT + 190, sy + 4), rng.random() < 0.9, rng)
    txt(p, LEFT, sy + 4 + 0.0, "_" * int(190 / cw))
    txt(p, LEFT, sy + 4 + lh, f"REGISTRAR  {sch.registrar.upper()}")
