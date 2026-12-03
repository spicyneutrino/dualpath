"""Load school course catalogs and evaluate eligibility against reconciled evidence."""

from __future__ import annotations

import re

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from .domain import FieldValue, Outcome
from .rules import (
    Check, Citation, CoursePassed, GradeScale, Nonblank, Rule, RuleSet, TestMinimum, TestTaken,
    _check_nodes, _combine, _course_keys, _course_name, _evaluate_check, _Finding, _read, _RuleModel,
    _validate_check, list_facts, load_ruleset, ruleset_label,
)
from .schema import norm_key

ProgramType = Literal["academic", "cte"]
EligibilityStatus = Literal["eligible", "not_eligible", "needs_verification"]
Category = Literal["program", "placement", "prerequisite"]


class EvidenceItem(BaseModel):
    label: str   # counselor-facing name, e.g. "ACT English (2026-04)"
    value: str   # what the student record says, or "Not on file"
    path: str    # internal field path, kept for debugging


class RequirementResult(BaseModel):
    id: str
    title: str
    category: Category
    outcome: Outcome
    reason: str          # counselor-facing; internal paths replaced by labels
    evidence: list[EvidenceItem]
    inputs: list[str]    # internal field paths (debugging)
    source: str
    provisional: bool
    assumption: str | None


class ProgramEligibility(BaseModel):
    program_type: ProgramType
    status: EligibilityStatus
    requirements: list[RequirementResult]


class TermOption(_RuleModel):
    id: Nonblank
    label: Nonblank


class Term(TermOption):
    starts: date
    ends: date

    @model_validator(mode="after")
    def validate_dates(self) -> Term:
        if self.starts > self.ends:
            raise ValueError("term.starts must be on or before term.ends")
        return self


class Section(_RuleModel):
    crn: Nonblank
    delivery: Nonblank


class ProvisionalAlias(_RuleModel):
    name: Nonblank
    assumption: Nonblank


class CrosswalkResult(_RuleModel):
    msis_code: Nonblank | None
    state_name: Nonblank
    basis: Literal["state_msis", "school_verified", "provisional"]
    school_names: list[Nonblank]
    provisional_aliases: list[ProvisionalAlias]


class CourseHistory(BaseModel):
    path: str
    term: str
    name: str
    final: str | None
    matched_as: str


class CourseResult(BaseModel):
    code: str
    title: str
    program_type: ProgramType
    status: EligibilityStatus
    offered: bool
    sections: list[Section]
    provisional: bool
    assumption: str | None
    crosswalk: list[CrosswalkResult]
    history: list[CourseHistory]
    requirements: list[RequirementResult]


class CourseEligibility(BaseModel):
    configured: Literal[True] = True
    institution_id: str
    school_id: str
    term: Term
    terms: list[TermOption]
    versions: dict[str, str]
    notice: str
    programs: list[ProgramEligibility]
    courses: list[CourseResult]


class CoursesUnconfigured(BaseModel):
    configured: Literal[False] = False
    reason: str


class _CourseRequirement(_RuleModel):
    id: Nonblank
    title: Nonblank
    provisional: bool = Field(strict=True)
    assumption: Nonblank | None
    source: Citation | Nonblank
    check: Check


class _Course(_RuleModel):
    code: Nonblank
    title: Nonblank
    program_type: ProgramType
    provisional: bool = Field(strict=True)
    assumption: Nonblank | None
    requirements: list[_CourseRequirement]


class _Catalog(_RuleModel):
    institution_id: Nonblank
    version: Nonblank
    status: Literal["draft", "active"]
    notice: Nonblank
    grade_scale: GradeScale
    courses: list[_Course]

    @model_validator(mode="after")
    def validate_requirements(self) -> _Catalog:
        codes = set()
        for course in self.courses:
            code = norm_key(course.code)
            if not code or code in codes:
                raise ValueError(f"course {course.code!r} needs a distinct, nonempty code")
            codes.add(code)
            ids = set()
            for requirement in course.requirements:
                label = f"course {course.code!r} requirement {requirement.id!r}"
                if requirement.id in ids:
                    raise ValueError(f"duplicate {label}")
                ids.add(requirement.id)
                if self.status == "active" and not isinstance(requirement.source, Citation):
                    raise ValueError(f"active {label} needs a structured source citation")
                _validate_check(requirement.check, label, self.status, self.grade_scale)
        return self


