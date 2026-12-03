"""Canonical synthetic student records. Generated before any rendering; every document is a view of one record.

All people, schools, colleges, identifiers and scores are fictional. Identifiers use reserved or invalid ranges
(SSN area 000, phone 555-01xx, example.org/example.edu e-mail) so they cannot belong to a real person.
"""

from __future__ import annotations

import math
import random
from dataclasses import asdict, dataclass, field
from decimal import ROUND_HALF_UP, Decimal

CURRENT_YEAR = 2026  # school year 2026-2027 is in progress (fall term)
Q2 = Decimal("0.01")
Q4 = Decimal("0.0001")

FIRST = ["Avery", "Jordan", "Riley", "Morgan", "Casey", "Taylor", "Quinn", "Harper", "Rowan", "Emerson", "Skyler",
         "Dakota", "Reese", "Parker", "Sawyer", "Hayden", "Kendall", "Logan", "Peyton", "Cameron", "Elliot", "Marisol",
         "Tobias", "Imani", "Desmond", "Priya", "Mateo", "Lucia", "Kenji", "Amara", "Theo", "Ines", "Malik", "Noor",
         "Felix", "Greta", "Omar", "Selene", "Hugo", "Wren", "Isaiah", "Leona", "Bodhi", "Celeste", "Dorian", "Esme"]
NICK = {"Elliot": "Eli", "Tobias": "Toby", "Isaiah": "Ike", "Leona": "Leo", "Dorian": "Dory", "Marisol": "Mari"}
LAST = ["Abernathy", "Bellweather", "Castellano", "Delacroix", "Eastwood", "Fairbanks", "Galloway", "Hollister",
        "Ingram", "Juniper", "Kestrel", "Lindqvist", "Marchetti", "Northcott", "Okonkwo", "Pemberton", "Quintero",
        "Rasmussen", "Sorensen", "Thackeray", "Underhill", "Valdivia", "Whitlock", "Yarborough", "Zeller",
        "Ashworth", "Brightwater", "Calloway", "Dunmore", "Everly", "Fitzroy", "Greaves", "Harrowgate", "Ivers",
        "Kowalczyk", "Larkin", "Mbeki", "Nakamura", "Oyelaran", "Prescott", "Ravensworth", "Stroud", "Tanaka"]
TOWNS = ["Larkspur Ridge", "Cedar Hollow", "Millbrook Falls", "Pinecrest", "Sable Creek", "Briar Glen",
         "Copper Bend", "Harrow Point", "Willow Ford", "Ashgrove", "Foxmere", "Stillwater Bluff"]
SCHOOL_KINDS = ["High School", "Senior High School", "Secondary School", "Attendance Center", "Academy"]
STREETS = ["Oak", "Maple", "Juniper", "Magnolia", "Hickory", "Sycamore", "Pecan", "Dogwood", "Cypress", "Laurel"]
STREET_KINDS = ["St", "Ave", "Rd", "Dr", "Ln", "Ct"]
STATES = ["XS", "XN", "XW"]  # fictional two-letter codes: no real state's rules are implied
COLLEGES = ["Larkspur Valley Community College", "Cedar Plains Community College", "Copper Bend Technical College"]

