"""Career-technical (CTE) dual-enrollment application forms: C1 program checklist, C2 landscape three-panel.
All fictional; no eligibility or policy text."""

from __future__ import annotations

from . import template
from ..records import CTE_PROGRAMS
from ..render import Col, TableStyle
from ._app_common import (GENERIC, PROGRAM_LABELS, band, certifier_put, counselor_sig, course_cells, course_loc,
                          employee_choice, gpa_put, guardian_sig, hand_on, letterhead, plain_date, put, resolve,
                          rev_line, student_sig, term_choice, under)
from ._common import date, pick, union

MDY = lambda iso: date(iso, "mdy")  # noqa: E731
CTE_LABEL = PROGRAM_LABELS["cte"]


def _program_type(p, s, x, y, size, font):
    """Fixed printed program type (the form is a CTE form), recorded as drawn."""
    p.text(x, y, "Program type:", size, font, bold=True)
    p.value(("field", "application.program_type"), CTE_LABEL, x + p.width("Program type:", size, font, True) + 5, y,
            size=size, font=font)


def _cte_program_put(p, s, x, y, w, size, font):
    """Free-text CTE program entry used by the compact panel layout."""
    return under(p, s, "application.cte_program", "Program of study", s.application.cte_program, x, y, w, size, None, font)


@template(id="C1-cte-program-checklist", family="app_cte", version="1.0", title="CTE program checklist application",
          description="Letter, one page. Student block with underline fill-ins, program selection checklist of all CTE "
                      "programs in two columns, first-course table, career interest line, signatures, counselor / CTE "
                      "coordinator sign-off with GPA.",
          inspiration="Generic technical-college program application checklists.")
def c1(doc, s, rng):
    font = pick(rng, "sans", "serif")
    hand = hand_on(s)
    ap = s.application
    p = doc.page()
    y = letterhead(p, s, 46, font)
    p.text(30, y + 13, GENERIC, 7.5, font)
    rev_line(p, s, 582, y + 13, 7, font, pick(rng, "mdy", "long"))
    L, R, CW = 30, 316, 266
    y = band(p, L, y + 22, 552, "CAREER & TECHNICAL EDUCATION - STUDENT INFORMATION", 13, 8, font=font) + 16
    _program_type(p, s, L, y, 8.5, font)
    y += 20

    def f(path, lab, raw, x, yy, w, fmt=None):
        return under(p, s, path, lab, raw, x, yy, w, 8.5, fmt, font)

    f("student.last_name", "Last name", s.last, L, y, CW)
    f("student.first_name", "First name", s.first, R, y, CW)
    y += 19
    f("student.date_of_birth", "Date of birth", s.dob, L, y, CW, MDY)
    f("student.ssn", "SSN", None, R, y, CW)
    y += 19
    f("student.street_address", "Street address", s.street, L, y, CW)
    f("student.city", "City", s.city, R, y, 120)
    f("student.state", "State", s.state, R + 128, y, 56)
    f("student.zip", "ZIP", s.zip, R + 192, y, 74)
    y += 19
    f("student.phone", "Phone", s.phone, L, y, CW)
    f("student.email", "Email", s.email, R, y, CW)
    y += 19
    f("student.student_id", "Student ID", s.student_number, L, y, CW)
    f("application.high_school_name", "High school", s.school.name, R, y, CW)
    y += 19
    f("application.graduation_year", "Graduation year", str(s.grad_year), L, y, 130)
    f("application.current_grade", "Current grade", str(ap.current_grade), L + 146, y, 120)
    y += 26
    y = band(p, L, y, 552, "PROGRAM SELECTION (check one)", 13, 8, font=font) + 6
    sel = ap.cte_program if ap.program_type == "cte" else None
    top, rects = y, []
    for k, (name, _, _) in enumerate(CTE_PROGRAMS):
        col, rowi = divmod(k, 3)
        rects.append(p.checkbox(L + 8 + col * 270, top + rowi * 20, name == sel, 9, name, "box", hand))
    loc = ("field", "application.cte_program")
    doc.gt.set(loc, sel, p.n, union(*rects), "checkbox")
    y = top + 3 * 20 + 14
    y = band(p, L, y, 552, "FIRST COURSE REQUESTED", 13, 8, font=font) + 4
    code, title, crn = course_cells(s, 0)
    o = {"hand": True} if hand and code else {}
    st = TableStyle(font=font, size=8.5, row_h=22, header_fill=0.9)
    _, y = p.table(L, y, [Col("Course code", 90), Col("Course title", 300), Col("CRN", 162)],
                   [[code or "", (title, course_loc(0, "name"), o), (crn, course_loc(0, "crn"), o)]], st)
    p.text(L, y + 22, "Term requested:", 8.5, font, bold=True)
    term_choice(p, s, L + 72, y + 15, 8, 14)
    y += 40
    p.text(L, y, "Career interest:", 8.5, font, bold=True)
    p.line(L + 70, y + 2, 582, y + 2, w=0.4)
    y += 28
    p.text(L, y, "Parent/guardian college employee?", 8, font, bold=True)
    employee_choice(p, s, L + 140, y - 7, 8, 12)
    y += 20
    f("application.guardian_name", "Parent/guardian", ap.guardian_name, L, y, CW)
    f("application.guardian_relationship", "Relationship", ap.guardian_relationship, R, y, CW)
    y += 30
    for lab, sig, rec in (("Student signature", student_sig, True), ("Parent/guardian signature", guardian_sig, False)):
        p.text(L, y, lab, 8, font)
        sig(p, s, rng, (L + 118, y - 18, L + 250, y + 1))
        p.line(L + 112, y + 2, L + 266, y + 2, w=0.5)
        if rec:
            f("application.signed_date", "Date", ap.signed_date, R, y, 150, MDY)
        else:
            p.text(R, y, "Date", 8.5, font, bold=True)
            plain_date(p, s, R + 28, y, 8.5, font)
            p.line(R + 26, y + 2, R + 150, y + 2, w=0.5)
        y += 28
    y += 4
    p.rect((L, y, 582, y + 80), w=0.5)
    p.text(L + 6, y + 11, "SCHOOL COUNSELOR / CTE COORDINATOR SIGN-OFF", 7.5, font, bold=True)
    p.text(L + 6, y + 32, "Name", 8, font, bold=True)
    certifier_put(p, s, L + 36, y + 32, 8.5, font, 170)
    p.line(L + 34, y + 34, L + 214, y + 34, w=0.4)
    p.text(L + 232, y + 32, "Cumulative GPA", 8, font, bold=True)
    gpa_put(p, s, rng, L + 304, y + 32, 9, font, 50)
    p.line(L + 302, y + 34, L + 364, y + 34, w=0.4)
    p.text(L + 6, y + 68, "Signature", 8, font)
    counselor_sig(p, s, rng, (L + 50, y + 50, L + 220, y + 69))
    p.line(L + 46, y + 70, L + 230, y + 70, w=0.5)
    p.text(L + 250, y + 68, "Date", 8, font)
    p.line(L + 270, y + 70, L + 360, y + 70, w=0.5)


