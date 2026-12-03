"""T2: semester-block transcript on legal paper. Course history is grouped by semester (Fall <year>, Spring
<year+1>) and flows through two page columns; each block lists abbreviated course, letter grade and one credit
column with a credits/GPA footer. Semester letters and credits are derived from the period marks."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

from . import template
from ._common import credit, date, field_value, gpa
from ._transcript_parts import draw_name
from ..records import LETTER_POINTS, LEVEL_BONUS, letter, periods_for, q
from ..render import Col, TableStyle

X0, X1, CW = 30, 315, 267
BOTTOM = 984
TOP0, TOP1 = 112, 54
SUMMARY_H = 76
Q3 = Decimal("0.001")


@dataclass
class Row:
    abbrev: str
    grade: str
    credit: str | None  # earned for the semester; None while in progress
    attempted: Decimal
    period: str | None = None  # in-progress period the grade is "to date" for
    bonus: Decimal = Decimal(0)  # weighted-GPA bonus for the course level


@dataclass
class Block:
    title: str
    school_year: str
    rows: list[Row]
    in_progress: bool
    credits: str | None = None
    gpa: str | None = None


def semester_blocks(s) -> list[Block]:
    sch = s.school
    heads = periods_for(sch.period_scheme)
    half = max(1, len(heads) // 2)
    halves = (("Fall", heads[:half], 0), ("Spring", heads[half:], 1))
    blocks = []
    for t in s.terms:
        y0 = int(t.school_year[:4])
        for name, hs, off in halves:
            if t.in_progress and off:
                continue
            rows = []
            for r in t.results:
                if t.in_progress:
                    per = next(iter(r.periods))
                    rows.append(Row(r.course.abbrev, letter(r.periods[per], sch.scale), None, Decimal(r.attempted), per))
                    continue
                marks = [r.periods[h] for h in hs if h in r.periods]
                if not marks:
                    continue
                att = Decimal(r.attempted)
                if any(h in r.periods for h in heads[half:]):
                    att /= 2
                ltr = letter(math.floor(sum(marks) / len(marks) + 0.5), sch.scale)
                rows.append(Row(r.course.abbrev, ltr, f"{att if ltr != 'F' else Decimal(0):.1f}", att,
                                bonus=LEVEL_BONUS[r.course.level] if ltr != "F" else Decimal(0)))
            if not rows:
                continue
            b = Block(f"{name} {y0 + off}", t.school_year, rows, t.in_progress)
            if not t.in_progress:
                b.credits = f"{sum(Decimal(r.credit) for r in rows):.1f}"
                att = sum(r.attempted for r in rows)
                b.gpa = f"{q(sum(LETTER_POINTS[r.grade] * r.attempted for r in rows) / att, Q3):.3f}"
            blocks.append(b)
    return blocks


def cumulative(blocks: list[Block]) -> tuple[str, str, str]:
    """Unweighted GPA, weighted GPA and credits earned from the printed semester rows, so the page agrees with itself."""
    rows = [r for b in blocks if not b.in_progress for r in b.rows]
    att = sum(r.attempted for r in rows)
    pts = sum(LETTER_POINTS[r.grade] * r.attempted for r in rows)
    wpts = pts + sum(r.bonus * r.attempted for r in rows)
    return f"{q(pts / att, Q3):.3f}", f"{q(wpts / att, Q3):.3f}", f"{sum(Decimal(r.credit) for r in rows):.2f}"


def place(heights: list[float], max_page: float, max_first: float) -> list[tuple[int, float]]:
    """(slot, y) per block; slot = 2 * page + column. Prefers balanced columns on page 1 when everything fits."""
    def greedy(limit0: float, limit1: float):
        out, slot, y = [], 0, TOP0
        for h in heights:
            top, limit = (TOP0, limit0) if slot < 2 else (TOP1, limit1)
            if y + h > top + limit:
                slot += 1
                y = TOP0 if slot < 2 else TOP1
                limit = limit0 if slot < 2 else limit1
            out.append((slot, y))
            y += h
        return out

    lim = max(heights)
    while lim < max_first:
        out = greedy(lim, lim)
        if out[-1][0] < 2:
            return out
        lim += 4
    return greedy(max_first, max_page)


@template(id="T2-semester-columns", family="transcript", version="1.0", title="Semester-block two-column transcript",
          page_size="legal", landscape=False,
          description="Portrait legal; compact header and student strip; course history grouped by semester "
                      "(Fall/Spring blocks, abbreviated course, letter grade, single credit column, semester "
                      "credits and GPA footer) flowing in two page columns with light rules; cumulative summary "
                      "spanning both columns; signature line.",
          inspiration="Generic compact semester-by-semester transcripts printed on legal paper.")
def render(doc, s, rng):
    sch, c = s.school, s.cumulative
    font = rng.choice(["sans", "serif"])
    size = rng.choice([6.5, 7, 7.5])
    row_h = size + rng.choice([2.5, 3, 3.5])
    title_fill = rng.choice([0.88, 0.93, None])
    st = TableStyle(font=font, size=size, row_h=row_h, pad=2.5, borders="horizontal", header_fill=title_fill,
                    line_w=rng.choice([0.4, 0.5]))
    cols = [Col("Course", 175), Col("Grade", 42, "center"), Col("Credit", CW - 217, "right")]
    blocks = semester_blocks(s)
    title_h, foot_h, gap = row_h + 3, row_h + 3, 9
    heights = [title_h + row_h * (len(b.rows) + 1) + foot_h + gap for b in blocks]
    slots = place(heights, BOTTOM - TOP1, BOTTOM - SUMMARY_H - 14 - TOP0)

    def header(p, first: bool):
        if not first:
            p.text(30, 40, f"{sch.name} - {s.last}, {s.first} - continued", 8, font=font, bold=True)
            return
        y = 44
        p.value(("field", "transcript.school_name"), sch.name, 30, y, size=13, font=font, bold=True)
        p.text(582, y, rng.choice(["SEMESTER ACADEMIC RECORD", "TRANSCRIPT OF CREDITS"]), 8.5, font=font, bold=True,
               align="right")
        r = p.value(("field", "transcript.school_address"), f"{sch.street}, {sch.city}, {sch.state} {sch.zip}",
                    30, y + 12, size=7.5, font=font)
        r = p.label_value(("field", "transcript.school_phone"), "Phone", sch.phone, r[2] + 16, y + 12, 7.5, font=font)
        p.label_value(("field", "transcript.school_code"), "School Code", sch.code, r[2] + 16, y + 12, 7.5, font=font)
        p.line(30, y + 19, 582, y + 19, w=0.8)
        p.rect((30, 70, 582, 100), w=0.5, fill=(0.96,) * 3 if title_fill else None)
        y1, y2 = 82, 94
        p.text(36, y1, "Student", 8, font=font, bold=True)
        draw_name(p, s, 76, y1, 8, font, "last_first")
        p.label_value(("field", "student.student_id"), "Student No.", s.student_number, 250, y1, 8, font=font)
        dob, red = field_value(s, "student.date_of_birth", date(s.dob, "mdy"))
        p.label_value(("field", "student.date_of_birth"), "DOB", dob, 420, y1, 8, font=font, redact=red)
        p.label_value(("field", "transcript.student_grade_level"), "Grade", str(s.grade_level), 36, y2, 8, font=font)
        p.label_value(("field", "transcript.graduation_date"), "Expected Graduation",
                      date(f"{s.grad_year}-05", rng.choice(["my", "month_year"])), 250, y2, 8, font=font)

    p = doc.page()
    header(p, True)
    bottoms: dict[int, float] = {}
    for b, h, (slot, y) in zip(blocks, heights, slots):
        while len(doc.pages) <= slot // 2:
            p = doc.page()
            header(p, False)
        p = doc.pages[slot // 2]
        x = X0 if slot % 2 == 0 else X1
        ti = doc.gt.new_term(b.school_year)
        if title_fill is not None:
            p.rect((x, y, x + CW, y + title_h), w=0, fill=(title_fill - 0.06,) * 3)
        lr = p.text(x + 3, y + title_h - 4, b.title, size + 1.5, font=font, bold=True)
        doc.gt.set(("term", ti, "label"), b.title, p.n, lr)
        rows = []
        for r in b.rows:
            ci = doc.gt.new_course(ti)
            if b.in_progress:
                doc.gt.annotate("in_progress", ("course", ti, ci, "final"), "grade shown is the period mark to date")
                grade = (r.grade, ("course", ti, ci, f"marks:{r.period}"))
            else:
                grade = (r.grade, ("course", ti, ci, "final"))
            rows.append([(r.abbrev, ("course", ti, ci, "name")), grade, (r.credit, ("course", ti, ci, "credit"))])
        _, yb = p.table(x, y + title_h, cols, rows, st)
        yf = yb + foot_h - 4
        if b.in_progress:
            p.text(x + 3, yf, "In progress", size, font=font, bold=True)
        else:
            p.label_value(("term", ti, "credits_total"), "Semester Credits", b.credits, x + 3, yf, size, font=font)
            p.label_value(("term", ti, "gpa"), "Semester GPA", b.gpa, x + 150, yf, size, font=font)
        bottoms[slot // 2] = max(bottoms.get(slot // 2, 0), y + h)

    last = len(doc.pages) - 1
    y = bottoms.get(last, TOP1) + 6
    if y + SUMMARY_H > BOTTOM:
        p = doc.page()
        header(p, False)
        y = TOP1 + 10
    p = doc.pages[-1]
    p.rect((30, y, 582, y + SUMMARY_H - 6), w=0.7)
    p.text(36, y + 11, "CUMULATIVE SUMMARY", 8.5, font=font, bold=True)
    ugpa, wgpa, earned = cumulative(blocks)
    p.label_value(("field", "transcript.cumulative_gpa"), "Cumulative GPA (unweighted)", ugpa, 36, y + 27, 8, font=font)
    p.label_value(("field", "transcript.weighted_gpa"), "Weighted GPA", wgpa, 210, y + 27, 8, font=font)
    p.label_value(("field", "transcript.total_credits"), "Total Credits Earned", earned, 36,
                  y + 42, 8, font=font)
    rx = p.text(210, y + 42, "Rank ", 8, font=font, bold=True)[2]
    r = p.value(("field", "transcript.class_rank"), str(s.class_rank), rx, y + 42, 8, font=font)
    r = p.text(r[2], y + 42, "/", 8, font=font)
    p.value(("field", "transcript.class_size"), str(s.class_size), r[2], y + 42, 8, font=font)
    p.signature(("field", "transcript.signature_present"), (390, y + 22, 574, y + 48), rng.random() < 0.9, rng)
    p.line(390, y + 50, 574, y + 50, w=0.5)
    p.text(390, y + 59, f"{rng.choice(['Principal', 'Registrar'])}:  {sch.registrar}", 6.5, font=font)
