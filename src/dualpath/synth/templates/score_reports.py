"""R1-R3: generic, clearly synthetic test score reports (ACT-style student report, ACT score history roster,
ACCUPLACER-style individual score report). No logos, trademarks or real explanatory text."""

from __future__ import annotations

from . import template
from ._common import date
from ..records import act_percentile
from ..render import Col, TableStyle

ACCENTS = [(0.2, 0.35, 0.65), (0.15, 0.5, 0.45), (0.55, 0.25, 0.35), (0.35, 0.35, 0.4)]
ACT_ROWS = [("english", "English"), ("math", "Mathematics"), ("reading", "Reading"), ("science", "Science")]


def _lv(p, x, y, label, text, size=9):
    lr = p.text(x, y, label, size, bold=True)
    p.text(lr[2] + 6, y, text, size)


def _identity(p, s, y, x2=250, size=9):
    """Last/first name, DOB, high school as recorded values. Returns nothing; uses rows y and y+16."""
    p.label_value(("field", "student.last_name"), "Last Name", s.last, 46, y, size)
    p.label_value(("field", "student.first_name"), "First Name", s.first, x2, y, size)
    red = "student.date_of_birth" in s.scenario.redacted
    p.label_value(("field", "student.date_of_birth"), "Date of Birth", date(s.dob, "mdy"), 46, y + 16, size, redact=red)
    p.label_value(("field", "application.high_school_name"), "High School", s.school.name, x2, y + 16, size)


def _acts(s):
    return [t for t in s.tests if t.test == "ACT"]


@template(id="R1-act-student-report", family="act_report", version="1.0", title="ACT-style student score report",
          description="Portrait letter; student header; per-subject score table with vector bars, +/-2 ranges and "
                      "per-subject rank; highlighted composite; composite-rule note; most recent attempt only.",
          inspiration="Generic layout of standardized-test student score reports.")
def render_r1(doc, s, rng):
    p = doc.page()
    accent = rng.choice(ACCENTS)
    p.text(306, 56, "Student Score Report - SYNTHETIC SAMPLE", 16, bold=True, align="center", color=accent)
    p.text(306, 71, "College-readiness test results (fictional report)", 9, align="center")
    p.rect((40, 82, 572, 154), w=0.7)
    _identity(p, s, 100)
    acts = _acts(s)
    if not acts:
        _lv(p, 46, 132, "Test Date", "--")
        p.rect((40, 190, 572, 260), w=0.7)
        p.text(306, 230, "No ACT scores on file", 14, bold=True, align="center")
        p.text(306, 246, "No test results were found for this student.", 8.5, align="center")
        return
    a = acts[-1]
    _lv(p, 46, 132, "Test Date", date(a.date, "month_year"))
    ti = doc.gt.new_test("ACT", date(a.date, "my"))
    p.label_value(("test", ti, "location"), "Test Location", a.location, 250, 132, 9)
    sc = a.scores
    comp = sc["composite"]
    rows, kinds = [], []
    for key, name in ACT_ROWS:
        v = sc.get(key)
        rank = str(act_percentile(v)) if v is not None else "--"
        rng_txt = f"{max(1, v - 2)}-{min(36, v + 2)}" if v is not None else "--"
        rows.append([name, (str(v), ("test", ti, f"score:{key}")) if v is not None else "--", "", rng_txt, rank])
        kinds.append(v)
    pct = a.percentile if a.percentile is not None else act_percentile(comp)
    rows.append(["Composite", (str(comp), ("test", ti, "score:composite")), "", f"{max(1, comp - 2)}-{min(36, comp + 2)}",
                 (str(pct), ("test", ti, "score:percentile"))])
    kinds.append(comp)
    w = sc.get("writing")
    if w is not None:
        rows.append(["Writing (2-12)", (str(w), ("test", ti, "score:writing")), "", "--", "--"])
        kinds.append(w * 3)
    cols = [Col("Subject", 118), Col("Score (1-36)", 74, "center"), Col("Score graph", 170), Col("Ranges", 84, "center"),
            Col("U.S. Rank", 86, "center")]
    row_h = rng.choice([22, 24, 26])
    st = TableStyle(font="sans", size=10, row_h=row_h, header_fill=0.86, borders="grid")
    y0 = 184
    ci = 4
    p.rect((40, y0 + row_h * (1 + ci), 572, y0 + row_h * (2 + ci)), w=0, fill=(1, 0.95, 0.72))
    _, bottom = p.table(40, y0, cols, rows, st)
    x0 = 40 + cols[0].width + cols[1].width
    for k, v in enumerate(kinds):
        if v is None:
            continue
        ya = y0 + row_h * (1 + k)
        bw = (cols[2].width - 10) * min(36, v) / 36
        p.rect((x0 + 5, ya + row_h / 2 - 5, x0 + 5 + bw, ya + row_h / 2 + 5), w=0, fill=accent)
    p.text(40, bottom + 16, "Composite = average of English, Mathematics and Reading" +
           (" and Science" if a.composite_rule == "4-subject" else ""), 9, bold=True)
    p.text(40, bottom + 29, "Ranges show the score plus or minus two points. U.S. Rank is the percent of a "
           "fictional national sample scoring at or below the score.", 7.5)
    y = bottom + 56
    p.text(40, y, "Understanding your scores", 11, bold=True, color=accent)
    p.wrap((40, y + 6, 572, y + 110),
           "Each section score is reported on a scale from 1 to 36. The composite combines the section scores "
           "named above. A narrow band around a score reminds you that a single test day is only one measure of "
           "what you know, and scores can move a few points between attempts. This report is a fictional sample "
           "created for software testing and carries no meaning for admissions or placement.", 9, "serif")
    p.rect((40, y + 118, 572, y + 168), w=0.5)
    p.text(46, y + 134, "Counselor notes", 8.5, bold=True)
    for k in range(2):
        p.line(46, y + 150 + k * 12, 566, y + 150 + k * 12, w=0.3, color=(0.6, 0.6, 0.6))


