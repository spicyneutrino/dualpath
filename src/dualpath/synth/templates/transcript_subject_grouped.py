"""T5: transcript grouped by subject area instead of by year. A summary panel (weighted and unweighted GPA, total
credits, class rank) sits above the course sections; each section is a shaded heading plus a table (course, year,
grade, period marks as letters, final "90/A", earned credit) with a credit subtotal row. Sections flow across
pages with a repeated column header; a footer block has the grading scale, signature and seal."""

from __future__ import annotations

from . import template
from ._common import credit, date, field_value, gpa, mark, periods_for, school_year
from ..render import Col, TableStyle

LEFT, RIGHT, BOTTOM, FOOT_BOTTOM = 40, 572, 742, 766
SECTIONS = [("English Language Arts", {"ELA"}), ("Mathematics", {"MATH"}), ("Science", {"SCI"}),
            ("Social Studies", {"SS"}), ("World Languages", {"WL"}), ("Career & Technical", {"CTE", "TECH"}),
            ("Fine Arts", {"ART"}), ("Health & PE", {"PE", "HLTH"}), ("Electives", {"ELEC"})]
TINTS = [(0.80, 0.85, 0.92), (0.84, 0.90, 0.84), (0.91, 0.87, 0.80), (0.86, 0.86, 0.86)]
SCALES = {"ten_point": "A 90-100   B 80-89   C 70-79   D 65-69   F below 65",
          "seven_point": "A 93-100   B 85-92   C 77-84   D 70-76   F below 70"}


@template(id="T5-subject-grouped", family="transcript", version="1.0", title="Subject-grouped transcript",
          description="Portrait letter; summary panel (weighted/unweighted GPA, credits, class rank) before the "
                      "course sections; courses grouped by subject area with a shaded heading, year/grade columns, "
                      "period letter marks, final as number/letter, single earned-credit column and subject credit "
                      "subtotals; sections flow across pages; grading scale, signature and seal at the end.",
          inspiration="Generic layout of subject-area degree-audit style transcripts.")
