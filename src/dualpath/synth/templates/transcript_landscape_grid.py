"""T3: landscape cumulative-record transcript. A header band and student strip, an optional Grade 8 strip, four
side-by-side bordered year panels (Grades 9-12, each with a Credits / GPA totals row), and a cumulative strip with
seal and signature. Numeric marks only; one credit-earned column; the in-progress panel adds a period-mark column."""

from __future__ import annotations

from . import template
from ._common import credit, date, field_value, gpa, mark, school_year
from ._transcript_parts import draw_name
from ..render import Col, TableStyle

X0, TOTAL_W, GAP = 30, 732, 8
PW = (TOTAL_W - 3 * GAP) / 4
BOTTOM = 590
HEAD_H, CUM_H = 13, 86


@template(id="T3-landscape-grid", family="transcript", version="1.0", title="Landscape cumulative grid record",
          page_size="letter", landscape=True,
          description="Landscape letter; header band and student strip; optional Grade 8 strip; four bordered year "
                      "panels (Grade 9-12) with course, numeric final and credit earned plus Credits/GPA totals; "
                      "in-progress panel shows the period mark; cumulative strip with diploma pathway, seal and "
                      "signature.",
          inspiration="Generic cumulative-record cards that show four high-school years side by side.")
def render(doc, s, rng):
    sch, c = s.school, s.cumulative
    font = rng.choice(["sans", "serif"])
    base = rng.choice([7, 7.5, 8])
    band_fill = rng.choice([0.88, 0.93])
    dashes = rng.random() < 0.5
    gp = rng.choice([3, 4])
    by_grade = {t.grade_level: t for t in s.terms}
    prior = by_grade.get(8)
    panels = [by_grade.get(g) for g in (9, 10, 11, 12)]

    p = doc.page()
    p.rect((X0, 30, X0 + TOTAL_W, 66), w=0.8, fill=(band_fill,) * 3)
    p.value(("field", "transcript.school_name"), sch.name, X0 + 8, 48, size=14, font=font, bold=True)
    p.text(X0 + TOTAL_W - 8, 48, "CUMULATIVE RECORD", 9, font=font, bold=True, align="right")
    r = p.value(("field", "transcript.school_address"), f"{sch.street}, {sch.city}, {sch.state} {sch.zip}",
                X0 + 8, 60, size=7.5, font=font)
    r = p.label_value(("field", "transcript.school_phone"), "Phone", sch.phone, r[2] + 16, 60, 7.5, font=font)
    p.label_value(("field", "transcript.school_code"), "Code", sch.code, r[2] + 16, 60, 7.5, font=font)

    p.rect((X0, 66, X0 + TOTAL_W, 88), w=0.8)
    y = 80
    p.text(X0 + 8, y, "Student", 8, font=font, bold=True)
    x = draw_name(p, s, X0 + 52, y, 8.5, font, rng.choice(["last_first", "first_last"]), bold=True)
    r = p.label_value(("field", "student.student_id"), "Student No.", s.student_number, max(x + 24, 250), y, 8, font=font)
    dob, red = field_value(s, "student.date_of_birth", date(s.dob, "mdy"))
    r = p.label_value(("field", "student.date_of_birth"), "DOB", dob, r[2] + 24, y, 8, font=font, redact=red)
    r = p.label_value(("field", "transcript.student_grade_level"), "Grade", str(s.grade_level), r[2] + 24, y, 8, font=font)
    p.label_value(("field", "transcript.graduation_date"), "Grad Date", date(f"{s.grad_year}-05", "month_year"),
                  r[2] + 24, y, 8, font=font)

    # row sizing: panels share one height; shrink rows (not below 6 pt text) when a panel is long
    top = 98 + (HEAD_H + (len(prior.results) + 2) * (base + 6) + 10 if prior else 0)
    rows_max = max([len(t.results) for t in panels if t] + [6])
    fit = (BOTTOM - CUM_H - 16 - top - HEAD_H) / (rows_max + 2)
    row_h = min(base + rng.choice([4, 5, 6]), fit)
    size = max(6, min(base, row_h - 3.5))
    st = TableStyle(font=font, size=size, row_h=row_h, pad=2, borders="grid", header_fill=band_fill, line_w=0.5)
    top = 98 + (HEAD_H + (len(prior.results) + 2) * row_h + 10 if prior else 0)

    def heading(x, y, t, prefix):
        ti = doc.gt.new_term(t.school_year)
        txt = f"{prefix}  {school_year(t.school_year, 'short')}"
        p.rect((x, y, x + PW, y + HEAD_H), w=0.6, fill=(band_fill - 0.05,) * 3)
        lr = p.text(x + 3, y + HEAD_H - 3.5, txt, 7.5, font=font, bold=True)
        doc.gt.set(("term", ti, "label"), txt, p.n, lr)
        g0 = x + 3 + p.width(prefix[: prefix.index("Grade ") + 6], 7.5, font, True)
        g1 = g0 + p.width(str(t.grade_level), 7.5, font, True)
        doc.gt.set(("term", ti, "grade_level"), str(t.grade_level), p.n, (g0, lr[1], g1, lr[3]))
        return ti

    def grid(x, y, t, ti, nrows):
        live = t.in_progress
        per = next(iter(t.results[0].periods)) if live else None
        cols = [Col("Course", PW - (76 if live else 52)), Col("Final", 24, "center"), Col("Credit", 28, "right")]
        if live:
            cols.append(Col(per, 24, "center"))
        rows = []
        for r in t.results:
            ci = doc.gt.new_course(ti)
            name = r.course.name
            while p.width(name, size, font) > cols[0].width - 2 * st.pad:
                name = name[:-1].rstrip()
            row = [(name, ("course", ti, ci, "name")),
                   (mark(r.final, sch.scale, "num"), ("course", ti, ci, "final")),
                   (credit(r.earned), ("course", ti, ci, "credit"))]
            if live:
                row.append((mark(r.periods[per], sch.scale, "num"), ("course", ti, ci, f"marks:{per}")))
            rows.append(row)
        rows += [[""] * len(cols)] * (nrows - len(rows))
        _, yb = p.table(x, y, cols, rows, st)
        p.rect((x, yb, x + PW, yb + row_h), w=0.5)
        yt = yb + row_h - 3.5
        if live:
            p.text(x + 3, yt, "In progress", size, font=font, bold=True)
        else:
            p.label_value(("term", ti, "credits_total"), "Credits", credit(t.credits_earned), x + 3, yt, size, font=font)
            p.label_value(("term", ti, "gpa"), "GPA", gpa(t.gpa, gp), x + PW / 2, yt, size, font=font)
        return yb + row_h

    if prior:
        ti = heading(X0, 98, prior, "Prior / Grade 8 (HS credit)")
        grid(X0, 98 + HEAD_H, prior, ti, len(prior.results))
    ytop = top
    yend = ytop
    for k, (g, t) in enumerate(zip((9, 10, 11, 12), panels)):
        x = X0 + k * (PW + GAP)
        if t is None:
            p.rect((x, ytop, x + PW, ytop + HEAD_H), w=0.6, fill=(band_fill - 0.05,) * 3)
            p.text(x + 3, ytop + HEAD_H - 3.5, f"Grade {g}", 7.5, font=font, bold=True)
            cols = [Col("Course", PW - 52), Col("Final", 24, "center"), Col("Credit", 28, "right")]
            rows = [["-"] * 3 if dashes else [""] * 3 for _ in range(rows_max)]
            _, yb = p.table(x, ytop + HEAD_H, cols, rows, st)
            p.rect((x, yb, x + PW, yb + row_h), w=0.5)
            if dashes:
                p.text(x + 3, yb + row_h - 3.5, "Credits  -", size, font=font, bold=True)
                p.text(x + PW / 2, yb + row_h - 3.5, "GPA  -", size, font=font, bold=True)
            yend = max(yend, yb + row_h)
        else:
            ti = heading(x, ytop, t, f"Grade {g}")
            yend = max(yend, grid(x, ytop + HEAD_H, t, ti, rows_max))

    y = yend + 14
    p.rect((X0, y, X0 + TOTAL_W, y + CUM_H), w=0.8)
    p.text(X0 + 8, y + 12, "CUMULATIVE", 8.5, font=font, bold=True)
    p.label_value(("field", "transcript.cumulative_gpa"), "Cumulative GPA (unweighted)", gpa(c["unweighted_gpa"], 4),
                  X0 + 8, y + 27, 8, font=font)
    p.label_value(("field", "transcript.total_credits"), "Total Credits Earned", credit(c["credits_earned"], 2),
                  X0 + 200, y + 27, 8, font=font)
    p.label_value(("field", "transcript.total_quality_points"), "Quality Points", f"{float(c['quality_points']):.2f}",
                  X0 + 370, y + 27, 8, font=font)
    rx = p.text(X0 + 8, y + 45, "Class Rank ", 8, font=font, bold=True)[2]
    r = p.value(("field", "transcript.class_rank"), str(s.class_rank), rx, y + 45, 8, font=font)
    r = p.text(r[2] + 1, y + 45, " / ", 8, font=font)
    p.value(("field", "transcript.class_size"), str(s.class_size), r[2], y + 45, 8, font=font)
    p.label_value(("field", "transcript.diploma_pathway"), "Diploma Pathway", "Traditional Diploma (Synthetic)",
                  X0 + 200, y + 45, 8, font=font)
    p.signature(("field", "transcript.signature_present"), (X0 + 200, y + 56, X0 + 420, y + 76), rng.random() < 0.9, rng)
    p.line(X0 + 200, y + 77, X0 + 420, y + 77, w=0.5)
    p.text(X0 + 430, y + 77, f"Registrar: {sch.registrar}", 6.5, font=font)
    p.seal(("field", "transcript.official_seal_present"), X0 + TOTAL_W - 40, y + CUM_H / 2, 27)
