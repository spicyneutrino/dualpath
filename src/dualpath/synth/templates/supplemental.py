"""S1-S2: counselor recommendation/certification form and a teacher recommendation letter."""

from __future__ import annotations

from . import template
from ._common import date, field_value, union
from ..render import Rect

CRITERIA = ["Academic preparation", "Motivation", "Maturity", "Time management", "Written communication"]
LEVELS = ["Excellent", "Good", "Fair", "Poor"]
OVERALL = ["Highly recommend", "Recommend", "Recommend with reservations"]


@template(id="S1-counselor-recommendation", family="supplemental", version="1.0",
          title="Counselor recommendation and certification form",
          description="Portrait letter; student/school block, counselor and reported-GPA box, five-criterion rating "
                      "grid with checkboxes, overall recommendation choice, comment area, signature and date.",
          inspiration="Generic school-counselor recommendation forms.")
def render_s1(doc, s, rng):
    p = doc.page()
    rec = s.recommendation
    app = s.application
    p.text(306, 54, "Counselor Recommendation and Certification", 14, bold=True, align="center")
    p.text(306, 68, "SYNTHETIC SAMPLE FORM - to be completed by the school counselor", 8, align="center")
    p.rect((40, 78, 572, 176), w=0.7)
    p.text(46, 90, "PART 1 - STUDENT AND SCHOOL", 7.5, bold=True)
    first, _ = field_value(s, "student.first_name", s.first, conflict=True)
    p.label_value(("field", "student.last_name"), "Last Name", s.last, 46, 108, 9)
    p.label_value(("field", "student.first_name"), "First Name", first, 220, 108, 9)
    p.label_value(("field", "application.current_grade"), "Grade", str(app.current_grade), 380, 108, 9)
    p.label_value(("field", "application.high_school_name"), "High School", s.school.name, 46, 128, 9)
    p.label_value(("field", "certification.certifier_name"), "Counselor", app.counselor_name, 46, 148, 9)
    p.rect((392, 116, 564, 168), w=0.8)
    p.text(398, 127, "Reported cumulative GPA", 7.5, bold=True)
    gpa = s.scenario.conflicts.get("certification.reported_gpa", app.reported_gpa)
    p.value(("field", "certification.reported_gpa"), gpa, 478, 158, size=13, align="center", hand=rng.random() < 0.7)

    p.text(40, 198, "PART 2 - RATINGS", 7.5, bold=True)
    gx, gy, cw, rh = 40, 206, 85, 24
    p.rect((gx, gy, gx + 212 + 4 * cw, gy + rh), w=0, fill=(0.88, 0.88, 0.88))
    p.text(gx + 6, gy + 16, "Criterion", 9, bold=True)
    for k, lv in enumerate(LEVELS):
        p.text(gx + 212 + cw * k + cw / 2, gy + 16, lv, 9, bold=True, align="center")
    hand = rng.random() < 0.5
    for i, crit in enumerate(CRITERIA):
        y = gy + rh * (i + 1)
        p.text(gx + 6, y + 16, crit, 9)
        sel = rec.ratings.get(crit) if rec else None
        boxes: list[Rect] = []
        for k, lv in enumerate(LEVELS):
            bx = gx + 212 + cw * k + cw / 2 - 5
            boxes.append(p.checkbox(bx, y + 7, lv == sel, 10, hand=hand))
        slug = crit.lower().replace(" ", "_")
        doc.gt.set(("field", f"recommendation.rating_{slug}"), sel, p.n, union(*boxes), "checkbox")
    gbot = gy + rh * (len(CRITERIA) + 1)
    for k in range(len(CRITERIA) + 2):
        p.line(gx, gy + rh * k, gx + 212 + 4 * cw, gy + rh * k, w=0.5)
    for x in [gx, gx + 212] + [gx + 212 + cw * k for k in range(1, 5)]:
        p.line(x, gy, x, gbot, w=0.5)

    p.text(40, gbot + 30, "OVERALL RECOMMENDATION", 7.5, bold=True)
    p.choice(("field", "recommendation.overall"), OVERALL, rec.overall if rec else None, 40, gbot + 38, size=9, gap=24,
             hand=hand)
    cy = gbot + 76
    p.text(40, cy, "COMMENTS", 7.5, bold=True)
    p.rect((40, cy + 6, 572, cy + 96), w=0.7)
    for k in range(3):
        p.line(48, cy + 38 + 24 * k, 564, cy + 38 + 24 * k, w=0.3, color=(0.65, 0.65, 0.65))
    if rec:
        if rng.random() < 0.5:
            p.handwriting(52, cy + 34, rec.comment + "   ", size=10)  # padding: handwriting() clips its last glyph
        else:
            p.text(52, cy + 34, rec.comment, 9, font="serif")
    sy = cy + 150
    p.signature(("field", "recommendation.signature_present"), (50, sy - 34, 300, sy - 2), bool(rec and rec.signed), rng)
    p.line(40, sy, 310, sy, w=0.6)
    p.text(40, sy + 11, "Signature", 7.5)
    p.line(360, sy, 560, sy, w=0.6)
    p.text(360, sy + 11, "Date", 7.5)
    p.value(("field", "recommendation.date"), date(rec.date, "mdy") if rec else None, 370, sy - 3, 10,
            hand=hand and rec is not None)
    p.text(40, 740, "The information on this form is fictional and was generated for software testing.", 7.5)


