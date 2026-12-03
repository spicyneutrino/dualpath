"""Academic dual-enrollment application forms: A1 boxed two-page, A2 dense underline one-page, A3 numbered grid on
legal paper. All fictional; no eligibility or policy text."""

from __future__ import annotations

from . import template
from ..render import Col, TableStyle
from ._app_common import (GENERIC, PROGRAM_LABELS, band, box, certifier_put, counselor_sig, course_cells, course_loc,
                          employee_choice, gpa_put, guardian_sig, hand_on, letterhead, plain_date, put, resolve,
                          rev_line, student_sig, term_choice, under)
from ._common import date, pick, union

MDY = lambda iso: date(iso, "mdy")  # noqa: E731


def _course_row(s, i, hand):
    code, title, crn = course_cells(s, i)
    name = f"{code} {title}" if code else None
    o = {"hand": True} if hand and code else {}
    return [(name, course_loc(i, "name"), o) if i < 2 else "", (crn, course_loc(i, "crn"), o) if i < 2 else ""]


def _split_course_row(s, i, hand):
    """# | code | title | CRN row; row 3 is an unmapped blank line."""
    if i >= 2:
        return [f"{i + 1}", "", "", ""]
    code, title, crn = course_cells(s, i)
    o = {"hand": True} if hand and code else {}
    return [f"{i + 1}", code or "", (title, course_loc(i, "name"), o), (crn, course_loc(i, "crn"), o)]


@template(id="A1-boxed-two-page", family="app_academic", version="1.0", title="Boxed two-page academic application",
          description="Letter, two pages. Boxed fields with tiny corner labels; course request table (three rows); term "
                      "checkboxes; page 2 guardian section, signatures with dates, counselor certification.",
          inspiration="Generic boxed web-to-print enrollment forms.")
