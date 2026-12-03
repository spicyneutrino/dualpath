import shutil
from pathlib import Path

import pytest
import yaml

from dualpath.courses import course_eligibility, load_course_configs
from dualpath.domain import FieldValue
from dualpath.schema import norm_key

ROOT = Path(__file__).resolve().parents[1] / "examples/courses"
TERM = "terms[20252026]"
GPA = "fields.transcript.cumulative_gpa"
GRADE = "fields.transcript.student_grade_level"
ACCEPTED = "fields.application.cte_accepted"
ENGLISH = "tests[act@2026-04].scores.english"
ACCUPLACER = "tests[accuplacer@2026-04].location"


def values_for(*, name="Composition I", grade="A", gpa="3.0", english="17", accepted="Yes",
               term="Grade 11", accuplacer=False):
    readings = {
        GPA: gpa, GRADE: "11", ACCEPTED: accepted, "fields.application.program_type": "cte",
        f"{TERM}.label": term, f"{TERM}.credits_total": "1/1",
    }
    if english is not None:
        readings.update({ENGLISH: english, "tests[act@2026-04].scores.math": "19",
                         "tests[act@2026-04].scores.composite": "20"})
    if name is not None:
        base = f"{TERM}.courses[{norm_key(name)}]"
        readings.update({f"{base}.name": name, f"{base}.final": grade})
    if accuplacer:
        readings[ACCUPLACER] = "Testing center"
    return {path: FieldValue(path=path, raw=raw, state="present")
            for path, raw in readings.items() if raw is not None}


@pytest.fixture
def config():
    return load_course_configs(ROOT)["sample-high"]


def test_eligible_standing_sections_and_order(config):
    result = course_eligibility(config, values_for()).model_dump(mode="json")
    assert set(result) == {"configured", "institution_id", "school_id", "term", "terms", "versions",
                           "notice", "programs", "courses"}
    assert result["configured"] is True
    assert (result["institution_id"], result["school_id"]) == ("example-cc", "sample-high")
    assert result["term"] == {"id": "2027SP", "label": "Spring 2027", "starts": "2027-01-11", "ends": "2027-05-05"}
    assert result["terms"] == [{"id": "2027SP", "label": "Spring 2027"}]
    assert result["versions"] == {
        "rules": "FICTIONAL example ruleset (not an institutional requirement)",
        "catalog": "2027sp-example-1", "crosswalk": "2027sp-example-crosswalk-1", "offerings": "2027SP",
    }
    assert [(program["program_type"], program["status"]) for program in result["programs"]] == [
        ("academic", "eligible"), ("cte", "eligible"),
    ]
    courses = result["courses"]
    assert [course["code"] for course in courses] == [
        "WRT 101", "WRT 102", "QNT 104", "LNG 109", "COM 103", "BHV 118", "LFS 106", "HST 121",
    ]
    assert {course["status"] for course in courses} == {"eligible"}
    assert [course["offered"] for course in courses] == [True] * 6 + [False] * 2
    assert courses[1]["sections"] == [{"crn": "80002", "delivery": "At school"},
                                      {"crn": "80003", "delivery": "Online"}]
    assert courses[1]["crosswalk"] == [{
        "msis_code": "990902", "state_name": "Dual Credit Composition II", "basis": "state_msis",
        "school_names": [], "provisional_aliases": [],
    }]
    assert courses[6]["sections"] == []
    assert {req["category"] for req in courses[4]["requirements"]} == {"program"}
    prereq = courses[1]["requirements"][-1]
    assert set(prereq) == {"id", "title", "category", "outcome", "reason", "evidence", "inputs",
                           "source", "provisional", "assumption"}
    assert prereq["category"] == "prerequisite"
    assert prereq["provisional"] is True
    assert prereq["assumption"]


@pytest.mark.parametrize(("raw", "gpa", "academic", "cte"), [
    ("Yes", "2.9", "not_eligible", "eligible"),
    (None, "3.0", "eligible", "needs_verification"),
    ("No", "3.0", "eligible", "not_eligible"),
])
def test_program_standing_is_independent(config, raw, gpa, academic, cte):
    result = course_eligibility(config, values_for(accepted=raw, gpa=gpa))
    assert [(program.program_type, program.status) for program in result.programs] == [
        ("academic", academic), ("cte", cte),
    ]
    assert {course.status for course in result.courses} == {academic}


@pytest.mark.parametrize(("english", "accuplacer", "status", "outcome", "reason"), [
    ("16", False, "not_eligible", "not_met", "below the minimum of 17"),
    ("16", True, "needs_verification", "unknown", "cut score not verified"),
    (None, False, "needs_verification", "unknown", "No ACT attempt"),
    (None, True, "needs_verification", "unknown", "cut score not verified"),
    ("17", True, "eligible", "met", "meeting the minimum of 17"),
])
def test_english_placement(config, english, accuplacer, status, outcome, reason):
    result = course_eligibility(config, values_for(english=english, accuplacer=accuplacer))
    courses = {course.code: course for course in result.courses}
    writing = courses["WRT 101"]
    assert writing.status == status
    placement = writing.requirements[-1]
    assert (placement.category, placement.outcome) == ("placement", outcome)
    assert reason in placement.reason
    # "Just ACT": an ACT attempt meets it; ACCUPLACER alone has no verified equivalent.
    assert courses["LNG 109"].status == ("needs_verification" if english is None else "eligible")