@template(id="R2-act-score-history", family="act_report", version="1.0", title="ACT-style score history roster",
          landscape=True, description="Landscape letter; roster table with one row per attempt (date, location, five "
          "section columns, writing, percentile at far right) and a highest-score-by-subject summary box.",
          inspiration="Generic school-side roster of student test attempts.")
def render_r2(doc, s, rng):
    p = doc.page()
    accent = rng.choice(ACCENTS)
    p.text(396, 56, "Student Score History - SYNTHETIC SAMPLE", 16, bold=True, align="center", color=accent)
    p.text(396, 71, "All test attempts on file (fictional roster)", 9, align="center")
    p.rect((30, 82, 762, 126), w=0.7)
    _identity(p, s, 99, x2=300)
    acts = _acts(s)
    if not acts:
        p.rect((30, 150, 762, 220), w=0.7)
        p.text(396, 190, "No ACT scores on file", 14, bold=True, align="center")
        return
    rows = []
    for a in acts:
        ti = doc.gt.new_test("ACT", date(a.date, "my"))
        sc = a.scores
        cell = lambda k: (str(sc[k]), ("test", ti, f"score:{k}")) if k in sc else "--"  # noqa: E731
        rows.append([date(a.date, "my"), (a.location, ("test", ti, "location")), cell("english"), cell("math"),
                     cell("reading"), cell("science"), cell("composite"), cell("writing"),
                     (str(a.percentile), ("test", ti, "score:percentile")) if a.percentile is not None else "--"])
    cols = [Col("Test Date", 66), Col("Location", 190), Col("English", 62, "center"), Col("Math", 62, "center"),
            Col("Reading", 64, "center"), Col("Science", 64, "center"), Col("Composite", 74, "center"),
            Col("Writing", 62, "center"), Col("Pctl", 56, "center")]
    st = TableStyle(font=rng.choice(["sans", "serif"]), size=9.5, row_h=rng.choice([20, 22]), header_fill=0.86,
                    zebra=rng.choice([None, 0.95]))
    _, bottom = p.table(30, 144, cols, rows, st)
    p.text(30, bottom + 14, "Pctl = percent of a fictional national sample scoring at or below the composite.", 7.5)
    y = bottom + 40
    p.rect((30, y, 462, y + 86), w=0.8)
    p.text(40, y + 15, "Highest score by subject", 10, bold=True, color=accent)
    cx = 40
    for key, name in [("english", "English"), ("math", "Math"), ("reading", "Reading"), ("science", "Science"),
                      ("composite", "Composite"), ("writing", "Writing")]:
        vals = [a.scores[key] for a in acts if key in a.scores]
        p.rect((cx, y + 26, cx + 62, y + 76), w=0.5, fill=(0.95, 0.95, 0.95))
        p.text(cx + 31, y + 40, name, 8, bold=True, align="center")
        p.text(cx + 31, y + 66, str(max(vals)) if vals else "--", 16, bold=True, align="center")
        cx += 69
    p.text(480, y + 15, "Attempts on file: %d" % len(acts), 9, bold=True)
    p.wrap((480, y + 22, 762, y + 86), "Highest scores are taken separately for each subject across all attempts "
           "and may come from different test dates.", 8.5, "serif")


