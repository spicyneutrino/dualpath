from itertools import product
from pathlib import Path

import pytest
import yaml

from dualpath.domain import FieldValue
from dualpath.rules import RuleSet, evaluate, list_facts, load_ruleset, rule_issues, ruleset_label
from dualpath.schema import DocumentRecord, flatten

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/rules/synthetic_rules.yaml"
CTE_EXAMPLE = EXAMPLE.with_name("synthetic_cte_rules.yaml")
GPA = "fields.transcript.cumulative_gpa"
GRADE = "fields.transcript.student_grade_level"
CREDITS = "fields.transcript.total_credits"
PROGRAM = "fields.application.program_type"
CTE_PROGRAM = "fields.application.cte_program"
COURSE_1 = "fields.application.course_1_name"
COURSE_2 = "fields.application.course_2_name"
COURSE_2_CRN = "fields.application.course_2_crn"
TERM = "terms[20242025]"
ALGEBRA = f"{TERM}.courses[algebra1]"
COMPOSITE = "tests[act@2025-07].scores.composite"
APTITUDE = "tests[fictionalaptitude@202509].scores.spatial"
APTITUDE_SCALE = {"min": 0, "max": 10, "source": "FICTIONAL aptitude score guide"}


def field(path, raw=None, **kwargs):
    return FieldValue(path=path, raw=raw, state=kwargs.pop("state", "present"), **kwargs)


def rule_config(check, applies_to=None):
    return {
        "name": "Test rules",
        "notice": "FICTIONAL",
        "grade_scale": {"points": {"A": 4, "C": 2, "F": 0}, "passing_min": "C"},
        "rules": [{"id": "r", "title": "Fictional rule", "source": "Fictional citation",
                   "check": check, "applies_to": applies_to}],
    }


def ruleset(check, applies_to=None):
    return RuleSet.model_validate(rule_config(check, applies_to))


def check(kind, **kwargs):
    return {"kind": kind, **kwargs}


def result(node, *fields, applies_to=None):
    return evaluate(ruleset(node, applies_to), {f.path: f for f in fields})[0]


@pytest.mark.parametrize(("state", "flag", "outcome"), [
    ("missing", False, "unknown"), ("unreadable", False, "unknown"), ("redacted", False, "unknown"),
    ("conflicting", False, "needs_review"), ("present", True, "needs_review"), ("present", False, "met"),
])
def test_gpa_uncertainty(state, flag, outcome):
    r = result(check("min", path=GPA, minimum=3), field(GPA, "3.25", state=state, needs_review=flag))
    assert r.outcome == outcome
    assert r.inputs == [GPA]
    assert r.source == "Fictional citation"
    assert r.reason
    issues = rule_issues([r])
    assert [(i.kind, i.severity) for i in issues] == (
        [("rule_unknown", "warning")] if outcome != "met" else []
    )


def test_grade_level_and_earned_credits():
    assert result(check("grade_level_in", path=GRADE, levels=[11, 12]), field(GRADE, "11th")).outcome == "met"
    assert result(check("grade_level_in", path=GRADE, levels=[11, 12]), field(GRADE, "10")).outcome == "not_met"
    assert result(check("credits_min", path=CREDITS, minimum=12), field(CREDITS, normalized=["13", "11"])).outcome == "not_met"
    assert result(check("credits_min", path=CREDITS, minimum=12), field(CREDITS, "12")).outcome == "met"


@pytest.mark.parametrize("kind,precedence", [
    ("all_of", ("not_met", "needs_review", "unknown", "met")),
    ("any_of", ("met", "needs_review", "unknown", "not_met")),
])
@pytest.mark.parametrize("left,right", list(product(("met", "not_met", "unknown", "needs_review"), repeat=2)))
def test_kleene(kind, precedence, left, right):
    def operand(path, outcome):
        state = {"unknown": "missing", "needs_review": "conflicting"}.get(outcome, "present")
        return field(path, "2" if outcome == "met" else "0", state=state)

    r = result(check(kind, checks=[check("min", path=p, minimum=1) for p in [GPA, CREDITS]]),
               operand(GPA, left), operand(CREDITS, right))
    assert r.outcome == next(x for x in precedence if x in (left, right))
    assert r.inputs == [GPA, CREDITS]