class _Mapping(CrosswalkResult):
    college_code: Nonblank
    source: Citation | Nonblank

    def names(self) -> list[str]:
        return [self.state_name, *([self.msis_code] if self.msis_code else []),
                *self.school_names, *(alias.name for alias in self.provisional_aliases)]


class _Crosswalk(_RuleModel):
    institution_id: Nonblank
    school_id: Nonblank
    version: Nonblank
    notice: Nonblank
    mappings: list[_Mapping]


class _OfferingSection(Section):
    course: Nonblank


class _Offerings(_RuleModel):
    institution_id: Nonblank
    school_id: Nonblank
    school_name: Nonblank
    term: Term
    source: Citation | Nonblank
    sections: list[_OfferingSection]


@dataclass(frozen=True)
class CourseConfig:
    rules: RuleSet
    catalog: _Catalog
    crosswalk: _Crosswalk
    offerings: dict[str, _Offerings]


def _load[Model: BaseModel](path: Path, model: type[Model]) -> Model:
    try:
        return model.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"Invalid course config {path}: {exc}") from exc


def _register_name(names: dict[str, str], name: str, code: str, path: Path, entry: str) -> None:
    key = norm_key(name)
    if not key or names.setdefault(key, code) != code:
        raise ValueError(f"{path}: {entry} has a blank or ambiguous equivalency for {name!r}")


_FIELD_LABELS = {
    "cumulative_gpa": "High school GPA", "weighted_gpa": "Weighted GPA", "student_grade_level": "Grade level",
    "cte_accepted": "CTE class acceptance", "program_type": "Program type", "total_credits": "Total credits",
}
_TEST_PART = re.compile(r"tests\[([^@\]]+)@([^\]]+)\]\.(?:scores\.(.+)|location)")
_TERM_PART = re.compile(r"terms\[([^\]]+)\](?:\.courses\[([^\]]+)\])?\.(.+)")


def _shown(value: FieldValue | None) -> str:
    if value is None or value.state == "missing":
        return "Not on file"
    if value.state in ("redacted", "unreadable"):
        return value.state.capitalize()
    text = str(value.raw).strip() if value.raw is not None else ""
    return (text or "Blank") + (" (conflicting readings)" if value.state == "conflicting" else "")


def _label(path: str, values: dict[str, FieldValue]) -> str:
    """Counselor-facing name for an internal field path."""
    if match := _TEST_PART.search(path):
        test, date, subject = match.groups()
        name = {"act": "ACT", "accuplacer": "ACCUPLACER", "sat": "SAT"}.get(norm_key(test), test)
        return f"{name} {subject.replace('_', ' ').title() if subject else 'test'} ({date})"
    if match := _TERM_PART.search(path):
        term, course, field = match.groups()
        prefix = path[:match.start()]
        label_value = values.get(f"{prefix}terms[{term}].label")
        term_name = str(label_value.raw) if label_value and label_value.raw else term
        if course is None:
            return {"label": f"Term {term_name}", "credits_total": f"Credits for {term_name}"}.get(field, f"{field} ({term_name})")
        name_value = values.get(f"{prefix}terms[{term}].courses[{course}].name")
        course_name = str(name_value.raw) if name_value and name_value.raw else course
        return {"final": f"{course_name} final grade ({term_name})", "name": f"{course_name} ({term_name})"}.get(
            field, f"{course_name} {field} ({term_name})")
    leaf = path.rsplit(".", 1)[-1]
    return _FIELD_LABELS.get(leaf, leaf.replace("_", " ").capitalize())


