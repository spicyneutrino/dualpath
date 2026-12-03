"""Evaluate cited rules over reconciled packet fields."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from .domain import FieldValue, Issue, Outcome, RuleResult
from .normalize import normalize
from .schema import FieldType, norm_key

Nonblank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Threshold = Annotated[Decimal, Field(allow_inf_nan=False)]


class _RuleModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Citation(_RuleModel):
    document: Nonblank
    section: Nonblank | None = None
    page: Nonblank | Annotated[int, Field(strict=True, gt=0)] | None = None
    retrieved_on: date

    @field_validator("retrieved_on", mode="before")
    @classmethod
    def validate_date(cls, value: Any) -> Any:
        if type(value) is date or (isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)):
            return value
        raise ValueError("retrieved_on must be a date in YYYY-MM-DD format")

    @model_validator(mode="after")
    def validate_locator(self) -> Citation:
        if self.section is None and self.page is None:
            raise ValueError("citation needs a section or page")
        return self

    def display(self) -> str:
        parts = [self.document]
        if self.section is not None:
            parts.append(self.section)
        if self.page is not None:
            parts.append(f"p. {self.page}")
        parts.append(f"retrieved {self.retrieved_on}")
        return ", ".join(parts)


class NumericBands(_RuleModel):
    provisional: bool = Field(strict=True)
    source: Citation | Nonblank
    bands: dict[Nonblank, Threshold] = Field(min_length=1)


class GradeScale(_RuleModel):
    points: dict[Nonblank, Threshold]
    passing_min: Nonblank
    numeric_bands: NumericBands | None = None

    @model_validator(mode="after")
    def validate_grade_scale(self) -> GradeScale:
        keys = [key.upper() for key in self.points]
        if len(set(keys)) != len(keys) or self.passing_min.upper() not in keys:
            raise ValueError("grade_scale needs unique grades and a passing_min listed in points")
        if self.numeric_bands is not None:
            bands = self.numeric_bands.bands
            grades = {letter.upper() for letter in bands}
            if len(grades) != len(bands) or not grades.issubset(keys):
                raise ValueError("numeric_bands.bands must use distinct grades from points")
            if len(set(bands.values())) != len(bands):
                raise ValueError("numeric_bands.bands must have distinct lower bounds")
        return self


class Minimum(_RuleModel):
    kind: Literal["min", "credits_min"]
    path: Nonblank
    minimum: Threshold


class GradeLevel(_RuleModel):
    kind: Literal["grade_level_in"]
    path: Nonblank
    levels: list[int] = Field(min_length=1)


class ScoreScale(_RuleModel):
    min: Threshold
    max: Threshold
    source: Citation | Nonblank


class TestMinimum(_RuleModel):
    kind: Literal["test_min"]
    test: Nonblank
    subject: Nonblank | None = None  # required with a minimum; an unverified (null) minimum checks only that the test exists
    minimum: Threshold | None = None
    scale: ScoreScale | None = None

    @model_validator(mode="after")
    def validate_score_range(self) -> TestMinimum:
        if self.minimum is not None and self.subject is None:
            raise ValueError("test_min with a minimum needs a subject")
        if self.scale is not None:
            if self.minimum is None:
                raise ValueError("test_min with an unverified minimum cannot specify a scale")
            if not self.scale.min <= self.minimum <= self.scale.max:
                raise ValueError("test minimum must fall within the documented scale")
        return self


class TestTaken(_RuleModel):
    kind: Literal["test_taken"]
    tests: list[Nonblank] = Field(min_length=1)


class Confirmed(_RuleModel):
    kind: Literal["confirmed"]
    path: Nonblank


class CoursePassed(_RuleModel):
    kind: Literal["course_passed"]
    course: Nonblank
    minimum_grade: Nonblank | None = None


class CheckGroup(_RuleModel):
    kind: Literal["all_of", "any_of"]
    checks: list[Check] = Field(min_length=1)


Check = Annotated[
    Minimum | GradeLevel | TestMinimum | TestTaken | Confirmed | CoursePassed | CheckGroup,
    Field(discriminator="kind"),
]


class Applicability(_RuleModel):
    program_type: Literal["academic", "cte"] | None = None
    cte_program: Nonblank | None = None

    @model_validator(mode="after")
    def validate_program(self) -> Applicability:
        if self.cte_program and self.program_type == "academic":
            raise ValueError("cte_program can only scope a CTE rule")
        return self


class Rule(_RuleModel):
    id: Nonblank
    title: Nonblank
    source: Citation | Nonblank
    applies_to: Applicability | None = None
    check: Check | None = None
    prerequisites: dict[Nonblank, Annotated[list[Check], Field(min_length=1)]] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_body(self) -> Rule:
        if (self.check is None) == (self.prerequisites is None):
            raise ValueError("a rule needs exactly one of check or prerequisites")
        if self.prerequisites is not None:
            keys = {norm_key(course) for course in self.prerequisites}
            if "" in keys or len(keys) != len(self.prerequisites):
                raise ValueError("prerequisite course names need distinct nonempty normalized keys")
        return self


def _check_nodes(check: Check):
    if isinstance(check, CheckGroup):
        for child in check.checks:
            yield from _check_nodes(child)
    else:
        yield check


def _validate_check(check: Check, label: str, status: str, grade_scale: GradeScale | None) -> None:
    for node in _check_nodes(check):
        if isinstance(node, TestMinimum) and node.scale is not None:
            if status == "active" and not isinstance(node.scale.source, Citation):
                raise ValueError(f"active {label} needs a structured source citation for its test scale")
        elif isinstance(node, CoursePassed):
            if grade_scale is None:
                raise ValueError(f"{label} needs a grade_scale for course_passed")
            grades = {grade.upper() for grade in grade_scale.points}
            if node.minimum_grade is not None and node.minimum_grade.upper() not in grades:
                raise ValueError(f"{label} has a minimum_grade missing from grade_scale.points")
        elif isinstance(node, (Minimum, GradeLevel)) and node.path.startswith("tests["):
            raise ValueError(f"{label} must use test_min for test scores")


class RuleSet(_RuleModel):
    name: Nonblank
    notice: Nonblank
    institution_id: Nonblank | None = None
    program_id: Nonblank | None = None
    version: Nonblank | None = None
    status: Literal["draft", "active"] = "draft"
    fictional: bool = Field(default=False, strict=True)
    required_documents: list[Nonblank] = Field(default_factory=list)
    grade_scale: GradeScale | None = None
    course_aliases: list[Annotated[list[Nonblank], Field(min_length=2)]] = Field(default_factory=list)
    course_mappings: dict[Nonblank, Nonblank] = Field(default_factory=dict)
    rules: list[Rule] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_keys(self) -> RuleSet:
        if len({rule.id for rule in self.rules}) != len(self.rules):
            raise ValueError("rule ids must be unique")
        seen = set()
        for group in self.course_aliases:
            keys = {norm_key(name) for name in group}
            if "" in keys or keys & seen:
                raise ValueError("course_aliases must contain nonempty names in disjoint groups")
            seen.update(keys)
        return self

    @model_validator(mode="after")
    def validate_checks(self) -> RuleSet:
        if self.status == "active" and self.fictional:
            raise ValueError("a fictional ruleset cannot be active")
        for rule in self.rules:
            if self.status == "active" and not isinstance(rule.source, Citation):
                raise ValueError(f"active rule {rule.id} needs a structured source citation")
            checks = [rule.check] if rule.check is not None else [
                node for nodes in (rule.prerequisites or {}).values() for node in nodes
            ]
            for check in checks:
                _validate_check(check, f"rule {rule.id}", self.status, self.grade_scale)
        return self


def load_ruleset(path: str | Path) -> RuleSet:
    try:
        return RuleSet.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"Invalid rules file {path}: {exc}") from exc


def ruleset_label(ruleset: RuleSet) -> str:
    if ruleset.fictional:
        return "FICTIONAL example ruleset (not an institutional requirement)"
    if ruleset.status == "draft":
        return "DRAFT ruleset (not verified)"
    parts = [f"ACTIVE: {ruleset.name}"]
    if ruleset.version:
        parts.append(f"v{ruleset.version}")
    if ruleset.institution_id:
        parts.append(f"[{ruleset.institution_id}]")
    return " ".join(parts)


class CourseFact(NamedTuple):
    path: str
    term_path: str
    course_key: str


class TestAttempt(NamedTuple):
    path: str
    test_key: str
    score_paths: dict[str, str]


_COURSE_PATH = re.compile(r"(terms\[[^\]]+\])\.courses\[([^\]]+)\]\..+")
_TEST_PATH = re.compile(r"(tests\[([^@\]]+)@[^\]]+\])\.(?:scores\.(.+)|location)")
_SCORE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
_COURSE_1 = "fields.application.course_1_name"
_COURSE_2 = "fields.application.course_2_name"
_COURSE_2_CRN = "fields.application.course_2_crn"


def list_facts(values: dict[str, FieldValue]) -> tuple[list[CourseFact], list[TestAttempt]]:
    """Index course rows and test attempts, including attempts with missing scores."""
    courses: dict[str, CourseFact] = {}
    attempts: dict[str, TestAttempt] = {}
    for path in sorted(values):
        if match := _COURSE_PATH.fullmatch(path):
            term, key = match.groups()
            base = f"{term}.courses[{key}]"
            courses[base] = CourseFact(base, term, key.split("#", 1)[0])
        elif match := _TEST_PATH.fullmatch(path):
            base, test, subject = match.groups()
            attempt = attempts.setdefault(base, TestAttempt(base, norm_key(test), {}))
            if subject is not None:
                attempt.score_paths[subject] = path
    return list(courses.values()), list(attempts.values())


class _Finding(NamedTuple):
    outcome: Outcome
    reason: str
    inputs: list[str]


def _read(values: dict[str, FieldValue], path: str) -> tuple[_Finding | None, Any]:
    field = values.get(path)
    if field is not None:
        if field.state == "conflicting" or field.needs_review:
            return _Finding("needs_review", f"{path} needs review", [path]), None
        if field.state == "present":
            return None, field.raw if field.raw is not None else field.normalized
        return _Finding("unknown", f"{path} is {field.state.replace('_', ' ')}", [path]), None
    return _Finding("unknown", f"{path} is missing", [path]), None


def _parse(value: Any, kind: FieldType) -> Any:
    if isinstance(value, bool):
        return None
    if kind in ("mark", "credit") and isinstance(value, (tuple, list)):
        return value if len(value) == 2 else None
    return normalize(str(value), kind) if value is not None else None


def _earned_credit(value: Any) -> Decimal | None:
    credit = _parse(value, "credit")
    if credit is None:
        return None
    return _parse(credit[1] if credit[1] is not None else credit[0], "decimal")


def _combine(kind: Literal["all_of", "any_of"], findings: list[_Finding]) -> _Finding:
    priority = (("not_met", "needs_review", "unknown", "met") if kind == "all_of"
                else ("met", "needs_review", "unknown", "not_met"))
    inputs = list(dict.fromkeys(path for finding in findings for path in finding.inputs))
    for outcome in priority:
        reasons = [finding.reason for finding in findings if finding.outcome == outcome]
        if reasons:
            return _Finding(outcome, ". ".join(reasons), inputs)


def _minimum(path: str, value: Decimal | int | None, minimum: Decimal) -> _Finding:
    if value is None:
        return _Finding("unknown", f"{path} has no readable number", [path])
    if value >= minimum:
        return _Finding("met", f"{path} is {value}, meeting the minimum of {minimum}", [path])
    return _Finding("not_met", f"{path} is {value}, below the minimum of {minimum}", [path])


def _attempt_inputs(attempts: list[TestAttempt]) -> list[str]:
    return [path for attempt in attempts for path in (attempt.score_paths.values() or [f"{attempt.path}.location"])]


def _test_taken(node: TestTaken, attempts: list[TestAttempt]) -> _Finding:
    keys = {norm_key(test) for test in node.tests}
    matching = [attempt for attempt in attempts if attempt.test_key in keys]
    names = " or ".join(node.tests)
    if matching:
        return _Finding("met", f"{names} attempt on file", _attempt_inputs(matching))
    return _Finding("unknown", f"No {names} attempt on file", [])


def _test_min(node: TestMinimum, attempts: list[TestAttempt], values: dict[str, FieldValue]) -> _Finding:
    matching = [attempt for attempt in attempts if attempt.test_key == norm_key(node.test)]
    if node.minimum is None:
        if matching:
            return _Finding("unknown", f"{node.test} on file. Course-specific cut score not verified",
                            _attempt_inputs(matching))
        return _Finding("not_met", f"No {node.test} attempt", [])
    checks = []
    scores = []
    inputs = []
    assert node.subject is not None
    subject = node.subject.lower()
    missing_scale = f"No documented numeric scale for {node.test} {node.subject}"
    for attempt in matching:
        path = attempt.score_paths.get(subject, f"{attempt.path}.scores.{subject}")
        inputs.append(path)
        problem, value = _read(values, path)
        text = str(value).strip()
        if problem:
            checks.append(problem)
        elif node.scale is None:
            checks.append(_Finding("unknown", missing_scale, [path]))
        elif not _SCORE.fullmatch(text):
            checks.append(_minimum(path, None, node.minimum))
        else:
            score = Decimal(text)
            if node.scale.min <= score <= node.scale.max:
                scores.append((score, path))
            else:
                checks.append(_Finding("needs_review", f"{path} is outside the documented score scale", [path]))
    if scores:
        best, path = max(scores)
        checks.append(_minimum(path, best, node.minimum))
    if not checks:
        reason = missing_scale if node.scale is None else f"No {node.test} attempt was found for {node.subject}"
        return _Finding("unknown", reason, [])
    return _combine("any_of", checks)._replace(inputs=inputs)


def _course_result(path: str, term: str, scale: GradeScale, minimum_grade: str,
                   values: dict[str, FieldValue]) -> _Finding:
    label_path = f"{term}.label"
    if label_path in values:
        problem, label = _read(values, label_path)
        if problem and (problem.outcome == "needs_review" or values[label_path].state in ("redacted", "unreadable")):
            return problem
        if "inprogress" in norm_key(label if isinstance(label, str) else None):
            return _Finding("unknown", f"{label_path} says the term is in progress", [label_path])
    inputs = [label_path] if label_path in values else []
    credit_path = f"{term}.credits_total"
    credit_problem, credits = _read(values, credit_path)
    final_path = f"{path}.final"
    final_problem, value = _read(values, final_path)
    inputs.extend([credit_path, final_path])
    for problem in (credit_problem, final_problem):
        if problem and problem.outcome == "needs_review":
            return problem._replace(inputs=inputs)
    if credit_problem or _earned_credit(credits) is None:
        reason = f"Completion of {term} is unconfirmed"
        if credit_problem:
            reason = f"{reason}. {credit_problem.reason}"
        return _Finding("unknown", reason, inputs)
    if final_problem:
        return final_problem._replace(inputs=inputs)
    mark = _parse(value, "mark")
    points = {grade.upper(): points for grade, points in scale.points.items()}
    number, letter = mark if mark else (None, None)
    conversion = ""
    if letter is None and scale.numeric_bands is not None:
        numeric_bands = scale.numeric_bands
        numeric = _parse(number, "decimal")
        if numeric is not None:
            qualifying = [(cutoff, grade) for grade, cutoff in numeric_bands.bands.items() if numeric >= cutoff]
            if qualifying:
                _, letter = max(qualifying)
                status = "provisional conversion" if numeric_bands.provisional else "numeric conversion"
                conversion = f"{number} ({status} to {letter})"
    if not isinstance(letter, str) or letter.upper() not in points:
        return _Finding("unknown", f"{final_path} has no final grade on the configured scale", inputs)
    if points[letter.upper()] >= points[minimum_grade]:
        return _Finding("met", f"{final_path} is {conversion or letter}, meeting the minimum grade of {minimum_grade}",
                        inputs)
    return _Finding("not_met", f"{final_path} is {conversion or letter}, below the minimum grade of {minimum_grade}",
                    inputs)


def _course_keys(name: str, ruleset: RuleSet) -> set[str]:
    key = norm_key(name)
    aliases = {key}
    for group in ruleset.course_aliases:
        group_keys = {norm_key(name) for name in group}
        if key in group_keys:
            aliases |= group_keys
    pairs = [(norm_key(src), norm_key(partner)) for src, partner in ruleset.course_mappings.items()]
    aliases |= {partner for src, partner in pairs if src in aliases}
    for src, partner in pairs:
        pair = {src, partner}
        if aliases & pair:
            aliases |= pair
    return aliases


def _course_name(course: CourseFact, values: dict[str, FieldValue]) -> tuple[_Finding | None, str]:
    path = f"{course.path}.name"
    if path not in values:
        return None, course.course_key
    problem, value = _read(values, path)
    name = value if isinstance(value, str) else ""
    if problem or not norm_key(name):
        return problem or _Finding("unknown", f"{path} has no readable course name", [path]), ""
    return None, name


def _course_passed(node: CoursePassed, ruleset: RuleSet, courses: list[CourseFact],
                   values: dict[str, FieldValue]) -> _Finding:
    scale = ruleset.grade_scale
    assert scale is not None
    minimum_grade = (node.minimum_grade or scale.passing_min).upper()
    aliases = _course_keys(node.course, ruleset)
    findings = []
    names_read = []
    for course in courses:
        name_path = f"{course.path}.name"
        if name_path in values:
            names_read.append(name_path)
        problem, name = _course_name(course, values)
        if problem:
            findings.append(problem)
        elif norm_key(name) in aliases:
            findings.append(_course_result(course.path, course.term_path, scale, minimum_grade, values))
    combined = (_combine("any_of", findings) if findings
                else _Finding("unknown", f"No course row was found for {node.course}", []))
    reason = combined.reason
    if combined.outcome in ("unknown", "needs_review"):
        reason = f"{reason}. {node.course} requires a minimum grade of {minimum_grade}"
    return combined._replace(reason=reason, inputs=list(dict.fromkeys([*names_read, *combined.inputs])))


def _evaluate_check(node: Check, ruleset: RuleSet, values: dict[str, FieldValue],
                    courses: list[CourseFact], attempts: list[TestAttempt]) -> _Finding:
    if isinstance(node, CheckGroup):
        return _combine(node.kind, [_evaluate_check(child, ruleset, values, courses, attempts) for child in node.checks])
    if isinstance(node, TestMinimum):
        return _test_min(node, attempts, values)
    if isinstance(node, TestTaken):
        return _test_taken(node, attempts)
    if isinstance(node, CoursePassed):
        return _course_passed(node, ruleset, courses, values)

    problem, value = _read(values, node.path)
    if isinstance(node, Confirmed):
        if problem and problem.outcome == "needs_review":
            return problem
        confirmed = value if isinstance(value, bool) else _parse(value, "bool")
        label = "CTE class acceptance" if node.path == "fields.application.cte_accepted" else node.path
        if confirmed is None:
            return _Finding("unknown", f"{label} is not documented", [node.path])
        if confirmed:
            return _Finding("met", f"{label} is confirmed", [node.path])
        return _Finding("not_met", f"{label} is recorded as no", [node.path])
    if problem:
        return problem
    if isinstance(node, GradeLevel):
        grade = _parse(value, "integer")
        if grade is None:
            return _Finding("unknown", f"{node.path} has no readable grade level", [node.path])
        allowed = ", ".join(str(level) for level in node.levels)
        outcome = "met" if grade in node.levels else "not_met"
        return _Finding(outcome, f"{node.path} is grade {grade}. Eligible grades are {allowed}", [node.path])
    number = _earned_credit(value) if node.kind == "credits_min" else _parse(value, "decimal")
    return _minimum(node.path, number, node.minimum)


_PROGRAM_KEYS = {"academic": "academic", "cte": "cte", "careertechnicaleducation": "cte",
                 "careerandtechnicaleducation": "cte"}


def _applicability(scope: Applicability, values: dict[str, FieldValue]) -> _Finding:
    inputs = []
    expected = {"program_type": scope.program_type or ("cte" if scope.cte_program else None),
                "cte_program": scope.cte_program}
    for key, required in expected.items():
        if required is None:
            continue
        path = f"fields.application.{key}"
        inputs.append(path)
        problem, value = _read(values, path)
        if problem:
            return problem._replace(inputs=inputs)
        actual = norm_key(value) if isinstance(value, str) else ""
        if key == "program_type":
            actual = _PROGRAM_KEYS.get(actual)
        if not actual:
            return _Finding("unknown", f"{path} could not be identified", inputs)
        if actual != norm_key(required):
            return _Finding("not_met", f"{path} is outside the rule's scope", inputs)
    return _Finding("met", "", inputs)


def _requested_prerequisites(prerequisites: dict[str, list[Check]], ruleset: RuleSet, values: dict[str, FieldValue],
                             courses: list[CourseFact], attempts: list[TestAttempt]) -> _Finding | None:
    by_course = {norm_key(course): (course, checks) for course, checks in prerequisites.items()}
    findings = []
    inputs = [_COURSE_1, _COURSE_2]
    for path in (_COURSE_1, _COURSE_2):
        problem, value = _read(values, path)
        if (problem and problem.outcome == "unknown" and path == _COURSE_2
                and path in values and values[path].state == "not_applicable"):
            crn = values.get(_COURSE_2_CRN)
            inputs.append(_COURSE_2_CRN)
            if crn and (crn.needs_review or crn.state in ("present", "conflicting")):
                findings.append(_Finding("needs_review", f"{_COURSE_2_CRN} needs review", [_COURSE_2_CRN]))
            elif crn and crn.state in ("redacted", "unreadable"):
                findings.append(_Finding("unknown", f"{_COURSE_2_CRN} is {crn.state}", [_COURSE_2_CRN]))
            continue
        if problem:
            findings.append(problem)
            continue
        key = norm_key(value) if isinstance(value, str) else ""
        if not key:
            findings.append(_Finding("unknown", f"{path} has no readable course name", [path]))
        elif key in by_course:
            course, checks = by_course[key]
            finding = _combine("all_of", [_evaluate_check(node, ruleset, values, courses, attempts) for node in checks])
            findings.append(finding._replace(reason=f"{course}: {finding.reason}"))
    if not findings:
        return None
    finding = _combine("all_of", findings)
    return finding._replace(inputs=list(dict.fromkeys([*inputs, *finding.inputs])))


def evaluate(ruleset: RuleSet, values: dict[str, FieldValue]) -> list[RuleResult]:
    """Evaluate applicable rules. Omit rules whose scope is known to exclude the student."""
    courses, attempts = list_facts(values)
    results = []
    for rule in ruleset.rules:
        scope = _applicability(rule.applies_to, values) if rule.applies_to else _Finding("met", "", [])
        if scope.outcome == "not_met":
            continue
        finding = scope
        if scope.outcome == "met":
            if rule.check is not None:
                finding = _evaluate_check(rule.check, ruleset, values, courses, attempts)
            else:
                assert rule.prerequisites is not None
                finding = _requested_prerequisites(rule.prerequisites, ruleset, values, courses, attempts)
                if finding is None:
                    continue
        inputs = list(dict.fromkeys([*scope.inputs, *finding.inputs]))
        source = rule.source.display() if isinstance(rule.source, Citation) else rule.source
        results.append(RuleResult(rule_id=rule.id, title=rule.title, source=source,
                                  outcome=finding.outcome, reason=finding.reason, inputs=inputs))
    return results


def rule_issues(results: list[RuleResult]) -> list[Issue]:
    return [Issue(kind="rule_unknown", message=f"{result.title}: {result.reason}")
            for result in results if result.outcome in ("unknown", "needs_review")]
