"""T1: student-information-system style transcript, one table per school year, portrait letter, single column.
Multi-page with repeated column headers and a continuation banner. Separate attempted / earned credit columns,
per-period marks, term totals line, cumulative summary box with unweighted and weighted GPA."""

from __future__ import annotations

from . import template
from ._common import credit, credit_pair, date, full_name, gpa, mark, periods_for, school_year, union
from ..render import Col, TableStyle

TOP, BOTTOM = 40, 700


@template(id="T1-sis-year", family="transcript", version="1.0", title="SIS year-block transcript",
          description="Portrait letter; one bordered table per school year; period marks, final, attempted and "
                      "earned credit, quality points; term totals line; cumulative summary box; registrar "
                      "signature and seal; repeats headers on continuation pages.",
          inspiration="Generic layout of transcripts exported by commercial student information systems.")
def render(doc, s, rng):
    sch = s.school
    heads = periods_for(sch.period_scheme)
    mstyle = rng.choice(["num", "both"])
    fstyle = rng.choice(["both", "letter", "num"])
    st = TableStyle(font=rng.choice(["sans", "serif"]), size=rng.choice([7, 7.5, 8]), row_h=rng.choice([11, 12, 13]),
                    header_fill=rng.choice([0.85, 0.92, None]), zebra=rng.choice([None, 0.96]))
    pw = 532
    cols = ([Col("Course", 52), Col("Course Title", 168)] + [Col(h, 26, "center") for h in heads] +
            [Col("Final", 38, "center"), Col("Att", 34, "right"), Col("Earn", 34, "right"), Col("QP", 40, "right")])
    scale = (pw - 0) / sum(c.width for c in cols)
    for c in cols:
        c.width *= scale

    def header(p, cont: bool):
        p.value(("field", "transcript.school_name"), sch.name, 40, TOP + 14, size=13, bold=True) if not cont else \
            p.text(40, TOP + 14, sch.name, 13, bold=True)
        if cont:
            p.text(572, TOP + 14, f"{full_name(s)} - continued", 8, align="right")
            return TOP + 34
        p.value(("field", "transcript.school_address"), f"{sch.street}, {sch.city}, {sch.state} {sch.zip}", 40, TOP + 27, 8)
        p.label_value(("field", "transcript.school_phone"), "Phone", sch.phone, 330, TOP + 27, 8)
        p.label_value(("field", "transcript.school_code"), "School Code", sch.code, 460, TOP + 27, 8)
        p.text(306, TOP + 46, "STUDENT ACADEMIC RECORD", 11, bold=True, align="center")
        y = TOP + 64
        p.rect((40, y - 10, 572, y + 34), w=0.6)
        p.label_value(("field", "student.last_name"), "Last Name", s.last, 46, y, 8)
        p.label_value(("field", "student.first_name"), "First", s.scenario.conflicts.get("student.first_name", s.first), 230, y, 8)
        p.label_value(("field", "student.student_id"), "Student ID", s.student_number, 420, y, 8)
        dob, red = (s.dob, "student.date_of_birth" in s.scenario.redacted)
        p.label_value(("field", "student.date_of_birth"), "Birth Date", date(dob, "mdy"), 46, y + 13, 8, redact=red)
        p.label_value(("field", "transcript.student_grade_level"), "Grade", str(s.grade_level), 230, y + 13, 8)
        p.label_value(("field", "transcript.graduation_date"), "Anticipated Graduation", f"05/{s.grad_year}", 330, y + 13, 8)
        red = "student.street_address" in s.scenario.redacted
        p.label_value(("field", "student.street_address"), "Address", s.street, 46, y + 26, 8, redact=red)
        p.label_value(("field", "student.city"), "City", s.city, 260, y + 26, 8)
        p.label_value(("field", "student.state"), "State", s.state, 400, y + 26, 8)
        p.label_value(("field", "student.zip"), "ZIP", s.zip, 470, y + 26, 8)
        return y + 50

    p = doc.page()
    y = header(p, False)
    for t in s.terms:
        need = (len(t.results) + 3) * st.row_h + 20
        if y + need > BOTTOM:
            p = doc.page()
            y = header(p, True)
        ti = doc.gt.new_term(t.school_year)
        lbl = f"{school_year(t.school_year, 'full')}   Grade {t.grade_level:02d}   {sch.short_name}"
        p.rect((40, y, 572, y + 13), w=0, fill=(0.2, 0.2, 0.2) if st.header_fill else (0.9, 0.9, 0.9))
        color = (1, 1, 1) if st.header_fill else (0, 0, 0)
        lr = p.text(44, y + 9.5, lbl, 8.5, bold=True, color=color)
        doc.gt.set(("term", ti, "label"), lbl, p.n, lr)
        gx = 44 + p.width(f"{school_year(t.school_year, 'full')}   Grade ", 8.5, bold=True)
        doc.gt.set(("term", ti, "grade_level"), f"{t.grade_level:02d}", p.n, (gx, lr[1], gx + p.width("00", 8.5, bold=True), lr[3]))
        y += 13
        rows = []
        cis = []
        for r in t.results:
            ci = doc.gt.new_course(ti)
            cis.append(ci)
            row = [r.course.code, (r.course.name, ("course", ti, ci, "name"))]
            for h in heads:
                v = mark(r.periods.get(h), sch.scale, mstyle)
                row.append((v, ("course", ti, ci, f"marks:{h}")) if v else "")
            row.append((mark(r.final, sch.scale, fstyle), ("course", ti, ci, "final")))
            row += [credit(r.attempted), credit(r.earned) or "", (r.quality_points, ("course", ti, ci, "quality_points"))]
            rows.append(row)
        rects, y = p.table(40, y, cols, rows, st)
        natt = len(heads) + 3
        for r, ci, rr in zip(t.results, cis, rects):
            doc.gt.set(("course", ti, ci, "credit"), credit_pair(r), p.n, union(rr[natt], rr[natt + 1]) if r.earned else rr[natt],
                       mode="composite" if r.earned else "typed", note="attempted/earned" if r.earned else "attempted; in progress")
            if r.final is None:
                doc.gt.annotate("in_progress", ("course", ti, ci, "final"), "current-term course, no final mark")
        y += 10
        if t.in_progress:
            p.text(44, y, "Courses in progress - marks to date; no credit awarded yet.", 7.5, font="serif")
        else:
            a = p.text(44, y, f"Term Attempted {credit(t.credits_attempted)}", 7.5, bold=True)
            e = p.text(a[2] + 10, y, f"Earned {credit(t.credits_earned)}", 7.5, bold=True)
            ra = (a[2] - p.width(credit(t.credits_attempted), 7.5, bold=True), a[1], a[2], a[3])
            re_ = (e[2] - p.width(credit(t.credits_earned), 7.5, bold=True), e[1], e[2], e[3])
            doc.gt.set(("term", ti, "credits_total"), f"{credit(t.credits_attempted)}/{credit(t.credits_earned)}", p.n, union(ra, re_),
                       mode="composite", note="attempted/earned")
            qtxt, gtxt = f"{float(t.quality_points):.2f}", gpa(t.gpa, 3)
            q = p.text(e[2] + 10, y, "QP ", 7.5, bold=True)
            p.value(("term", ti, "quality_points_total"), qtxt, q[2], y, 7.5, bold=True)
            g = p.text(q[2] + p.width(qtxt, 7.5, bold=True) + 10, y, "Term GPA ", 7.5, bold=True)
            p.value(("term", ti, "gpa"), gtxt, g[2], y, 7.5, bold=True)
        y += 14

    if y + 120 > BOTTOM:
        p = doc.page()
        y = header(p, True)
    c = s.cumulative
    p.rect((40, y, 380, y + 82), w=0.8)
    p.text(46, y + 12, "CUMULATIVE SUMMARY", 8.5, bold=True)
    p.label_value(("field", "transcript.cumulative_gpa"), "Unweighted GPA", gpa(c["unweighted_gpa"], 4), 46, y + 26, 8)
    p.label_value(("field", "transcript.weighted_gpa"), "Weighted GPA", gpa(c["weighted_gpa"], 4), 200, y + 26, 8)
    p.label_value(("field", "transcript.credits_attempted"), "Credits Attempted", credit(c["credits_attempted"], 2), 46, y + 40, 8)
    p.label_value(("field", "transcript.total_credits"), "Credits Earned", credit(c["credits_earned"], 2), 200, y + 40, 8)
    p.label_value(("field", "transcript.total_quality_points"), "Quality Points", f"{float(c['quality_points']):.2f}", 46, y + 54, 8)
    r1 = p.label_value(("field", "transcript.class_rank"), "Class Rank", str(s.class_rank), 200, y + 54, 8)
    p.text(r1[2] + 4, y + 54, "of", 8)
    p.value(("field", "transcript.class_size"), str(s.class_size), r1[2] + 16, y + 54, 8)
    p.text(46, y + 72, f"Grade scale: {'A 90-100  B 80-89  C 70-79  D 65-69  F below 65' if sch.scale == 'ten_point' else 'A 93-100  B 85-92  C 77-84  D 70-76  F below 70'}", 6.5)
    p.text(400, y + 60, "Registrar", 7)
    p.signature(("field", "transcript.signature_present"), (400, y + 30, 560, y + 56), rng.random() < 0.9, rng)
    p.line(400, y + 56, 560, y + 56, w=0.5)
    p.text(400, y + 70, sch.registrar, 7)
    p.seal(("field", "transcript.official_seal_present") if rng.random() < 0.7 else None, 520, y + 100, 26)