def load_course_configs(root: str | Path) -> dict[str, CourseConfig]:
    """Load the four course files for each school partner under root."""
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"Course configuration root is not a directory: {root}")
    configs = {}
    for partners in sorted(path for path in root.glob("*/partners") if path.is_dir()):
        schools = sorted(path for path in partners.iterdir() if path.is_dir())
        if not schools:
            continue
        institution = partners.parent.name
        rules_path = partners.parent / "rules.yaml"
        rules = load_ruleset(rules_path)
        if rules.institution_id not in (None, institution):
            raise ValueError(f"{rules_path}: institution_id must match {institution!r}")
        catalog_path = partners.parent / "catalog.yaml"
        catalog = _load(catalog_path, _Catalog)
        if catalog.institution_id != institution:
            raise ValueError(f"{catalog_path}: institution_id must match {institution!r}")
        codes = {course.code for course in catalog.courses}
        catalog_names: dict[str, str] = {}
        for course in catalog.courses:
            for name in (course.code, course.title):
                _register_name(catalog_names, name, course.code, catalog_path, f"course {course.code!r}")
        for school in schools:
            crosswalk_path = school / "crosswalk.yaml"
            crosswalk = _load(crosswalk_path, _Crosswalk)
            if crosswalk.institution_id != institution or crosswalk.school_id != school.name:
                raise ValueError(f"{crosswalk_path}: institution_id and school_id must match the enclosing directories")
            if school.name in configs:
                raise ValueError(f"{crosswalk_path}: school_id {school.name!r} already has a course config")
            names = catalog_names.copy()
            for index, mapping in enumerate(crosswalk.mappings):
                entry = f"mappings[{index}] ({mapping.college_code!r})"
                if mapping.college_code not in codes:
                    raise ValueError(f"{crosswalk_path}: {entry} refers to an unknown college_code")
                for name in mapping.names():
                    _register_name(names, name, mapping.college_code, crosswalk_path, entry)
            offerings = {}
            for path in sorted(school.glob("offerings-*.yaml")):
                offering = _load(path, _Offerings)
                if offering.institution_id != institution or offering.school_id != school.name:
                    raise ValueError(f"{path}: institution_id and school_id must match the enclosing directories")
                term_id = offering.term.id.casefold()
                if term_id != path.stem.removeprefix("offerings-").casefold() or term_id in offerings:
                    raise ValueError(f"{path}: term.id {offering.term.id!r} must be unique and match the filename")
                crns = set()
                for index, section in enumerate(offering.sections):
                    if section.course not in codes:
                        raise ValueError(f"{path}: sections[{index}].course {section.course!r} is outside the catalog")
                    if section.crn in crns:
                        raise ValueError(f"{path}: sections[{index}].crn {section.crn!r} repeats within the term")
                    crns.add(section.crn)
                offerings[term_id] = offering
            if not offerings:
                raise ValueError(f"{school / 'offerings-<term>.yaml'}: at least one term is required")
            configs[school.name] = CourseConfig(rules, catalog, crosswalk, offerings)
    return configs


def _status(requirements: list[RequirementResult]) -> EligibilityStatus:
    if not requirements:
        return "eligible"
    combined = _combine("all_of", [_Finding(req.outcome, req.reason, req.inputs) for req in requirements])
    if combined.outcome == "not_met":
        return "not_eligible"
    return "eligible" if combined.outcome == "met" else "needs_verification"