def test_course_alias_and_completion():
    node = check("course_passed", course="ALGEBRA I")
    spec = ruleset(node).model_dump()
    spec["course_aliases"] = [["ALGEBRA I", "Algebra 1"]]
    spec = RuleSet.model_validate(spec)
    fields = {f.path: f for f in [field(f"{ALGEBRA}.name", "Algebra 1"), field(f"{ALGEBRA}.final", "92/A")]}
    assert evaluate(spec, fields)[0].outcome == "unknown"
    fields[f"{TERM}.credits_total"] = field(f"{TERM}.credits_total", "8/7")
    assert evaluate(spec, fields)[0].outcome == "met"
    fields[f"{ALGEBRA}.final"] = field(f"{ALGEBRA}.final", "F")
    assert evaluate(spec, fields)[0].outcome == "not_met"
    fields[f"{TERM}.label"] = field(f"{TERM}.label", "Fall (In Progress)")
    assert evaluate(spec, fields)[0].outcome == "unknown"
    assert list_facts(fields)[0][0].path == ALGEBRA


def test_best_attempt_and_missing_score():
    node = check("test_min", test="ACT", subject="composite", minimum=20,
                 scale={"min": 1, "max": 36, "source": "FICTIONAL example score guide"})
    new = "tests[act@202510].scores.composite"
    science = "tests[act@202510].scores.science"
    low = field(COMPOSITE, "18")
    other = field(science, "25")
    assert result(node, low).outcome == "not_met"
    assert result(node, low, other).outcome == "unknown"
    assert result(node, low, field(new, "24", needs_review=True)).outcome == "needs_review"
    r = result(node, low, field(new, "24"))
    assert r.outcome == "met"
    assert set(r.inputs) == {COMPOSITE, new}
    assert "24" in r.reason
    assert len(list_facts({f.path: f for f in [low, other]})[1]) == 2


def test_flattened_rows_and_reported_act_composite():
    record = DocumentRecord.model_validate({
        "terms": [{"school_year": "2024-2025", "credits_total": "1/1",
                   "courses": [{"name": "Algebra 1", "final": "C"}]}],
        "tests": [{"test": "ACT", "date": "2025-10", "scores": {"composite": "22"}}],
    })
    values = {path: field(path, reading.value) for path, reading in flatten(record).items()
              if reading.status == "present"}
    spec = load_ruleset(EXAMPLE)
    values[PROGRAM] = field(PROGRAM, "Academic")
    outcomes = {r.rule_id: r for r in evaluate(spec, values)}
    assert outcomes["example_academic_prerequisite"].outcome == "met"
    readiness = outcomes["example_readiness"]
    assert readiness.outcome == "met"
    assert readiness.inputs == ["tests[act@202510].scores.composite"]
    assert "22" in readiness.reason


def test_applicability():
    node = check("min", path=GPA, minimum=3)
    spec = ruleset(node, {"program_type": "cte", "cte_program": "Fictional Robotics"})
    assert evaluate(spec, {})[0].outcome == "unknown"
    assert evaluate(spec, {PROGRAM: field(PROGRAM, "unclear")})[0].outcome == "unknown"
    assert evaluate(spec, {PROGRAM: field(PROGRAM, "Academic")}) == []
    values = {f.path: f for f in [field(PROGRAM, "Career & Technical Education"),
                                  field(CTE_PROGRAM, "Fictional Robotics"), field(GPA, "3")]}
    r = evaluate(spec, values)[0]
    assert r.outcome == "met"
    assert r.inputs == [PROGRAM, CTE_PROGRAM, GPA]


def test_undocumented_test_scale_never_qualifies():
    node = check("test_min", test="Fictional Aptitude", subject="spatial", minimum=7)
    r = result(node, field(APTITUDE, "9"))
    assert r.outcome == "unknown"
    assert r.inputs == [APTITUDE]
    assert "scale" in r.reason


@pytest.mark.parametrize("raw,state,outcome", [
    ("7.5", "present", "met"), ("1", "present", "not_met"), ("10", "present", "met"),
    ("99", "present", "needs_review"), ("7,5", "present", "unknown"),
    ("9", "unreadable", "unknown"), ("9", "redacted", "unknown"),
    ("9", "conflicting", "needs_review"),
])
def test_documented_test_range_and_evidence(raw, state, outcome):
    node = check("test_min", test="Fictional Aptitude", subject="spatial", minimum=7, scale=APTITUDE_SCALE)
    assert result(node, field(APTITUDE, raw, state=state)).outcome == outcome