def a1(doc, s, rng):
    font = pick(rng, "sans", "serif")
    hand = hand_on(s)
    ap = s.application
    p = doc.page()
    y = letterhead(p, s, 46, font)
    p.text(30, y + 14, GENERIC, 7.5, font)
    rev_line(p, s, 582, y + 14, 7, font, pick(rng, "mdy", "long"))
    X, W, H = 30, 552, 28
    y = band(p, X, y + 22, W, "STUDENT INFORMATION", font=font) + 4

    def row(y, cells):
        x = X
        for path, label, raw, w, fmt in cells:
            box(p, s, path, label, raw, (x, y, x + w, y + H), fmt=fmt, font=font)
            x += w
        return y + H

    y = row(y, [("student.last_name", "LAST NAME", s.last, 190, None),
                ("student.first_name", "FIRST NAME", s.first, 190, None),
                ("student.student_id", "STUDENT ID", s.student_number, 172, None)])
    y = row(y, [("student.date_of_birth", "DATE OF BIRTH (MM/DD/YYYY)", s.dob, 170, MDY),
                ("student.ssn", "SOCIAL SECURITY NUMBER", None, 190, None),
                ("student.phone", "PHONE", s.phone, 192, None)])
    y = row(y, [("student.street_address", "STREET ADDRESS", s.street, 262, None),
                ("student.city", "CITY", s.city, 150, None), ("student.state", "STATE", s.state, 60, None),
                ("student.zip", "ZIP", s.zip, 80, None)])
    y = row(y, [("student.email", "EMAIL", s.email, 276, None),
                ("application.high_school_name", "HIGH SCHOOL", s.school.name, 276, None)])
    y = row(y, [("application.graduation_year", "GRADUATION YEAR", str(s.grad_year), 138, None),
                ("application.current_grade", "CURRENT GRADE", str(ap.current_grade), 138, None)])
    p.rect((X + 276, y - H, X + W, y), w=0.5)
    p.text(X + 278.5, y - H + 6.5, "TERM REQUESTED", 5.5, font)
    term_choice(p, s, X + 284, y - 14, 8, 12)
    y = band(p, X, y + 12, W, "COURSE REQUEST", font=font) + 4
    st = TableStyle(font=font, size=8.5, row_h=22, header_fill=0.9)
    _, y = p.table(X, y, [Col("Course code and title", 400), Col("CRN", 152)],
                   [_course_row(s, i, hand) for i in range(3)], st)
    y += 22
    p.rect((X, y, X + W, y + 56), w=0.5)
    p.text(X + 4, y + 10, "FOR OFFICE USE ONLY", 6.5, font, bold=True)
    for k, lab in enumerate(["Received by", "Date received", "Entered by"]):
        p.text(X + 6 + k * 180, y + 50, lab, 6.5, font)
        p.line(X + 6 + k * 180, y + 40, X + 150 + k * 180, y + 40, w=0.4)

    p = doc.page()
    y = band(p, X, 46, W, "PARENT / GUARDIAN INFORMATION", font=font) + 4
    y = row(y, [("application.guardian_name", "PARENT / GUARDIAN NAME", ap.guardian_name, 276, None),
                ("application.guardian_relationship", "RELATIONSHIP TO STUDENT", ap.guardian_relationship, 140, None)])
    p.rect((X + 416, y - H, X + W, y), w=0.5)
    p.text(X + 418.5, y - H + 6.5, "COLLEGE EMPLOYEE?", 5.5, font)
    employee_choice(p, s, X + 424, y - 14, 8, 14)
    y = band(p, X, y + 12, W, "SIGNATURES", font=font) + 4
    p.wrap((X, y, X + W, y + 22), "I certify that the information on this application is complete and correct. "
           "(Synthetic sample text.)", 7.5, font)
    y += 26
    for lab, sig, rec in (("STUDENT SIGNATURE", student_sig, True), ("PARENT / GUARDIAN SIGNATURE", guardian_sig, False)):
        p.rect((X, y, X + 400, y + 42), w=0.5)
        p.text(X + 2.5, y + 6.5, lab, 5.5, font)
        p.line(X + 10, y + 34, X + 390, y + 34, w=0.4)
        sig(p, s, rng, (X + 12, y + 10, X + 300, y + 33))
        p.rect((X + 400, y, X + W, y + 42), w=0.5)
        p.text(X + 402.5, y + 6.5, "DATE SIGNED", 5.5, font)
        if rec:
            put(p, s, "application.signed_date", ap.signed_date, X + 408, y + 34, 9, MDY, min_w=100, font=font)
        else:
            plain_date(p, s, X + 408, y + 34, 9, font)
        y += 42
    y = band(p, X, y + 14, W, "COUNSELOR CERTIFICATION", font=font) + 4
    p.rect((X, y, X + 276, y + H), w=0.5)
    p.text(X + 2.5, y + 6.5, "COUNSELOR / SCHOOL OFFICIAL NAME", 5.5, font)
    certifier_put(p, s, X + 4, y + H - 5.5, 9, font, 250)
    p.rect((X + 276, y, X + W, y + H), w=0.5)
    p.text(X + 278.5, y + 6.5, "CUMULATIVE GPA (UNWEIGHTED)", 5.5, font)
    gpa_put(p, s, rng, X + 284, y + H - 5.5, 10, font, 80)
    y += H
    p.rect((X, y, X + 400, y + 42), w=0.5)
    p.text(X + 2.5, y + 6.5, "COUNSELOR SIGNATURE", 5.5, font)
    p.line(X + 10, y + 34, X + 390, y + 34, w=0.4)
    counselor_sig(p, s, rng, (X + 12, y + 10, X + 300, y + 33))
    p.rect((X + 400, y, X + W, y + 42), w=0.5)
    p.text(X + 402.5, y + 6.5, "DATE", 5.5, font)
    p.line(X + 408, y + 34, X + 540, y + 34, w=0.4)


@template(id="A2-underline-dense", family="app_academic", version="1.0", title="Dense underline academic application",
          description="Letter, one page. Label and underline fill-ins in two columns; radio circles for program type "
                      "and guardian college employee; counselor block in a thin box at the bottom.",
          inspiration="Generic photocopied one-page admissions forms.")