def _paragraph(p, x, y, width, parts, size=10.5, lh=14.5, font="serif"):
    """Flow `parts` (plain strings, or (text, locator) values drawn as their own run) into lines. Returns next y."""
    toks = []
    for part in parts:
        if isinstance(part, tuple):
            toks.append((part[0], part[1]))
        else:
            toks += [(w, None) for w in part.split()]
    lines, cur, cw = [], [], 0.0
    sp = p.width(" ", size, font)
    for t, loc in toks:
        w = p.width(t, size, font)
        if cur and cw + sp + w > width:
            lines.append(cur)
            cur, cw = [], 0.0
        cw += (sp if cur else 0) + w
        cur.append((t, loc))
    lines.append(cur)
    for line in lines:
        cx, buf = x, []
        for t, loc in line + [("", "end")]:
            if loc is None:
                buf.append(t)
                continue
            if buf:
                r = p.text(cx, y, " ".join(buf), size, font)
                cx = r[2] + sp
                buf = []
            if loc != "end":
                r = p.value(loc, t, cx, y, size, font)
                cx = r[2] + sp
        y += lh
    return y


@template(id="S2-teacher-letter", family="supplemental", version="1.0", title="Teacher recommendation letter",
          page_size="a4", description="A4 portrait; fictional letterhead, long-format date, salutation to the admissions "
          "office, three paragraphs composed from the record with values as separate runs, signature and typed "
          "name and title.", inspiration="Generic recommendation letter conventions.")
def render_s2(doc, s, rng):
    p = doc.page()
    rec = s.recommendation
    sch = s.school
    mx, tw = 62, 471
    p.text(297, 62, sch.name, 16, "serif", bold=True, align="center")
    p.text(297, 77, f"{sch.street}, {sch.city}, {sch.state} {sch.zip}", 8.5, "serif", align="center")
    p.line(mx, 86, mx + tw, 86, w=1.0)
    p.value(("field", "recommendation.date"), date(rec.date, "long") if rec else None, mx, 118, 10.5, font="serif",
            min_w=110)
    p.text(mx, 150, "To the Admissions Office", 10.5, "serif")
    p.text(mx, 164, "Dual Credit Enrollment", 10.5, "serif")
    y = 192
    if rec:
        lr = p.text(mx, y, "Relationship to applicant:", 10.5, "serif", bold=True)
        p.value(("field", "recommendation.relationship"), rec.relationship, lr[2] + 6, y, 10.5, font="serif")
        y += 30
        p.text(mx, y, "Dear Admissions Committee,", 10.5, "serif")
        y += 24
        n = s.first
        yrs = rec.years_known
        verdict = {"Highly recommend": "I highly recommend", "Recommend": "I recommend",
                   "Recommend with reservations": "I recommend, with some reservations,"}[rec.overall]
        y = _paragraph(p, mx, y, tw, [
            f"I am pleased to write in support of {n} {s.last}, who is applying for dual-credit enrollment at "
            f"{s.application.college}. I have known {n} for",
            (str(yrs), ("field", "recommendation.years_known")),
            "year." if yrs == 1 else "years."]) + 10
        y = _paragraph(p, mx, y, tw, [
            f"From working with {n} I can offer this observation: {rec.comment} {n} approaches coursework with "
            f"a seriousness that is uncommon at this stage, and treats classmates and staff with respect."]) + 10
        y = _paragraph(p, mx, y, tw, [
            f"{verdict} {n} for admission. I am confident that {n} is ready for the pace and independence of "
            f"college-level work, and I would be glad to answer any questions you may have."]) + 14
    else:
        p.text(mx, y, "Dear Admissions Committee,", 10.5, "serif")
        y += 24
        y = _paragraph(p, mx, y, tw, [
            f"This letter confirms that {s.first} {s.last} is enrolled at {sch.name}. No individual "
            "recommendation has been prepared at this time. Please contact the school office if you need "
            "further information."]) + 14
    p.text(mx, y, "Sincerely,", 10.5, "serif")
    p.signature(("field", "recommendation.signature_present"), (mx, y + 8, mx + 190, y + 46), bool(rec and rec.signed), rng)
    y += 62
    p.line(mx, y - 4, mx + 210, y - 4, w=0.6)
    p.value(("field", "recommendation.recommender_name"), rec.recommender_name if rec else None, mx, y + 10, 10.5,
            font="serif", bold=True, min_w=120)
    p.value(("field", "recommendation.recommender_title"), rec.recommender_title if rec else None, mx, y + 24, 10,
            font="serif", min_w=120)
    p.text(mx, y + 38, sch.name, 10, "serif")