def test_generic_minimum_cannot_bypass_test_scale():
    with pytest.raises(ValueError, match="use test_min"):
        ruleset(check("min", path=APTITUDE, minimum=7))


def test_taken_needs_an_attempt_and_accepts_an_attempt_without_scores():
    node = check("test_taken", tests=["ACT", "Accuplacer"])
    assert result(node, field(APTITUDE, "7")).outcome == "unknown"
    attempt = "tests[accuplacer@nodate].location"
    taken = result(node, field(attempt, state="missing"))
    assert taken.outcome == "met"
    assert taken.inputs == [attempt]


def test_unverified_cut_score():
    node = check("test_min", test="Accuplacer", subject="writing")
    assert result(node, field(COMPOSITE, "18")).outcome == "not_met"
    attempt = field("tests[accuplacer@nodate].location", state="missing")
    assert result(node, attempt).outcome == "unknown"
    assert "cut score not verified" in result(node, attempt).reason
    with pytest.raises(ValueError, match="scale"):
        ruleset({**node, "scale": APTITUDE_SCALE})


@pytest.mark.parametrize(("raw", "outcome"), [
    ("Yes", "met"), ("TRUE", "met"), ("No", "not_met"), ("false", "not_met"), ("?", "unknown"),
])
def test_confirmed(raw, outcome):
    path = "fields.application.cte_accepted"
    node = check("confirmed", path=path)
    assert result(node, field(path, raw)).outcome == outcome
    assert result(node).outcome == "unknown"
    assert "acceptance is not documented" in result(node).reason


def test_per_course_minimum_grade():
    node = check("course_passed", course="Widget Assembly", minimum_grade="A")
    grade = f"{TERM}.courses[widgetassembly].final"
    credits = field(f"{TERM}.credits_total", "1/1")
    assert result(node, credits, field(grade, "C")).outcome == "not_met"
    assert result(node, credits, field(grade, "A")).outcome == "met"
    assert result(node, credits, field(grade, "95")).outcome == "unknown"
    assert result(node, credits, field(grade, "A"),
                  field(f"{TERM}.label", state="unreadable")).outcome == "unknown"


def test_minimum_grade_must_appear_on_scale():
    with pytest.raises(ValueError, match="minimum_grade"):
        ruleset(check("course_passed", course="Widget Assembly", minimum_grade="B+"))


def test_loader_rejects_active_fictional_ruleset(tmp_path):
    spec = rule_config(check("min", path=GPA, minimum=3))
    spec.update(status="active", fictional=True)
    path = tmp_path / "fictional.yaml"
    path.write_text(yaml.safe_dump(spec))
    with pytest.raises(ValueError, match="fictional"):
        load_ruleset(path)


@pytest.mark.parametrize("source", [
    "Fictional citation",
    {"document": "Fictional handbook", "retrieved_on": "2026-01-01"},
    {"document": "Fictional handbook", "page": " ", "retrieved_on": "2026-01-01"},
    {"document": "Fictional handbook", "section": "Test chapter"},
    {"document": "Fictional handbook", "section": "Test chapter", "retrieved_on": "2026-02-30"},
    {"document": " ", "section": "Test chapter", "retrieved_on": "2026-01-01"},
])
def test_loader_validates_every_active_rule_source(tmp_path, source):
    spec = rule_config(check("min", path=GPA, minimum=3))
    spec.update(status="active", fictional=False)
    valid = {"document": "Fictional handbook", "page": 5, "retrieved_on": "2026-01-01"}
    first = spec["rules"][0]
    first["source"] = valid
    spec["rules"].append(dict(first, id="other", source=source))
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(spec))
    with pytest.raises(ValueError, match="source|citation"):
        load_ruleset(path)