def course_eligibility(
    config: CourseConfig, values: dict[str, FieldValue], term: str | None = None,
) -> CourseEligibility:
    """Evaluate program standing and catalog requirements for the selected term."""
    terms = sorted((offering.term for offering in config.offerings.values()),
                   key=lambda t: (t.starts, t.id), reverse=True)
    term_id = terms[0].id if term is None else term
    offering = config.offerings.get(term_id.casefold())
    if offering is None:
        raise ValueError(f"Unknown course term {term_id!r}")

    crosswalk = defaultdict(list)
    mappings = dict(config.rules.course_mappings)
    for course in config.catalog.courses:
        mappings[course.title] = course.code
    for entry in config.crosswalk.mappings:
        crosswalk[entry.college_code].append(entry)
        for name in entry.names():
            mappings[name] = entry.college_code
    program_rules = config.rules.model_copy(update={"course_mappings": mappings})
    course_rules = program_rules.model_copy(update={"grade_scale": config.catalog.grade_scale})
    facts, attempts = list_facts(values)

    def evaluate(requirement: Rule | _CourseRequirement, check: Check,
                 category: Category, rules: RuleSet) -> RequirementResult:
        finding = _evaluate_check(check, rules, values, facts, attempts)
        source = requirement.source
        labels = {path: _label(path, values) for path in finding.inputs}
        reason = finding.reason
        for path in sorted(labels, key=len, reverse=True):
            reason = reason.replace(path, labels[path])
        evidence = [EvidenceItem(label=labels[path], value=_shown(values.get(path)), path=path)
                    for path in finding.inputs]
        return RequirementResult(
            id=requirement.id, title=requirement.title, category=category, outcome=finding.outcome,
            reason=reason, evidence=evidence, inputs=finding.inputs, source=source.display() if isinstance(source, Citation) else source,
            provisional=isinstance(requirement, _CourseRequirement) and requirement.provisional,
            assumption=requirement.assumption if isinstance(requirement, _CourseRequirement) else None,
        )

    programs: dict[ProgramType, ProgramEligibility] = {}
    for program_type in ("academic", "cte"):
        requirements = []
        for rule in program_rules.rules:
            scope = rule.applies_to
            scoped_to = None
            if scope:
                scoped_to = scope.program_type or ("cte" if scope.cte_program else None)
            if rule.check is not None and scoped_to in (None, program_type):
                requirements.append(evaluate(rule, rule.check, "program", program_rules))
        programs[program_type] = ProgramEligibility(
            program_type=program_type, status=_status(requirements), requirements=requirements,
        )

    sections_by_code = defaultdict(list)
    for section in offering.sections:
        sections_by_code[section.course].append(section)

    histories: dict[str, list[CourseHistory]] = {}
    for course in config.catalog.courses:
        keys = _course_keys(course.code, course_rules)
        history = []
        for fact in facts:
            problem, name = _course_name(fact, values)
            if not problem and norm_key(name) in keys:
                _, label = _read(values, f"{fact.term_path}.label")
                _, final = _read(values, f"{fact.path}.final")
                history.append(CourseHistory(
                    path=fact.path, term=str(label) if label else fact.term_path.removeprefix("terms[")[:-1],
                    name=name, final=str(final) if final is not None else None, matched_as=course.code,
                ))
        histories[course.code] = history

    courses = []
    for course in config.catalog.courses:
        sections = sections_by_code[course.code]
        requirements = list(programs[course.program_type].requirements)
        history = list(histories[course.code])
        related = {course.code}
        for requirement in course.requirements:
            nodes = list(_check_nodes(requirement.check))
            category = "placement" if any(isinstance(node, (TestMinimum, TestTaken)) for node in nodes) else "prerequisite"
            requirements.append(evaluate(requirement, requirement.check, category, course_rules))
            for node in nodes:
                if isinstance(node, CoursePassed):
                    keys = _course_keys(node.course, course_rules)
                    for code, matches in histories.items():
                        if code not in related and norm_key(code) in keys:
                            history.extend(matches)
                            related.add(code)
        courses.append(CourseResult(
            code=course.code, title=course.title, program_type=course.program_type, status=_status(requirements),
            offered=bool(sections), sections=sections, provisional=course.provisional, assumption=course.assumption,
            crosswalk=crosswalk[course.code], history=history, requirements=requirements,
        ))

    return CourseEligibility(
        institution_id=config.catalog.institution_id, school_id=config.crosswalk.school_id, term=offering.term,
        terms=terms, versions={"rules": ruleset_label(config.rules), "catalog": config.catalog.version,
                               "crosswalk": config.crosswalk.version, "offerings": offering.term.id},
        notice=config.catalog.notice, programs=list(programs.values()), courses=sorted(courses, key=lambda c: not c.offered),
    )