# (grade levels offered, subject, full name, abbreviation, code stem, level, credit)
CATALOG = [
    ((9,), "ELA", "English I", "ENG I", "ENG1", "regular", "1.0"),
    ((9,), "ELA", "English I Honors", "ENG I H", "ENG1H", "honors", "1.0"),
    ((10,), "ELA", "English II", "ENG II", "ENG2", "regular", "1.0"),
    ((10,), "ELA", "English II Honors", "ENG II H", "ENG2H", "honors", "1.0"),
    ((11,), "ELA", "English III", "ENG III", "ENG3", "regular", "1.0"),
    ((11,), "ELA", "AP English Language", "AP ENG LANG", "APENG", "ap", "1.0"),
    ((12,), "ELA", "English IV", "ENG IV", "ENG4", "regular", "1.0"),
    ((12,), "ELA", "Dual Credit English Composition I", "DC ENG COMP I", "DCENG", "dual", "0.5"),
    ((8, 9), "MATH", "Algebra I", "ALG I", "ALG1", "regular", "1.0"),
    ((9, 10), "MATH", "Geometry", "GEOM", "GEOM", "regular", "1.0"),
    ((10, 11), "MATH", "Algebra II", "ALG II", "ALG2", "regular", "1.0"),
    ((11, 12), "MATH", "Pre-Calculus", "PRE-CALC", "PCAL", "honors", "1.0"),
    ((12,), "MATH", "AP Statistics", "AP STATS", "APSTA", "ap", "1.0"),
    ((12,), "MATH", "Dual Credit College Algebra", "DC COLL ALG", "DCMAT", "dual", "0.5"),
    ((9,), "SCI", "Biology I", "BIO I", "BIO1", "regular", "1.0"),
    ((10,), "SCI", "Chemistry", "CHEM", "CHEM", "regular", "1.0"),
    ((11,), "SCI", "Physical Science", "PHYS SCI", "PSCI", "regular", "1.0"),
    ((11, 12), "SCI", "Anatomy and Physiology", "ANAT & PHYS", "ANAT", "honors", "1.0"),
    ((12,), "SCI", "Physics", "PHYSICS", "PHYS", "regular", "1.0"),
    ((9,), "SS", "World Geography", "WLD GEOG", "WGEO", "regular", "0.5"),
    ((10,), "SS", "World History", "WLD HIST", "WHIS", "regular", "1.0"),
    ((11,), "SS", "United States History", "US HIST", "USHI", "regular", "1.0"),
    ((11,), "SS", "AP United States History", "AP US HIST", "APUSH", "ap", "1.0"),
    ((12,), "SS", "American Government", "AM GOVT", "GOVT", "regular", "0.5"),
    ((12,), "SS", "Economics", "ECON", "ECON", "regular", "0.5"),
    ((9, 10), "WL", "Spanish I", "SPAN I", "SPA1", "regular", "1.0"),
    ((10, 11), "WL", "Spanish II", "SPAN II", "SPA2", "regular", "1.0"),
    ((9, 10, 11, 12), "PE", "Physical Education", "PHYS ED", "PE", "regular", "0.5"),
    ((9, 10), "HLTH", "Health Education", "HEALTH", "HLTH", "regular", "0.5"),
    ((9, 10, 11, 12), "ART", "Art I", "ART I", "ART1", "regular", "1.0"),
    ((9, 10, 11, 12), "ART", "Concert Band", "BAND", "BAND", "regular", "1.0"),
    ((9, 10), "TECH", "Computer Applications", "COMP APPS", "CAPP", "regular", "1.0"),
    ((10, 11, 12), "CTE", "Health Science Core", "HLTH SCI CORE", "HSC1", "cte", "1.0"),
    ((11, 12), "CTE", "Welding Fundamentals", "WELD FUND", "WLD1", "cte", "1.0"),
    ((10, 11, 12), "CTE", "Information Technology Foundations", "IT FOUND", "ITF1", "cte", "1.0"),
    ((11, 12), "CTE", "Culinary Arts I", "CULINARY I", "CUL1", "cte", "1.0"),
    ((11, 12), "CTE", "Automotive Service I", "AUTO SVC I", "AUT1", "cte", "1.0"),
    ((9, 10, 11, 12), "ELEC", "Journalism", "JOURNALISM", "JOUR", "regular", "0.5"),
    ((11, 12), "ELEC", "Psychology", "PSYCH", "PSY", "regular", "0.5"),
]
REQUIRED = {9: ["ELA", "MATH", "SCI", "SS"], 10: ["ELA", "MATH", "SCI", "SS"], 11: ["ELA", "MATH", "SCI", "SS"],
            12: ["ELA", "MATH", "SS"]}
COLLEGE_COURSES = [("ENG 1113", "English Composition I"), ("ENG 1123", "English Composition II"),
                   ("MAT 1313", "College Algebra"), ("PSY 1513", "General Psychology"),
                   ("HIS 1163", "World Civilization I"), ("BIO 1134", "General Biology I"),
                   ("SPT 1113", "Public Speaking I"), ("ART 1113", "Art Appreciation")]
CTE_PROGRAMS = [("Welding and Cutting Technology", "WLD 1114", "Basic Shielded Metal Arc Welding"),
                ("Health Care Assistant", "HCA 1115", "Fundamentals of Patient Care"),
                ("Information Systems Technology", "IST 1123", "IT Foundations"),
                ("Culinary Arts Technology", "CUT 1113", "Food Safety and Sanitation"),
                ("Automotive Technology", "AUT 1113", "Automotive Shop Safety"),
                ("Electrical Technology", "ELT 1114", "Residential Wiring I")]