def test_ruleset_labels_and_structured_citations(tmp_path):
    spec = rule_config(check("min", path=GPA, minimum=3))
    spec.pop("grade_scale")
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(spec))
    draft = load_ruleset(path)
    assert (draft.status, draft.fictional) == ("draft", False)
    assert ruleset_label(draft) == "DRAFT ruleset (not verified)"
    assert evaluate(draft, {GPA: field(GPA, "3")})[0].outcome == "met"

    spec["status"] = "active"
    spec["rules"][0]["source"] = {"document": "Fictional handbook", "section": "Test chapter",
                                  "page": 5, "retrieved_on": "2026-01-01"}
    path.write_text(yaml.safe_dump(spec).replace("'2026-01-01'", "2026-01-01"))
    active = load_ruleset(path)
    assert ruleset_label(active) == "ACTIVE: Test rules"
    displayed = evaluate(active, {GPA: field(GPA, "3")})[0].source
    assert all(value in displayed for value in ("Fictional handbook", "Test chapter", "5", "2026-01-01"))
    assert ruleset_label(load_ruleset(EXAMPLE)).startswith("FICTIONAL example ruleset")


def test_active_test_scale_requires_structured_citation():
    node = check("test_min", test="Fictional Aptitude", subject="spatial", minimum=7, scale=APTITUDE_SCALE)
    spec = rule_config(check("any_of", checks=[node]))
    spec["status"] = "active"
    citation = {"document": "Fictional handbook", "section": "Test chapter", "retrieved_on": "2026-01-01"}
    spec["rules"][0]["source"] = citation
    with pytest.raises(ValueError, match="source citation for its test scale"):
        RuleSet.model_validate(spec)
    node["scale"] = dict(APTITUDE_SCALE, source=citation)
    assert evaluate(RuleSet.model_validate(spec), {APTITUDE: field(APTITUDE, "9")})[0].outcome == "met"
    node.pop("scale")
    assert evaluate(RuleSet.model_validate(spec), {APTITUDE: field(APTITUDE, "9")})[0].outcome == "unknown"


def test_test_minimum_must_be_on_scale():
    with pytest.raises(ValueError, match="within the documented scale"):
        ruleset(check("test_min", test="Fictional Aptitude", subject="spatial", minimum=12, scale=APTITUDE_SCALE))


def test_requested_course_selects_prerequisites_for_both_slots():
    spec = load_ruleset(CTE_EXAMPLE)
    course_1 = field(COURSE_1, "Fictional Automation Lab")
    course_2 = field(COURSE_2, "Fictional Fabrication Lab")
    grade = f"{TERM}.courses[widgetassembly].final"
    values = {f.path: f for f in [
        field(PROGRAM, "cte"), course_1, course_2, field(GPA, "3.5"),
        field(f"{TERM}.credits_total", "1/1"), field(grade, "C"), field(APTITUDE, "9"),
    ]}
    assert evaluate(spec, values)[0].outcome == "not_met"
    values[grade] = field(grade, "A")
    r = evaluate(spec, values)[0]
    assert r.outcome == "met"
    assert {COURSE_1, COURSE_2, grade, GPA, APTITUDE} <= set(r.inputs)
    assert "Fictional Fabrication Lab" in r.reason
    values[COURSE_1] = field(COURSE_1, "Fictional Drawing Lab")
    values[COURSE_2] = field(COURSE_2, state="not_applicable")
    assert evaluate(spec, values) == []
    values[COURSE_2] = field(COURSE_2, "Fictional Fabrication Lab", state="conflicting")
    assert evaluate(spec, values)[0].outcome == "needs_review"


@pytest.mark.parametrize("alternative", [
    field(APTITUDE, "9"), field(GPA, "3.5"), field(f"{TERM}.courses[widgetconstruction].final", "C"),
])
def test_each_requested_course_pathway_can_qualify(alternative):
    spec = load_ruleset(CTE_EXAMPLE)
    values = {f.path: f for f in [
        field(PROGRAM, "cte"), field(COURSE_1, "Fictional Automation Lab"),
        field(COURSE_2, state="not_applicable"), field(APTITUDE, "4"), field(GPA, "2.5"),
        field(f"{TERM}.credits_total", "1/1"), field(f"{TERM}.courses[widgetconstruction].final", "F"),
    ]}
    assert evaluate(spec, values)[0].outcome == "not_met"
    values[alternative.path] = alternative
    assert evaluate(spec, values)[0].outcome == "met"


