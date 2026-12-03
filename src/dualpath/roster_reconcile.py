"""Cross-check extracted fields against matched roster rows."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, NamedTuple

from .domain import Candidate, Evidence, FieldValue, Issue
from .normalize import normalize, to_json
from .roster import RosterRow
from .schema import RecordSpec

_TRANSCRIPT = "fields.transcript."
_GPA_FIELDS = {"unweighted_gpa": "cumulative_gpa", "weighted_gpa": "weighted_gpa"}
_ACT_SCORE = re.compile(r"tests\[act@([^\]]+)\]\.scores\.(\w+)")
_ACT_SECTIONS = ("composite", "english", "math", "reading", "science", "stem")


class _Reading(NamedTuple):
    raw: str
    value: Any
    evidence: Evidence
    date: str | None


def _month(raw: str | None) -> str | None:
    if raw and re.fullmatch(r"\d{6}(?:\d{2})?", raw):
        raw = f"{raw[:4]}-{raw[4:6]}" + (f"-{raw[6:]}" if len(raw) == 8 else "")
    if raw and (match := re.fullmatch(r"([a-zA-Z]+)(\d{4})", raw)):
        raw = " ".join(match.groups())
    date = normalize(raw, "date")
    return date[:7] if date else None


def _evidence(row: RosterRow, detail: str) -> Evidence:
    return Evidence(
        document_id=getattr(row, "source_file", None) or "roster",
        method="roster",
        snippet=f"roster row {row.source_row} ({row.kind}, {row.key}): {detail}",
    )


def cross_verify_with_roster(
    values: dict[str, FieldValue],
    roster_rows: list[RosterRow],
    spec: RecordSpec,
    *,
    allow_backfill: bool = True,
) -> tuple[dict[str, FieldValue], list[Issue], dict]:
    updated = values.copy()
    issues: list[Issue] = []
    summary: dict[str, list] = {
        "corroborated": [], "conflicts": [], "backfilled": [], "definition_differences": [],
    }

    def report(path, category, detail, evidence, severity="warning"):
        issues.append(Issue(kind="conflict", path=path, severity=severity,
                            message=f"{category}: {detail}", evidence=evidence))
        bucket = "definition_differences" if category == "definition_difference" else "conflicts"
        summary[bucket].append({"path": path, "category": category, "message": detail})

    transcript_date = None
    for field in ("transcript_date", "issue_date", "date"):
        if date_field := values.get(_TRANSCRIPT + field):
            transcript_date = normalize(date_field.raw, "date")
            if transcript_date:
                break

    readings: dict[str, list[_Reading]] = defaultdict(list)
    act: dict[tuple[str, str], list[_Reading]] = defaultdict(list)
    grade_path = _TRANSCRIPT + "student_grade_level"
    for row in roster_rows:
        calc_date = normalize(row.values.get("calc_date"), "date")
        for key, field in _GPA_FIELDS.items():
            raw = row.values.get(key)
            if raw is not None and (gpa := normalize(raw, "decimal")) is not None:
                readings[_TRANSCRIPT + field].append(_Reading(raw, gpa, _evidence(row, key), calc_date))

        ada, chrono = (normalize(row.values.get(key), "integer") for key in ("ada_grade", "chrono_grade"))
        if ada is not None and chrono is not None and ada != chrono:
            detail = f"ADA Grade {row.values['ada_grade']} differs from Chrono Grade {row.values['chrono_grade']}."
            report(grade_path, "definition_difference", detail, [_evidence(row, detail)])
        else:
            key = "grade_level"
            grade = normalize(row.values.get(key), "integer")
            if grade is None and ada is not None and ada == chrono:
                key, grade = "ada_grade", ada
            if grade is not None:
                readings[grade_path].append(_Reading(row.values[key], grade, _evidence(row, key), None))

        if month := _month(row.values.get("test_date")):
            for section in _ACT_SECTIONS:
                key = f"act_{section}"
                raw = row.values.get(key)
                if raw is not None and (score := normalize(raw, "integer")) is not None:
                    act[month, section].append(_Reading(raw, score, _evidence(row, f"{key}, {month}"), month))

    cumulative = _TRANSCRIPT + "cumulative_gpa"
    weighted = _TRANSCRIPT + "weighted_gpa"
    if cumulative in values and values[cumulative].raw and not readings.get(cumulative) and readings.get(weighted):
        report(cumulative, "definition_difference", "Roster GPA is weighted and packet cumulative GPA is unweighted.",
               [reading.evidence for reading in readings[weighted]], "info")

    packet_act: set[tuple[str, str]] = set()
    for path, field in values.items():
        match = _ACT_SCORE.fullmatch(path)
        if not match or not (month := _month(match[1])):
            continue
        section = match[2]
        packet_act.add((month, section))
        if same_sitting := act.get((month, section)):
            readings[path].extend(same_sitting)
        elif (score := normalize(field.raw, "integer")) is not None:
            for (other_month, other_section), other_readings in act.items():
                if section == other_section and month != other_month:
                    for reading in other_readings:
                        if score != reading.value:
                            report(path, "possible_stale_source",
                                   f"Packet ACT score {field.raw} is from {month} and roster score "
                                   f"{reading.raw} is from {other_month}.", [*field.evidence, reading.evidence])

    for (month, section), sources in act.items():
        if (month, section) not in packet_act:
            readings[f"tests[act@{month.replace('-', '')}].scores.{section}"].extend(sources)

    for path, sources in readings.items():
        field = values.get(path)
        candidates = [Candidate(raw=reading.raw, evidence=reading.evidence) for reading in sources]
        if field is None or field.state == "missing":
            if field is not None and field.corrected:
                continue
            if len({reading.value for reading in sources}) > 1:
                report(path, "ocr_or_value_disagreement",
                       f"Roster readings disagree: {', '.join(reading.raw for reading in sources)}.",
                       [reading.evidence for reading in sources])
            elif allow_backfill:
                updated[path] = FieldValue(path=path, raw=sources[0].raw, normalized=to_json(sources[0].value),
                                           state="present", evidence=[reading.evidence for reading in sources])
                summary["backfilled"].append(path)
            continue

        field_type = "decimal" if path in (weighted, cumulative) else "integer"
        packet = normalize(field.raw, field_type)
        if packet is None:
            continue
        disagreements = []
        for reading, candidate in zip(sources, candidates):
            if packet == reading.value:
                continue
            stale = (path in (weighted, cumulative) and transcript_date and reading.date
                     and not (transcript_date.startswith(reading.date) or reading.date.startswith(transcript_date)))
            if stale:
                report(path, "possible_stale_source",
                       f"Packet value {field.raw} is from {transcript_date} and roster value "
                       f"{reading.raw} is from {reading.date}.", [*field.evidence, reading.evidence])
            else:
                report(path, "ocr_or_value_disagreement",
                       f"Packet value {field.raw} differs from roster value {reading.raw}.",
                       [*field.evidence, reading.evidence], "blocking" if spec.is_critical(path) else "warning")
                disagreements.append(candidate)
        if all(packet == reading.value for reading in sources):
            summary["corroborated"].append(path)
        if disagreements and not field.corrected:
            alternatives = list(field.candidates)
            for candidate in [Candidate(raw=field.raw, evidence=next(iter(field.evidence), None)), *disagreements]:
                if candidate not in alternatives:
                    alternatives.append(candidate)
            updated[path] = field.model_copy(update={
                "state": "conflicting", "needs_review": True, "candidates": alternatives,
            })

    return updated, issues, summary