TERMS_REQUESTED = ["Spring 2027", "Summer 2027", "Fall 2027"]
ACT_MONTHS = [2, 4, 6, 7, 9, 10, 12]
ACCUPLACER_TESTS = ["reading", "writing", "arithmetic", "qas", "aaf"]
LETTER_POINTS = {"A": 4, "B": 3, "C": 2, "D": 1, "F": 0}
LEVEL_BONUS = {"regular": Decimal(0), "cte": Decimal(0), "honors": Decimal("0.5"), "ap": Decimal(1), "dual": Decimal(1)}


@dataclass
class Course:
    code: str
    name: str
    abbrev: str
    subject: str
    level: str
    credit: str  # credit attempted, decimal string


@dataclass
class CourseResult:
    course: Course
    periods: dict[str, int]  # period header -> numeric mark, only periods already graded
    final: int | None  # None while in progress
    letter: str | None
    attempted: str
    earned: str | None  # None while in progress
    quality_points: str | None
    weighted_points: str | None


@dataclass
class Term:
    school_year: str  # "2024-2025"
    grade_level: int
    results: list[CourseResult]
    in_progress: bool = False
    credits_attempted: str = "0"
    credits_earned: str = "0"
    quality_points: str = "0"
    gpa: str | None = None


@dataclass
class School:
    name: str
    short_name: str
    street: str
    city: str
    state: str
    zip: str
    phone: str
    code: str  # fictional six-digit school code
    period_scheme: str  # semester | quarter | trimester
    scale: str  # ten_point | seven_point
    counselor: str
    principal: str
    registrar: str


@dataclass
class TestAttempt:
    test: str  # ACT | ACCUPLACER
    date: str  # YYYY-MM
    location: str
    scores: dict[str, int]
    percentile: int | None = None
    composite_rule: str | None = None  # "3-subject" (2025-09 onward) or "4-subject"


@dataclass
class Application:
    program_type: str  # academic | cte
    college: str
    term_requested: str
    courses: list[tuple[str, str, str]]  # (code, title, crn)
    cte_program: str | None
    current_grade: int
    guardian_name: str
    guardian_relationship: str
    guardian_is_college_employee: bool
    student_signed: bool
    guardian_signed: bool
    signed_date: str  # YYYY-MM-DD
    form_revision_date: str
    counselor_name: str
    reported_gpa: str  # what the counselor writes; usually the transcript GPA
    counselor_signed: bool


@dataclass
class Recommendation:
    recommender_name: str
    recommender_title: str
    relationship: str
    years_known: int
    ratings: dict[str, str]  # criterion -> Excellent | Good | Fair | Poor
    overall: str  # Highly recommend | Recommend | Recommend with reservations
    comment: str
    signed: bool
    date: str


@dataclass
class Scenario:
    """What is deliberately missing, redacted, conflicting or masked. Paths use the spec's field paths."""
    blank: list[str] = field(default_factory=list)
    redacted: list[str] = field(default_factory=list)
    ssn_display: str = "redacted"  # redacted | masked | blank
    conflicts: dict[str, str] = field(default_factory=dict)  # path -> value shown on the conflicting document
    handwritten_application: bool = False


@dataclass
class Student:
    student_id: str  # dataset key, e.g. S0007
    seed: int
    student_number: str  # school-issued ID shown on documents
    first: str
    middle: str
    last: str
    preferred: str | None
    dob: str  # YYYY-MM-DD
    ssn: str
    phone: str
    email: str
    street: str
    city: str
    state: str
    zip: str
    school: School
    grade_level: int
    grad_year: int
    terms: list[Term]
    tests: list[TestAttempt]
    application: Application
    recommendation: Recommendation | None
    scenario: Scenario
    cumulative: dict[str, str]  # unweighted_gpa, weighted_gpa, credits_attempted, credits_earned, quality_points
    class_rank: int
    class_size: int

    def to_dict(self) -> dict:
        return asdict(self)


def q(x: Decimal, places: Decimal = Q4) -> Decimal:
    return x.quantize(places, rounding=ROUND_HALF_UP)