@template(id="C2-cte-landscape", family="app_cte", version="1.0", title="CTE landscape three-panel application",
          landscape=True, description="Letter landscape, one page. Three vertical panels (Student | Program & Course | "
          "Approvals) with compact fonts; checkboxes for term requested and guardian college employee; signatures and "
          "counselor GPA in the Approvals panel.", inspiration="Generic landscape one-sheet program request forms.")
def c2(doc, s, rng):
    font = pick(rng, "sans", "serif")
    hand = hand_on(s)
    ap = s.application
    p = doc.page()
    p.value(("field", "application.college_name"), ap.college, 30, 44, size=14, font=font, bold=True)
    p.text(30, 58, "Dual Enrollment Application (Synthetic Sample)", 10, font, bold=True)
    p.text(30, 70, GENERIC, 7, font)
    rev_line(p, s, 762, 70, 7, font, pick(rng, "mdy", "long"))
    PW, GAP, top = 242, 12, 80
    xs = [30 + i * (PW + GAP) for i in range(3)]
    for x, name in zip(xs, ("STUDENT", "PROGRAM & COURSE", "APPROVALS")):
        band(p, x, top, PW, name, 13, 8, font=font)
        p.rect((x, top, x + PW, 500), w=0.6)
    sz, step = 8, 24

    def f(path, lab, raw, x, y, w, fmt=None):
        return under(p, s, path, lab, raw, x + 6, y, w - 12, sz, fmt, font)

    x, y = xs[0], top + 30
    for path, lab, raw, fmt in (("student.last_name", "Last name", s.last, None), ("student.first_name", "First name", s.first, None),
                                ("student.date_of_birth", "Date of birth", s.dob, MDY), ("student.ssn", "SSN", None, None),
                                ("student.phone", "Phone", s.phone, None), ("student.email", "Email", s.email, None),
                                ("student.street_address", "Street", s.street, None)):
        f(path, lab, raw, x, y, PW, fmt)
        y += step
    f("student.city", "City", s.city, x, y, 130)
    under(p, s, "student.state", "State", s.state, x + 136, y, 44, sz, None, font)
    under(p, s, "student.zip", "ZIP", s.zip, x + 184, y, 54, sz, None, font)
    y += step
    f("student.student_id", "Student ID", s.student_number, x, y, PW)
    y += step
    f("application.high_school_name", "High school", s.school.name, x, y, PW)
    y += step
    f("application.graduation_year", "Grad. year", str(s.grad_year), x, y, 118)
    under(p, s, "application.current_grade", "Grade", str(ap.current_grade), x + 124, y, 112, sz, None, font)

    x, y = xs[1], top + 30
    p.text(x + 6, y, "Program type:", sz, font, bold=True)
    y += 12
    p.value(("field", "application.program_type"), CTE_LABEL, x + 6, y, size=sz + 1, font=font)
    y += step
    f("application.cte_program", "Program", ap.cte_program if ap.program_type == "cte" else None, x, y, PW)
    y += step + 6
    for i in range(2):
        code, title, crn = course_cells(s, i)
        o = {"hand": True} if hand and code else {}
        p.text(x + 6, y, f"Course {i + 1}", sz, font, bold=True)
        y += 4
        st = TableStyle(font=font, size=7.5, row_h=18, header_fill=0.9)
        _, y = p.table(x + 6, y, [Col("Code", 50), Col("Title", 126), Col("CRN", 52)],
                       [[code or "", (title, course_loc(i, "name"), o), (crn, course_loc(i, "crn"), o)]], st)
        y += 22
    p.text(x + 6, y, "Term requested", sz, font, bold=True)
    y += 8
    term_choice(p, s, x + 6, y, 7.5, 6)
    y += 36
    p.text(x + 6, y, "Career interest", sz, font, bold=True)
    for k in range(3):
        p.line(x + 6, y + 18 + k * 16, x + PW - 6, y + 18 + k * 16, w=0.4)

    x, y = xs[2], top + 30
    f("application.guardian_name", "Parent/guardian", ap.guardian_name, x, y, PW)
    y += step
    f("application.guardian_relationship", "Relationship", ap.guardian_relationship, x, y, PW)
    y += step
    p.text(x + 6, y, "College employee?", sz, font, bold=True)
    employee_choice(p, s, x + 90, y - 7, 8, 12)
    y += 34
    for lab, sig, rec in (("Student signature", student_sig, True), ("Parent/guardian signature", guardian_sig, False)):
        p.text(x + 6, y - 14, lab, 7, font)
        sig(p, s, rng, (x + 6, y - 12, x + 150, y + 1))
        p.line(x + 6, y + 2, x + 160, y + 2, w=0.5)
        if rec:
            under(p, s, "application.signed_date", "Date", ap.signed_date, x + 164, y, 72, 7, MDY, font)
        else:
            p.text(x + 164, y, "Date", 7, font, bold=True)
            plain_date(p, s, x + 182, y, 7, font)
            p.line(x + 180, y + 2, x + 236, y + 2, w=0.5)
        y += 36
    p.line(x, y - 14, x + PW, y - 14, w=0.6)
    p.text(x + 6, y, "COUNSELOR / CTE COORDINATOR", 7.5, font, bold=True)
    y += 20
    p.text(x + 6, y, "Name", sz, font, bold=True)
    certifier_put(p, s, x + 36, y, sz, font, 120)
    p.line(x + 34, y + 2, x + PW - 6, y + 2, w=0.4)
    y += step
    p.text(x + 6, y, "Cumulative GPA", sz, font, bold=True)
    gpa_put(p, s, rng, x + 80, y, 9, font, 50)
    p.line(x + 78, y + 2, x + 150, y + 2, w=0.4)
    y += 36
    p.text(x + 6, y - 14, "Signature", 7, font)
    counselor_sig(p, s, rng, (x + 6, y - 12, x + 150, y + 1))
    p.line(x + 6, y + 2, x + 160, y + 2, w=0.5)
    p.text(x + 164, y, "Date", 7, font, bold=True)
    p.line(x + 182, y + 2, x + 236, y + 2, w=0.5)