@pytest.mark.parametrize(("name", "grade", "term", "status", "outcome", "phrase"), [
    ("Composition I", "A", "Grade 11", "eligible", "met", "is A"),
    ("Comp I DC", "A", "Grade 11", "eligible", "met", "is A"),
    ("DC Writing 1", "A", "Grade 11", "eligible", "met", "is A"),
    ("990901", "A", "Grade 11", "eligible", "met", "is A"),
    ("Dual Credit Composition I", "A", "Grade 11", "eligible", "met", "is A"),
    ("Composition I", "85", "Grade 11", "eligible", "met", "provisional conversion to B"),
    ("Composition I", "D", "Grade 11", "not_eligible", "not_met", "is D"),
    ("Composition I", "A", "Grade 11 (In Progress)", "needs_verification", "unknown", "term is in progress"),
    (None, None, "Grade 11", "needs_verification", "unknown", "No course row"),
    ("English IV", "A", "Grade 11", "needs_verification", "unknown", "No course row"),
])
def test_composition_prerequisite(config, name, grade, term, status, outcome, phrase):
    result = course_eligibility(config, values_for(name=name, grade=grade, term=term))
    composition = next(course for course in result.courses if course.code == "WRT 102")
    assert composition.status == status
    requirement = composition.requirements[-1]
    assert requirement.outcome == outcome
    assert phrase in requirement.reason
    assert "minimum grade of C" in requirement.reason
    expected_history = [] if name in (None, "English IV") else [{
        "path": f"{TERM}.courses[{norm_key(name)}]", "term": term,
        "name": name, "final": grade, "matched_as": "WRT 101",
    }]
    assert [row.model_dump() for row in composition.history] == expected_history


def test_term_selection_uses_the_most_recent_start_and_accepts_term_ids(tmp_path):
    root = shutil.copytree(ROOT, tmp_path / "courses")
    spring_path = next(root.rglob("offerings-2027sp.yaml"))
    fall = yaml.safe_load(spring_path.read_text())
    fall["term"] = {"id": "2027FA", "label": "Fall 2027", "starts": "2027-08-01", "ends": "2027-12-01"}
    fall["sections"] = []
    spring_path.with_name("offerings-2027fa.yaml").write_text(yaml.safe_dump(fall))
    config = load_course_configs(root)["sample-high"]
    default = course_eligibility(config, values_for())
    assert default.term.id == "2027FA"
    assert [term.id for term in default.terms] == ["2027FA", "2027SP"]
    assert all(not course.offered for course in default.courses)
    assert course_eligibility(config, values_for(), term="2027sp").courses[0].offered
    with pytest.raises(ValueError, match="Unknown course term"):
        course_eligibility(config, values_for(), term="unknown")


@pytest.mark.parametrize(("filename", "field", "entry"), [
    ("catalog.yaml", ("courses", 1, "requirements", 0, "check", "minimum_grade"), "writing_prerequisite"),
    ("crosswalk.yaml", ("mappings", 0, "college_code"), r"mappings\[0\]"),
    ("offerings-2027sp.yaml", ("sections", 0, "course"), r"sections\[0\]"),
    ("rules.yaml", ("rules", 0, "check", "kind"), r"rules\.0\.check"),
])
def test_invalid_config_reports_file_and_entry(tmp_path, filename, field, entry):
    root = shutil.copytree(ROOT, tmp_path / "courses")
    path = next(root.rglob(filename))
    data = yaml.safe_load(path.read_text())
    row = data
    for key in field[:-1]:
        row = row[key]
    row[field[-1]] = "unknown"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match=entry) as error:
        load_course_configs(root)
    assert str(path) in str(error.value)


def accuplacer_only():
    return {path: value for path, value in values_for(english=None, accuplacer=True).items()
            if not path.startswith("tests[act@")}


def test_accuplacer_only_meets_program_testing_but_never_course_placement(config):
    result = course_eligibility(config, accuplacer_only())
    academic = next(program for program in result.programs if program.program_type == "academic")
    testing = [req for req in academic.requirements if "ACCUPLACER" in req.reason or "ACT" in req.title]
    assert academic.status == "eligible"
    assert testing and {req.outcome for req in testing} == {"met"}
    placement_courses = [course for course in result.courses
                         if any(req.category == "placement" for req in course.requirements)]
    assert placement_courses
    for course in placement_courses:
        assert course.status == "needs_verification", course.code
        assert all(req.outcome != "met" for req in course.requirements if req.category == "placement"), course.code


def test_act_below_cutoff_with_accuplacer_is_needs_verification_not_eligible(config):
    courses = {c.code: c for c in course_eligibility(config, values_for(english="16", accuplacer=True)).courses}
    assert courses["WRT 101"].status == "needs_verification"


def test_explanations_use_counselor_labels_and_keep_paths_for_debugging(config):
    result = course_eligibility(config, values_for(english="16"))
    writing = {c.code: c for c in result.courses}["WRT 101"]
    placement = writing.requirements[-1]
    assert "tests[" not in placement.reason and "ACT English (2026-04) is 16" in placement.reason
    assert {"label": "ACT English (2026-04)", "value": "16", "path": ENGLISH} in [
        e.model_dump() for e in placement.evidence]
    assert ENGLISH in placement.inputs
    gpa = next(r for r in result.programs[0].requirements if GPA in r.inputs)
    assert gpa.reason.startswith("High school GPA is 3.0") and "fields." not in gpa.reason
    prereq = {c.code: c for c in result.courses}["WRT 102"].requirements[-1]
    assert "Composition I final grade (Grade 11)" in prereq.reason and "terms[" not in prereq.reason