def render(doc, s, rng):
    sch, c = s.school, s.cumulative
    font = rng.choice(["sans", "serif"])
    heads = periods_for(sch.period_scheme)
    places = rng.choice([1, 2])
    st = TableStyle(font=font, size=rng.choice([7.5, 8]), row_h=rng.choice([12, 13, 14]),
                    borders=rng.choice(["grid", "horizontal"]), header_fill=rng.choice([0.85, 0.92]),
                    zebra=rng.choice([None, 0.96]))
    tint = rng.choice(TINTS)
    head_h = 16
    rest = [Col("Year", 46, "center"), Col("Gr", 26, "center")] + [Col(h, 26, "center") for h in heads] + \
           [Col("Final", 50, "center"), Col("Credit", 42, "right")]
    cols = [Col("Course", RIGHT - LEFT - sum(x.width for x in rest))] + rest

    def cont_header(p) -> float:
        p.text(LEFT, 44, sch.name, 9, font, bold=True)
        p.text(RIGHT, 44, f"{s.last}, {s.first} {s.middle}.  ID {s.student_number}  Page {p.n}", 8, font, align="right")
        p.line(LEFT, 50, RIGHT, 50, w=0.6)
        return 64

    def first_header(p) -> float:
        def lv(loc, label, v, x, y, **k):
            return p.label_value(loc, label, v, x, y, size=8, font=font, **k)
        p.value(("field", "transcript.school_name"), sch.name, LEFT, 44, size=15, font=font, bold=True)
        p.value(("field", "transcript.school_address"), f"{sch.street}, {sch.city}, {sch.state} {sch.zip}", LEFT, 57, 8, font)
        lv(("field", "transcript.school_phone"), "Phone", sch.phone, 330, 57)
        lv(("field", "transcript.school_code"), "School Code", sch.code, 460, 57)
        p.text(306, 77, "ACADEMIC RECORD BY SUBJECT AREA", 10.5, font, bold=True, align="center")
        y = 94
        p.rect((LEFT, y - 10, RIGHT, y + 34), w=0.6)
        lv(("field", "student.last_name"), "Last Name", s.last, 46, y)
        lv(("field", "student.first_name"), "First", s.first, 230, y)
        lv(("field", "student.student_id"), "Student ID", s.student_number, 420, y)
        v, red = field_value(s, "student.date_of_birth", date(s.dob, "mdy"))
        lv(("field", "student.date_of_birth"), "Birth Date", v, 46, y + 13, redact=red)
        lv(("field", "transcript.student_grade_level"), "Grade", str(s.grade_level), 230, y + 13)
        lv(("field", "transcript.graduation_date"), "Anticipated Graduation", f"05/{s.grad_year}", 330, y + 13)
        red = "student.street_address" in s.scenario.redacted
        lv(("field", "student.street_address"), "Address", s.street, 46, y + 26, redact=red)
        lv(("field", "student.city"), "City", s.city, 260, y + 26)
        lv(("field", "student.state"), "State", s.state, 400, y + 26)
        lv(("field", "student.zip"), "ZIP", s.zip, 470, y + 26)
        # summary panel
        top, h = y + 46, 56
        p.rect((LEFT, top, RIGHT, top + h), w=0.8, fill=(0.95, 0.95, 0.95))
        cw = (RIGHT - LEFT) / 4
        for k in range(1, 4):
            p.line(LEFT + k * cw, top + 6, LEFT + k * cw, top + h - 6, w=0.5, color=(0.5, 0.5, 0.5))
        for k, (cap, loc, v) in enumerate([
                ("WEIGHTED GPA", "transcript.weighted_gpa", gpa(c["weighted_gpa"], 4)),
                ("UNWEIGHTED GPA", "transcript.cumulative_gpa", gpa(c["unweighted_gpa"], 4)),
                ("TOTAL CREDITS EARNED", "transcript.total_credits", f"{float(c['credits_earned']):.2f}")]):
            cx = LEFT + cw * (k + 0.5)
            p.text(cx, top + 15, cap, 7, font, bold=True, color=(0.3, 0.3, 0.3), align="center")
            p.value(("field", loc), v, cx, top + 40, size=18, font=font, bold=True, align="center")
        rx = LEFT + cw * 3 + 10
        lr = p.text(rx, top + 34, "Class Rank:", 9.5, font, bold=True)
        r1 = p.value(("field", "transcript.class_rank"), str(s.class_rank), lr[2] + 4, top + 34, size=9.5, font=font)
        r2 = p.text(r1[2] + 4, top + 34, "of", 9.5, font)
        p.value(("field", "transcript.class_size"), str(s.class_size), r2[2] + 4, top + 34, size=9.5, font=font)
        return top + h + 16

    p = doc.page()
    y = first_header(p)
    ti_by_year = {t.school_year: doc.gt.new_term(t.school_year) for t in s.terms}
    for title, subjects in SECTIONS:
        items = [(t, r) for t in s.terms for r in t.results if r.course.subject in subjects]
        items.sort(key=lambda tr: (tr[0].school_year, tr[1].course.name))
        done, k0 = 0.0, 0
        while k0 < len(items):
            left = len(items) - k0
            fit = int((BOTTOM - y - head_h - st.row_h) // st.row_h)
            if left + 1 <= fit:
                take = left
            else:
                take = fit if fit < left else left - 1
            if take < min(2, left):
                p = doc.page()
                y = cont_header(p)
                continue
            p.rect((LEFT, y, RIGHT, y + head_h), w=0, fill=tint)
            p.text(LEFT + 5, y + head_h - 4.5, title + (" (continued)" if k0 else ""), st.size + 1.5, font, bold=True)
            y += head_h
            rows = []
            for t, r in items[k0:k0 + take]:
                ti = ti_by_year[t.school_year]
                ci = doc.gt.new_course(ti)
                row = [(r.course.name, ("course", ti, ci, "name")), school_year(t.school_year, "short"),
                       str(t.grade_level)]
                for h in heads:
                    v = mark(r.periods.get(h), sch.scale, "letter")
                    row.append((v, ("course", ti, ci, f"marks:{h}")) if v else "")
                row.append((mark(r.final, sch.scale, "both"), ("course", ti, ci, "final")))
                row.append((credit(r.earned, places), ("course", ti, ci, "credit")))
                if r.final is None:
                    doc.gt.annotate("in_progress", ("course", ti, ci, "final"), "current-term course, no final mark")
                rows.append(row)
                done += float(r.earned or 0)
            _, y = p.table(LEFT, y, cols, rows, st)
            k0 += take
            if k0 >= len(items):
                p.line(LEFT, y, RIGHT, y, w=0.8)
                p.text(LEFT + st.pad + 2, y + st.row_h - st.pad - 1.5, f"{title} - credits earned", st.size, font, bold=True)
                p.text(RIGHT - st.pad, y + st.row_h - st.pad - 1.5, f"{done:.{places}f}", st.size, font, bold=True, align="right")
                y += st.row_h
            y += 12
    if y + 110 > FOOT_BOTTOM:
        p = doc.page()
        y = cont_header(p)
    p.text(LEFT, y + 8, "Grading scale", 8, font, bold=True)
    p.text(LEFT + 70, y + 8, SCALES[sch.scale], 8, font)
    p.text(LEFT, y + 20, "Quality points: A = 4, B = 3, C = 2, D = 1, F = 0. Honors courses add 0.5 and AP or dual credit courses "
                         "add 1.0 to weighted GPA.", 7, font)
    p.text(LEFT, y + 31, "Blank credit and final entries denote courses in progress.", 7, font)
    sy = y + 76
    p.signature(("field", "transcript.signature_present"), (LEFT, sy - 24, LEFT + 190, sy - 2), rng.random() < 0.9, rng)
    p.line(LEFT, sy, LEFT + 190, sy, w=0.5)
    p.text(LEFT, sy + 10, f"Registrar: {sch.registrar}", 7.5, font)
    p.seal(("field", "transcript.official_seal_present"), 500, sy - 6, 28)