def a2(doc, s, rng):
    font = pick(rng, "sans", "serif")
    hand = hand_on(s)
    ap = s.application
    p = doc.page()
    y = letterhead(p, s, 46, font, x=30, align="left", size=14, title_size=10.5)
    p.text(30, y + 12, GENERIC, 7, font)
    rev_line(p, s, 582, y + 12, 6.5, font, pick(rng, "mdy", "long"))
    L, R, CW = 30, 316, 266
    y += 36
    p.text(L, y, "Program type:", 8.5, font, bold=True)
    sel, _ = resolve(s, "application.program_type", PROGRAM_LABELS[ap.program_type])
    p.choice(("field", "application.program_type"), list(PROGRAM_LABELS.values()), sel, L + 66, y - 7, 8, 18, "circle")
    y += 22
    p.line(L, y - 12, 582, y - 12, w=1)
    p.text(L, y, "APPLICANT", 8, font, bold=True)
    y += 15

    def f(path, lab, raw, x, yy, w, fmt=None):
        return under(p, s, path, lab, raw, x, yy, w, 8.5, fmt, font)

    f("student.last_name", "Last name", s.last, L, y, CW)
    f("student.first_name", "First name", s.first, R, y, CW)
    y += 19
    f("student.date_of_birth", "Date of birth", s.dob, L, y, CW, MDY)
    f("student.ssn", "SSN", None, R, y, CW)
    y += 19
    f("student.phone", "Phone", s.phone, L, y, CW)
    f("student.email", "Email", s.email, R, y, CW)
    y += 19
    f("student.street_address", "Street address", s.street, L, y, CW)
    f("student.city", "City", s.city, R, y, 120)
    f("student.state", "State", s.state, R + 128, y, 56)
    f("student.zip", "ZIP", s.zip, R + 192, y, 74)
    y += 19
    f("student.student_id", "Student ID", s.student_number, L, y, CW)
    f("application.high_school_name", "High school", s.school.name, R, y, CW)
    y += 19
    f("application.graduation_year", "Graduation year", str(s.grad_year), L, y, 130)
    f("application.current_grade", "Current grade", str(ap.current_grade), L + 140, y, 126)
    p.text(R, y, "Term requested:", 8.5, font, bold=True)
    term_choice(p, s, R + 70, y - 7, 7.5, 6, "circle")
    y += 22
    p.line(L, y - 12, 582, y - 12, w=1)
    p.text(L, y, "COURSE REQUEST", 8, font, bold=True)
    y += 12
    st = TableStyle(font=font, size=8, row_h=19, header_fill=None, borders="horizontal")
    _, y = p.table(L, y, [Col("#", 22), Col("Code", 80), Col("Course title", 330), Col("CRN", 120)],
                   [_split_course_row(s, i, hand) for i in range(3)], st)
    y += 22
    p.line(L, y - 12, 582, y - 12, w=1)
    p.text(L, y, "PARENT / GUARDIAN", 8, font, bold=True)
    y += 15
    f("application.guardian_name", "Name", ap.guardian_name, L, y, CW)
    f("application.guardian_relationship", "Relationship", ap.guardian_relationship, R, y, CW)
    y += 19
    p.text(L, y, "Is the parent/guardian a college employee?", 8.5, font, bold=True)
    employee_choice(p, s, L + 190, y - 7, 8, 12, "circle")
    y += 28
    p.text(L, y, "Student signature", 8, font)
    student_sig(p, s, rng, (L + 80, y - 18, L + 260, y + 1))
    p.line(L + 76, y + 2, L + 280, y + 2, w=0.5)
    f("application.signed_date", "Date", ap.signed_date, R, y, 150, MDY)
    y += 28
    p.text(L, y, "Parent/guardian signature", 8, font)
    guardian_sig(p, s, rng, (L + 110, y - 18, L + 260, y + 1))
    p.line(L + 106, y + 2, L + 280, y + 2, w=0.5)
    p.text(R, y, "Date", 8, font, bold=True)
    plain_date(p, s, R + 28, y, 8.5, font)
    p.line(R + 26, y + 2, R + 150, y + 2, w=0.5)
    y += 26
    p.rect((L, y, 582, y + 78), w=0.5)
    p.text(L + 6, y + 11, "TO BE COMPLETED BY HIGH SCHOOL COUNSELOR", 7.5, font, bold=True)
    p.text(L + 6, y + 30, "Counselor name", 8, font, bold=True)
    certifier_put(p, s, L + 78, y + 30, 8.5, font, 150)
    p.line(L + 76, y + 32, L + 236, y + 32, w=0.4)
    p.text(L + 250, y + 30, "Cumulative GPA", 8, font, bold=True)
    gpa_put(p, s, rng, L + 320, y + 30, 9, font, 50)
    p.line(L + 318, y + 32, L + 380, y + 32, w=0.4)
    p.text(L + 6, y + 64, "Counselor signature", 8, font)
    counselor_sig(p, s, rng, (L + 80, y + 46, L + 240, y + 65))
    p.line(L + 84, y + 66, L + 250, y + 66, w=0.5)
    p.text(L + 270, y + 64, "Date", 8, font)
    p.line(L + 288, y + 66, L + 370, y + 66, w=0.5)