def letter(mark: int, scale: str) -> str:
    cuts = (90, 80, 70, 65) if scale == "ten_point" else (93, 85, 77, 70)
    return next((ltr for ltr, c in zip("ABCD", cuts) if mark >= c), "F")


def periods_for(scheme: str) -> list[str]:
    return {"semester": ["S1", "S2"], "quarter": ["Q1", "Q2", "Q3", "Q4"], "trimester": ["T1", "T2", "T3"]}[scheme]


def make_school(rng: random.Random) -> School:
    town = rng.choice(TOWNS)
    kind = rng.choice(SCHOOL_KINDS)
    person = lambda: f"{rng.choice(FIRST)} {rng.choice(LAST)}"  # noqa: E731
    return School(
        name=f"{town} {kind}", short_name=f"{town.split()[0]} {kind.split()[-1]}",
        street=f"{rng.randint(100, 9800)} {rng.choice(STREETS)} {rng.choice(STREET_KINDS)}", city=town,
        state=rng.choice(STATES), zip=f"{rng.randint(10000, 99999)}", phone=f"(555) 01{rng.randint(0, 99):02d}-{rng.randint(1000, 9999)}",
        code=f"{rng.randint(100000, 999999)}", period_scheme=rng.choice(["semester", "semester", "quarter", "trimester"]),
        scale=rng.choice(["ten_point", "ten_point", "seven_point"]), counselor=person(), principal=person(),
        registrar=person())


def _pick_courses(rng: random.Random, grade: int, cte: bool) -> list[Course]:
    offered = [c for c in CATALOG if grade in c[0]]
    chosen: list[tuple] = []
    for subj in REQUIRED.get(grade, []):
        chosen.append(rng.choice([c for c in offered if c[1] == subj]))
    pool = [c for c in offered if c not in chosen and c[1] not in REQUIRED.get(grade, [])]
    if cte and grade >= 10:
        chosen.append(rng.choice([c for c in pool if c[1] == "CTE"]))
    rng.shuffle(pool)
    for c in pool:
        if len(chosen) >= rng.randint(6, 8):
            break
        if c not in chosen and c[1] not in {x[1] for x in chosen if x[1] in {"WL", "CTE"}}:
            chosen.append(c)
    return [Course(code=f"{c[4]}{rng.randint(10, 99)}", name=c[2], abbrev=c[3], subject=c[1], level=c[5], credit=c[6])
            for c in chosen]