@pytest.mark.parametrize("state,expected", [
    ("missing", "unknown"), ("redacted", "unknown"), ("unreadable", "unknown"),
    ("conflicting", "needs_review"), ("not_applicable", "met"),
])
def test_requested_course_with_uncertain_optional_slot(state, expected):
    spec = load_ruleset(CTE_EXAMPLE)
    values = {f.path: f for f in [
        field(PROGRAM, "cte"), field(COURSE_1, "Fictional Fabrication Lab"),
        field(COURSE_2, state=state), field(GPA, "3.5"),
        field(f"{TERM}.credits_total", "1/1"),
        field(f"{TERM}.courses[widgetassembly].final", "A"),
    ]}
    assert evaluate(spec, values)[0].outcome == expected
    if state == "not_applicable":
        values[COURSE_2_CRN] = field(COURSE_2_CRN, "12345")
        assert evaluate(spec, values)[0].outcome == "needs_review"


@pytest.mark.parametrize("source_line", ["", '  source: "  "\n'])
def test_loader_rejects_missing_or_blank_source(tmp_path, source_line):
    path = tmp_path / "bad.yaml"
    path.write_text(
        'name: Test\nnotice: FICTIONAL\ngrade_scale: {points: {A: 4}, passing_min: A}\n'
        'rules:\n- id: gpa\n  title: GPA\n'
        + source_line + '  check: {kind: min, path: fields.gpa, minimum: 2}\n'
    )
    with pytest.raises(ValueError, match="source"):
        load_ruleset(path)


@pytest.mark.parametrize("program", ["academic", "cte"])
def test_fictional_rules_end_to_end(program):
    spec = load_ruleset(EXAMPLE)
    assert "FICTIONAL" in spec.notice
    assert all("FICTIONAL" in rule.source for rule in spec.rules)
    values = {f.path: f for f in [
        field(PROGRAM, program), field(CTE_PROGRAM, "Fictional Robotics"), field(GPA, "3.5"),
        field(GRADE, "12"), field(CREDITS, "20"), field(COMPOSITE, "21"),
        field("tests[accuplacer@202511].scores.reading", "260"),
        field("tests[accuplacer@202511].scores.qas", "260"),
        field(f"{TERM}.credits_total", "8/8"), field(f"{ALGEBRA}.final", "A"),
        field(f"{TERM}.courses[roboticsfundamentals].final", "A"),
    ]}
    passing = evaluate(spec, values)
    assert len(passing) == 5
    assert {r.outcome for r in passing} == {"met"}
    values[COMPOSITE] = field(COMPOSITE, "15")
    assert {r.outcome for r in evaluate(spec, values)} == {"met"}
    values[GPA] = field(GPA, "1.0")
    failing = evaluate(spec, values)
    assert any(r.outcome == "not_met" for r in failing)
    assert rule_issues(failing) == []


def test_partner_context_course_mappings_and_lifecycle_states():
    from dualpath.domain import CourseParticipation, StudentCase

    spec = RuleSet.model_validate({
        "name": "Test rules",
        "notice": "Partner ruleset for testing",
        "institution_id": "partner-cc",
        "program_id": "dual-credit-2026",
        "version": "2026.1",
        "status": "active",
        "required_documents": ["transcript", "application_academic"],
        "grade_scale": {"points": {"A": 4, "B": 3, "C": 2, "F": 0}, "passing_min": "C"},
        "course_mappings": {"College Algebra": "MAT 1313"},
        "rules": [{
            "id": "math_prereq",
            "title": "Math prerequisite",
            "source": {"document": "Partner Catalog", "section": "Dual Credit", "retrieved_on": "2026-11-21"},
            "check": {"kind": "course_passed", "course": "MAT 1313"},
        }],
    })
    assert ruleset_label(spec) == "ACTIVE: Test rules v2026.1 [partner-cc]"
    values = {
        f"{TERM}.credits_total": field(f"{TERM}.credits_total", "4/4"),
        f"{TERM}.courses[collegealgebra].name": field(f"{TERM}.courses[collegealgebra].name", "College Algebra"),
        f"{TERM}.courses[collegealgebra].final": field(f"{TERM}.courses[collegealgebra].final", "B"),
    }
    assert evaluate(spec, values)[0].outcome == "met"

    # Participation lifecycle stays distinct from case approval status.
    states = ("applied", "eligible", "enrolled", "in_progress", "completed", "credit_confirmed")
    case = StudentCase(
        id="c1", extraction_mode="real", status="approved",
        institution_id="partner-cc", program_id="dual-credit-2026", rule_version="2026.1",
        participations=[CourseParticipation(course_id=f"C{i}", status=s) for i, s in enumerate(states)],
    )
    assert [p.status for p in case.participations] == list(states)