@template(id="A3-numbered-grid", family="app_academic", version="1.0", title="Numbered-section grid academic application",
          page_size="legal", description="Legal, two pages. Five numbered sections with dark heading bars; grid cells with "
          "tiny corner labels; date of birth split into MM | DD | YYYY cells; SSN cell shows the scenario's display.",
          inspiration="Generic government-style numbered grid forms.")
def a3(doc, s, rng):
    font = pick(rng, "sans", "serif")
    hand = hand_on(s)
    ap = s.application
    X, W, H = 30, 552, 34
    p = doc.page()
    y = letterhead(p, s, 46, font, x=X, align="left", size=14, title_size=10.5)
    p.text(X, y + 13, GENERIC, 7.5, font)
    rev_line(p, s, 582, y + 13, 7, font, pick(rng, "mdy", "long"))
    y = band(p, X, y + 22, W, "1. STUDENT INFORMATION", 14, 8.5, font=font)

    def row(y, cells, h=H):
        x = X
        for path, label, raw, w, fmt in cells:
            box(p, s, path, label, raw, (x, y, x + w, y + h), fmt=fmt, font=font, border=0.4, lsize=5)
            x += w
        return y + h

    def dob_row(y):
        """DOB split into MM | DD | YYYY cells (one recorded value), then SSN and phone."""
        x = X
        cw = (40, 40, 70)
        for lab, w in zip(("MM", "DD", "YYYY"), cw):
            p.rect((x, y, x + w, y + H), w=0.4)
            p.text(x + 2.5, y + 6, lab, 5, font)
            x += w
        v, red = resolve(s, "student.date_of_birth", s.dob, MDY)
        loc = ("field", "student.date_of_birth")
        by = y + H - 5.5
        full = (X, y + 8, X + sum(cw), y + H - 1)
        if v is None:
            doc.gt.set(loc, None, p.n, full, "blank")
        elif red:
            p.rect((X + 3, y + 9, X + sum(cw) - 3, y + H - 2), w=0, fill=(0, 0, 0))
            doc.gt.set(loc, None, p.n, full, "redaction", status="redacted")
        else:
            rects, cx = [], X
            for part, w in zip(v.split("/"), cw):
                rects.append(p.handwriting(cx + w / 2, by, part, 9, align="center") if hand else
                             p.text(cx + w / 2, by, part, 9, font, align="center"))
                cx += w
            doc.gt.set(loc, v, p.n, union(*rects), "handwritten" if hand else "composite")
        xs = X + sum(cw)
        box(p, s, "student.ssn", "SOCIAL SECURITY NO.", None, (xs, y, xs + 170, y + H), font=font, border=0.4, lsize=5)
        box(p, s, "student.phone", "TELEPHONE", s.phone, (xs + 170, y, X + W, y + H), font=font, border=0.4, lsize=5)
        return y + H

    y = row(y, [("student.last_name", "LAST NAME", s.last, 200, None), ("student.first_name", "FIRST NAME", s.first, 200, None),
                ("student.student_id", "STUDENT ID NO.", s.student_number, 152, None)])
    y = dob_row(y)
    y = row(y, [("student.street_address", "MAILING ADDRESS", s.street, 252, None), ("student.city", "CITY", s.city, 150, None),
                ("student.state", "STATE", s.state, 60, None), ("student.zip", "ZIP CODE", s.zip, 90, None)])
    y = row(y, [("student.email", "E-MAIL ADDRESS", s.email, W, None)])
    y = band(p, X, y + 14, W, "2. ACADEMIC INFORMATION", 14, 8.5, font=font)
    y = row(y, [("application.high_school_name", "HIGH SCHOOL ATTENDED", s.school.name, 292, None),
                ("application.graduation_year", "YEAR OF GRADUATION", str(s.grad_year), 130, None),
                ("application.current_grade", "CURRENT GRADE", str(ap.current_grade), 130, None)])
    p.rect((X, y, X + W, y + H), w=0.4)
    p.text(X + 2.5, y + 6, "TERM REQUESTED", 5, font)
    term_choice(p, s, X + 8, y + 11, 8, 20)
    y += H
    y = band(p, X, y + 14, W, "3. COURSE REQUEST", 14, 8.5, font=font)
    st = TableStyle(font=font, size=8.5, row_h=30, header_fill=0.9, line_w=0.4)
    _, y = p.table(X, y, [Col("No.", 30, "center"), Col("Course code", 100), Col("Course title", 292), Col("CRN", 130)],
                   [_split_course_row(s, i, hand) for i in range(3)], st)
    p.text(X, y + 14, "Courses beyond those listed may be requested on a separate sheet.", 7, font)

    p = doc.page()
    y = band(p, X, 46, W, "4. AUTHORIZATION", 14, 8.5, font=font)
    y = row(y, [("application.guardian_name", "PARENT / GUARDIAN NAME", ap.guardian_name, 252, None),
                ("application.guardian_relationship", "RELATIONSHIP TO STUDENT", ap.guardian_relationship, 150, None)])
    p.rect((X + 402, y - H, X + W, y), w=0.4)
    p.text(X + 404.5, y - H + 6, "COLLEGE EMPLOYEE?", 5, font)
    employee_choice(p, s, X + 410, y - 13, 8, 14)
    p.wrap((X, y + 6, X + W, y + 30), "By signing, the student and parent/guardian confirm that the information "
           "provided is complete and correct. (Synthetic sample text.)", 7.5, font)
    y += 34
    for lab, sig, rec in (("STUDENT SIGNATURE", student_sig, True), ("PARENT / GUARDIAN SIGNATURE", guardian_sig, False)):
        p.rect((X, y, X + 402, y + 40), w=0.4)
        p.text(X + 2.5, y + 6, lab, 5, font)
        sig(p, s, rng, (X + 10, y + 9, X + 300, y + 36))
        p.rect((X + 402, y, X + W, y + 40), w=0.4)
        p.text(X + 404.5, y + 6, "DATE", 5, font)
        if rec:
            put(p, s, "application.signed_date", ap.signed_date, X + 410, y + 32, 9, MDY, min_w=100, font=font)
        else:
            plain_date(p, s, X + 410, y + 32, 9, font)
        y += 40
    y = band(p, X, y + 14, W, "5. SCHOOL OFFICIAL CERTIFICATION", 14, 8.5, font=font)
    p.rect((X, y, X + 352, y + H), w=0.4)
    p.text(X + 2.5, y + 6, "NAME OF SCHOOL OFFICIAL", 5, font)
    certifier_put(p, s, X + 4, y + H - 5.5, 9, font, 320)
    p.rect((X + 352, y, X + W, y + H), w=0.4)
    p.text(X + 354.5, y + 6, "CUMULATIVE GPA", 5, font)
    gpa_put(p, s, rng, X + 360, y + H - 5.5, 10, font, 80)
    y += H
    p.rect((X, y, X + 402, y + 40), w=0.4)
    p.text(X + 2.5, y + 6, "SIGNATURE OF SCHOOL OFFICIAL", 5, font)
    counselor_sig(p, s, rng, (X + 10, y + 9, X + 300, y + 36))
    p.rect((X + 402, y, X + W, y + 40), w=0.4)
    p.text(X + 404.5, y + 6, "DATE", 5, font)
    p.line(X + 410, y + 32, X + 540, y + 32, w=0.4)