@template(id="R3-accuplacer-isr", family="accuplacer_report", version="1.0", title="Placement test individual score report",
          description="Portrait letter; student block, session block, one panel per test taken with the full test "
                      "name, large scaled score and a 200-300 scale marker.",
          inspiration="Generic layout of placement-test individual score reports.")
def render_r3(doc, s, rng):
    p = doc.page()
    accent = rng.choice(ACCENTS)
    p.text(306, 56, "Student Score Report - SYNTHETIC SAMPLE", 16, bold=True, align="center", color=accent)
    p.text(306, 71, "Placement test individual score report (fictional)", 9, align="center")
    p.rect((40, 82, 572, 124), w=0.7)
    p.text(46, 94, "STUDENT", 7.5, bold=True, color=accent)
    p.label_value(("field", "student.last_name"), "Last Name", s.last, 46, 108, 9)
    p.label_value(("field", "student.first_name"), "First Name", s.first, 200, 108, 9)
    p.label_value(("field", "student.student_id"), "Student ID", s.student_number, 380, 108, 9)
    red = "student.date_of_birth" in s.scenario.redacted
    p.label_value(("field", "student.date_of_birth"), "Date of Birth", date(s.dob, "mdy"), 380, 94, 9, redact=red)
    atts = [t for t in s.tests if t.test == "ACCUPLACER"]
    p.rect((40, 132, 572, 164), w=0.7)
    p.text(46, 144, "TEST SESSION", 7.5, bold=True, color=accent)
    if not atts:
        _lv(p, 46, 158, "Test Date", "--")
        p.rect((40, 200, 572, 270), w=0.7)
        p.text(306, 240, "No results on file", 14, bold=True, align="center")
        return
    a = atts[-1]
    ti = doc.gt.new_test("ACCUPLACER", date(a.date, "my"))
    _lv(p, 46, 158, "Test Date", date(a.date, "month_year"))
    p.label_value(("test", ti, "location"), "Location", a.location, 250, 158, 9)
    names = {"reading": "Reading", "writing": "Writing", "arithmetic": "Arithmetic",
             "qas": "Quantitative Reasoning, Algebra, and Statistics", "aaf": "Advanced Algebra and Functions"}
    y = 184
    for key in ["reading", "writing", "arithmetic", "qas", "aaf"]:
        if key not in a.scores:
            continue
        v = a.scores[key]
        p.rect((40, y, 572, y + 84), w=0.7)
        p.rect((40, y, 46, y + 84), w=0, fill=accent)
        p.text(56, y + 20, names[key], 11.5, bold=True)
        p.text(56, y + 34, "Score scale 200-300. Placement decisions are made by your institution.", 8)
        bx0, bx1, by = 56, 400, y + 60
        p.line(bx0, by, bx1, by, w=1.2, color=(0.5, 0.5, 0.5))
        for tick in (200, 250, 300):
            tx = bx0 + (bx1 - bx0) * (tick - 200) / 100
            p.line(tx, by - 4, tx, by + 4, w=0.8)
            p.text(tx, by + 14, str(tick), 7, align="center")
        mx = bx0 + (bx1 - bx0) * (v - 200) / 100
        p.pg.draw_circle((mx, by), 5, color=accent, fill=accent)
        p.value(("test", ti, f"score:{key}"), str(v), 556, y + 52, size=32, bold=True, align="right")
        p.text(556, y + 70, "scaled score", 7.5, align="right")
        y += 96