def _result(rng: random.Random, course: Course, ability: float, school: School, in_progress: bool) -> CourseResult:
    heads = periods_for(school.period_scheme)
    if course.credit == "0.5":  # half-credit courses run one semester-length block
        heads = heads[: max(1, len(heads) // 2)]
    graded = heads[:1] if in_progress else heads
    marks = {h: max(50, min(100, round(rng.gauss(ability, 5)))) for h in graded}
    if in_progress:
        return CourseResult(course, marks, None, None, course.credit, None, None, None)
    final = round(sum(marks.values()) / len(marks))
    ltr = letter(final, school.scale)
    att = Decimal(course.credit)
    earned = att if ltr != "F" else Decimal(0)
    pts = Decimal(LETTER_POINTS[ltr])
    wpts = pts + (LEVEL_BONUS[course.level] if ltr != "F" else 0)
    return CourseResult(course, marks, final, ltr, course.credit, str(earned), str(q(pts * att, Q2)), str(q(wpts * att, Q2)))


def _phi(z: float) -> float:
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def act_percentile(composite: int) -> int:
    """Smooth approximation of a national-norm curve. Fictional: not ACT's published norms."""
    return max(1, min(99, round(100 * _phi((composite + 0.5 - 19.5) / 5.8))))


def make_act(rng: random.Random, ability: float, date: str, location: str) -> TestAttempt:
    base = 12 + (ability - 60) * 0.55
    s = {k: max(1, min(36, round(rng.gauss(base + off, 2.5)))) for k, off in
         (("english", 0.5), ("math", -0.5), ("reading", 1.0), ("science", 0.0))}
    three = date >= "2025-09"
    subj = ["english", "math", "reading"] + ([] if three else ["science"])
    if three and rng.random() < 0.3:
        del s["science"]  # science is optional from 2025-09
    comp = int(q(Decimal(sum(s[k] for k in subj)) / len(subj), Decimal(1)))
    s["composite"] = comp
    if rng.random() < 0.25:
        s["writing"] = rng.randint(4, 11)
    return TestAttempt("ACT", date, location, s, act_percentile(comp), "3-subject" if three else "4-subject")


def make_accuplacer(rng: random.Random, ability: float, date: str, location: str) -> TestAttempt:
    tests = ["reading", "writing"] + rng.sample(["arithmetic", "qas", "aaf"], rng.randint(1, 2))
    return TestAttempt("ACCUPLACER", date, location,
                       {t: max(200, min(300, round(rng.gauss(200 + (ability - 55) * 1.6, 12)))) for t in tests})


def make_student(index: int, seed: int) -> Student:
    """Deterministic in (index, seed)."""
    rng = random.Random(f"{seed}:{index}")
    school = make_school(rng)
    grade = rng.choice([10, 11, 11, 12, 12])
    grad_year = CURRENT_YEAR + 1 + (12 - grade)
    ability = rng.gauss(88, 5.5)
    cte = rng.random() < 0.3
    first, last = rng.choice(FIRST), rng.choice(LAST)
    middle = rng.choice(FIRST)[0]
    by = grad_year - 18
    dob = f"{by}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"

    terms: list[Term] = []
    grades = ([8] if rng.random() < 0.25 else []) + list(range(9, grade + 1))
    for g in grades:
        start = CURRENT_YEAR - (grade - g)
        in_prog = g == grade
        courses = ([Course(f"ALG1{rng.randint(10, 99)}", "Algebra I", "ALG I", "MATH", "regular", "1.0")] if g == 8
                   else _pick_courses(rng, g, cte))
        results = [_result(rng, c, ability + rng.gauss(0, 3), school, in_prog) for c in courses]
        t = Term(f"{start}-{start + 1}", g, results, in_prog)
        done = [r for r in results if r.final is not None]
        if done:
            att = sum(Decimal(r.attempted) for r in done)
            t.credits_attempted = str(att)
            t.credits_earned = str(sum(Decimal(r.earned) for r in done))
            t.quality_points = str(sum(Decimal(r.quality_points) for r in done))
            t.gpa = str(q(Decimal(t.quality_points) / att)) if att else None
        terms.append(t)

    done = [r for t in terms for r in t.results if r.final is not None]
    att = sum(Decimal(r.attempted) for r in done)
    qp = sum(Decimal(r.quality_points) for r in done)
    wqp = sum(Decimal(r.weighted_points) for r in done)
    cumulative = {"unweighted_gpa": str(q(qp / att)), "weighted_gpa": str(q(wqp / att)),
                  "credits_attempted": str(att), "credits_earned": str(sum(Decimal(r.earned) for r in done)),
                  "quality_points": str(q(qp, Q2)), "weighted_quality_points": str(q(wqp, Q2))}
    class_size = rng.randint(60, 420)
    pct = _phi((float(cumulative["weighted_gpa"]) - 3.0) / 0.6)
    class_rank = 1 + int((1 - pct) * (class_size - 1))

    tests: list[TestAttempt] = []
    if rng.random() < 0.75:
        for _ in range(rng.choice([1, 1, 2, 3])):
            y, m = rng.choice([CURRENT_YEAR - 1, CURRENT_YEAR]), rng.choice(ACT_MONTHS)
            if (y, m) <= (CURRENT_YEAR, 10) and f"{y}-{m:02d}" not in {t.date for t in tests}:
                tests.append(make_act(rng, ability, f"{y}-{m:02d}", f"{school.short_name} Test Center"))
    if rng.random() < 0.4 or not tests:
        y, m = CURRENT_YEAR, rng.randint(1, 10)
        tests.append(make_accuplacer(rng, ability, f"{y}-{m:02d}", "Testing Center"))
    tests.sort(key=lambda t: t.date)

    college = rng.choice(COLLEGES)
    if cte:
        prog, code, title = rng.choice(CTE_PROGRAMS)
        courses = [(code, title, f"{rng.randint(10000, 99999)}")]
    else:
        prog = None
        courses = [(c, t, f"{rng.randint(10000, 99999)}") for c, t in rng.sample(COLLEGE_COURSES, rng.choice([1, 2, 2]))]
    reported = str(q(Decimal(cumulative["unweighted_gpa"]), Q2))
    sc = Scenario(ssn_display=rng.choices(["redacted", "masked", "blank"], [0.6, 0.3, 0.1])[0],
                  handwritten_application=rng.random() < 0.4)
    if rng.random() < 0.25:
        sc.redacted = ["student.date_of_birth", "student.phone", "student.email", "student.street_address"]
    for path, p in (("student.phone", 0.1), ("student.email", 0.15), ("application.guardian_name", 0.05),
                    ("application.term_requested", 0.04)):
        if rng.random() < p and path not in sc.redacted:
            sc.blank.append(path)
    if rng.random() < 0.15:
        kind = rng.choice(["reported_gpa", "dob", "first_name"])
        if kind == "reported_gpa":
            sc.conflicts["certification.reported_gpa"] = str(q(Decimal(reported) + Decimal(rng.choice(["0.10", "-0.10", "0.20"])), Q2))
        elif kind == "dob" and "student.date_of_birth" not in sc.redacted:
            y, m, d = dob.split("-")
            sc.conflicts["student.date_of_birth"] = f"{y}-{d}-{m}" if int(d) <= 12 and d != m else f"{y}-{m}-{int(d) % 28 + 1:02d}"
        else:
            sc.conflicts["student.first_name"] = NICK.get(first, first[:3])

    guardian_last = last if rng.random() < 0.8 else rng.choice(LAST)
    app = Application(
        program_type="cte" if cte else "academic", college=college, term_requested=rng.choice(TERMS_REQUESTED),
        courses=courses, cte_program=prog, current_grade=grade,
        guardian_name=f"{rng.choice(FIRST)} {guardian_last}", guardian_relationship=rng.choice(["Parent", "Parent", "Guardian", "Grandparent"]),
        guardian_is_college_employee=rng.random() < 0.08, student_signed=rng.random() < 0.95,
        guardian_signed=rng.random() < 0.92, signed_date=f"{CURRENT_YEAR}-{rng.randint(8, 11):02d}-{rng.randint(1, 28):02d}",
        form_revision_date=f"{rng.randint(2022, 2026)}-{rng.randint(1, 12):02d}-01", counselor_name=school.counselor,
        reported_gpa=reported, counselor_signed=rng.random() < 0.93)
    rec = None
    if rng.random() < 0.6:
        rate = lambda: rng.choices(["Excellent", "Good", "Fair", "Poor"], [5, 4, 1.5, 0.3])[0]  # noqa: E731
        rec = Recommendation(
            recommender_name=f"{rng.choice(FIRST)} {rng.choice(LAST)}",
            recommender_title=rng.choice(["English Teacher", "Mathematics Teacher", "School Counselor", "CTE Instructor"]),
            relationship=rng.choice(["Classroom teacher", "Counselor", "Club sponsor"]), years_known=rng.randint(1, 4),
            ratings={k: rate() for k in ["Academic preparation", "Motivation", "Maturity", "Time management", "Written communication"]},
            overall=rng.choices(["Highly recommend", "Recommend", "Recommend with reservations"], [5, 4, 1])[0],
            comment=rng.choice(["Consistently prepared and asks thoughtful questions.",
                                "Works well independently and meets deadlines.",
                                "Shows steady growth and responds well to feedback.",
                                "A capable student who would benefit from college coursework."]),
            signed=rng.random() < 0.95, date=f"{CURRENT_YEAR}-{rng.randint(8, 11):02d}-{rng.randint(1, 28):02d}")
    return Student(
        student_id=f"S{index:04d}", seed=seed, student_number=f"{rng.randint(1000000, 9999999)}", first=first,
        middle=middle, last=last, preferred=NICK.get(first) if rng.random() < 0.2 else None, dob=dob,
        ssn=f"000-{rng.randint(10, 99)}-{rng.randint(1000, 9999)}", phone=f"(555) 01{rng.randint(0, 99):02d}-{rng.randint(1000, 9999)}",
        email=f"{first.lower()}.{last.lower()}{rng.randint(1, 99)}@example.org",
        street=f"{rng.randint(100, 9999)} {rng.choice(STREETS)} {rng.choice(STREET_KINDS)}", city=rng.choice(TOWNS),
        state=school.state, zip=f"{rng.randint(10000, 99999)}", school=school, grade_level=grade, grad_year=grad_year,
        terms=terms, tests=tests, application=app, recommendation=rec, scenario=sc, cumulative=cumulative,
        class_rank=class_rank, class_size=class_size)
