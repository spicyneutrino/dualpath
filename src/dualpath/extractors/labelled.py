"""Read a small set of explicitly labelled values from local page text."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..normalize import comparison_key, normalize
from ..pipeline import Context, PageText, StepResult, step
from ..schema import DocumentRecord, Reading, TestRecord, norm_key


FIELD_ALIASES = {
    "student.first_name": ("student first name", "first name", "given name"),
    "student.last_name": ("student last name", "last name", "family name", "surname"),
    "student.date_of_birth": ("date of birth mm dd yyyy", "date of birth", "birth date", "dob"),
    "student.student_id": ("student id number", "student id", "student number", "student no"),
    "application.high_school_name": ("high school name", "high school"),
    "application.graduation_year": ("expected graduation year", "graduation year", "grad year"),
    "application.term_requested": ("term requested", "requested term", "entry term", "admission term"),
    "transcript.school_name": ("transcript school name", "school name"),
    "transcript.cumulative_gpa": ("cumulative gpa unweighted", "cum unweighted gpa", "unweighted gpa", "unweighted cumulative gpa", "cumulative gpa", "cumulative grade point average"),
    "transcript.weighted_gpa": ("weighted cumulative gpa", "cumulative weighted gpa", "weighted gpa"),
    "transcript.credits_attempted": ("total credits attempted", "credits attempted"),
    "application.program_type": ("program type",),
    "application.cte_program": ("cte program", "program of study"),
    "application.signed_date": ("student date signed", "student signed date"),
    "application.form_revision_date": ("revision date", "rev"),
    "application.course_1_name": ("first requested course", "requested course 1"),
    "application.course_2_name": ("second requested course", "requested course 2"),
    "transcript.graduation_date": ("anticipated graduation", "expected graduation", "grad date"),
    "transcript.total_credits": ("total credits earned", "total earned credits", "total credits", "credits earned"),
    "transcript.student_grade_level": ("student grade level", "current grade level", "grade level"),
}
SCORE_ALIASES = {
    "act": {
        "english": ("english",), "math": ("mathematics", "math"), "reading": ("reading",),
        "science": ("science",), "composite": ("composite",), "writing": ("writing",),
    },
    "accuplacer": {
        "arithmetic": ("arithmetic",), "reading": ("reading",), "writing": ("writing",),
        "qas": ("quantitative reasoning algebra and statistics", "qas"),
        "aaf": ("advanced algebra and functions", "aaf"),
    },
}
TEST_TITLE = re.compile(
    r"(ACT|ACCUPLACER)(?:\s+(?:(?:student|individual)\s+)?score report)?", re.IGNORECASE,
)
CELL = re.compile(r"\S.*?(?=\t| {2,}|$)")
NAME = r"[^\W\d_]+(?:[ .’'\-]+[^\W\d_]+)*\.?"
VALUE_PATTERNS = {
    "student.first_name": NAME,
    "student.last_name": NAME,
    "student.student_id": r"(?=[\w-]*\d)[a-z0-9]+(?:-[a-z0-9]+)*",
    "application.graduation_year": r"\d{4}",
    "application.term_requested": r"(?:(?:fall|spring|summer|winter)(?: \d{4})?|\d{4} (?:fall|spring|summer|winter))",
    "application.program_type": r"(?:academic|cte|career (?:&|and) technical education)",
    "transcript.student_grade_level": r"(?:0?[1-9]|1[0-2])(?:st|nd|rd|th)?",
}
VALUE_TYPES = {
    "student.date_of_birth": "date",
    "application.signed_date": "date",
    "application.form_revision_date": "date",
    "transcript.graduation_date": "date",
    "transcript.weighted_gpa": "decimal",
    "transcript.credits_attempted": "decimal",
    "transcript.cumulative_gpa": "decimal",
    "transcript.total_credits": "decimal",
}
UNSUPPORTED = ("terms", "courses", "signatures", "seals")


def _labels(aliases: dict[str, tuple[str, ...]]) -> tuple[re.Pattern, dict[str, str]]:
    paths = {alias: path for path, names in aliases.items() for alias in names}
    patterns = [r"[\W_]*".join(r"[.\-_/]*".join(word) for word in alias.split())
                for alias in sorted(paths, key=len, reverse=True)]
    pattern = re.compile(r"(" + "|".join(patterns) + r")[\]).]*(?:\s*[:=：]\s*|\s+|$)", re.IGNORECASE)
    return pattern, {norm_key(alias): path for alias, path in paths.items()}


FIELD_LABELS = _labels(FIELD_ALIASES)
TRANSCRIPT_LABELS = _labels({
    **{path: names for path, names in FIELD_ALIASES.items() if path != "application.high_school_name"},
    "student.first_name": (*FIELD_ALIASES["student.first_name"], "first"),
    "transcript.school_name": (*FIELD_ALIASES["transcript.school_name"], *FIELD_ALIASES["application.high_school_name"]),
    "transcript.student_grade_level": (*FIELD_ALIASES["transcript.student_grade_level"], "grade", "current grade"),
})
SCORE_LABELS = {name: _labels({**aliases, "date": ("test date", "date tested")})
                for name, aliases in SCORE_ALIASES.items()}


@dataclass(frozen=True)
class _Value:
    raw: str
    start: int
    evidence: str


def _line_cells(text: str) -> list[tuple[int, list[re.Match]]]:
    lines = []
    offset = 0
    for line in text.splitlines(keepends=True):
        lines.append((offset, list(CELL.finditer(line.rstrip()))))
        offset += len(line)
    return lines


def _values(lines, labels, *, score_rows=False):
    pattern, paths = labels
    for row, (offset, cells) in enumerate(lines):
        for i, cell in enumerate(cells):
            label = pattern.match(cell[0])
            if label is None:
                continue
            raw = cell[0][label.end():].strip()
            start = offset + cell.start() + label.end()
            evidence = cell[0]
            next_offset, next_cells = lines[row + 1] if row + 1 < len(lines) else (0, [])
            path = paths[norm_key(label[1])]
            choice = path in {"application.term_requested", "application.program_type"}
            if choice and raw and i + 1 < len(cells) and not pattern.match(cells[i + 1][0]):
                continue
            if (not raw and not choice and len(next_cells) == len(cells)
                    and all(pattern.fullmatch(header[0]) for header in cells)
                    and not any(pattern.match(candidate[0]) for candidate in next_cells)):
                value = next_cells[i]
                raw, start = value[0], next_offset + value.start()
                evidence = f"{evidence}\n{raw}"
            elif (not raw and i + 1 < len(cells) and not pattern.match(cells[i + 1][0])
                  and (score_rows or i + 2 == len(cells) or pattern.match(cells[i + 2][0]))):
                value = cells[i + 1]
                raw, start = value[0], offset + value.start()
                evidence = f"{evidence} {raw}"
            if raw and len(raw) <= 100 and not re.search(r"[:：=|\[\]_]", raw):
                yield path, _Value(raw, start, evidence.strip()[:150])


def _valid(path: str, reading: _Value) -> bool:
    raw = reading.raw
    if VALUE_TYPES.get(path) == "decimal":
        return bool(re.fullmatch(r"\d+(?:\.\d+)?", raw))
    if pattern := VALUE_PATTERNS.get(path):
        return bool(re.fullmatch(pattern, raw, re.IGNORECASE))
    if typ := VALUE_TYPES.get(path):
        return normalize(raw, typ) is not None
    return any(char.isalpha() for char in raw)


def _school_heading(lines):
    populated = [(offset, cells) for offset, cells in lines if cells]
    for (offset, heading), (_, address) in zip(populated[:4], populated[1:5]):
        name = heading[0][0]
        if (re.fullmatch(r"[\w .’'&-]+ (?:school|academy|attendance center)", name, re.I)
                and re.match(r"\d+ +.+\b\d{5}\b", address[0][0])
                and any(re.search(r"\b(?:phone|tel|school code)\b", cell[0], re.I) for cell in address)):
            yield _Value(name, offset + heading[0].start(), name)


def _score_value(test, key, raw):
    if not re.fullmatch(r"\d{1,3}", raw):
        return False
    lower, upper = (200, 300) if test == "accuplacer" else (2, 12) if key == "writing" else (1, 36)
    return lower <= int(raw) <= upper


def _score_sessions(lines, test):
    labels = SCORE_LABELS[test]
    populated = [(offset, cells) for offset, cells in lines if cells]
    for index, (_, cells) in enumerate(populated):
        headers = [norm_key(cell[0]) for cell in cells]
        keys = [labels[1].get(header) for header in headers]
        if test == "act" and keys[0] == "date" and "composite" in keys and keys.count("date") == 1:
            for offset, row in populated[index + 1:]:
                if len(row) != len(keys) or not normalize(row[0][0], "date"):
                    break
                evidence = "  ".join(cell[0] for cell in row)
                yield _Value(row[0][0], offset + row[0].start(), evidence), [
                    (key, _Value(cell[0], offset + cell.start(), f"{header}: {cell[0]}"))
                    for key, header, cell in zip(keys, headers, row)
                    if key and key != "date" and _score_value(test, key, cell[0])
                ]
            return

    if any(re.match(r"(?:Student Score History|Highest score by subject)\b", cells[0][0], re.I)
           for _, cells in populated):
        return
    values = list(_values(lines, labels, score_rows=True))
    if test == "accuplacer":
        for (_, heading), (_, scale), (offset, score) in zip(populated, populated[1:], populated[2:]):
            if len(heading) == len(score) == 1 and scale[0][0].lower().startswith("score scale 200-300"):
                key = labels[1].get(norm_key(heading[0][0]))
                if key and key != "date":
                    values.append((key, _Value(score[0][0], offset + score[0].start(),
                                               f"{heading[0][0]}\n{score[0][0]}")))
    dates = [value for key, value in values if key == "date" and normalize(value.raw, "date")]
    if len({normalize(value.raw, "date") for value in dates}) <= 1:
        yield (dates[0] if dates else None), [
            (key, value) for key, value in values if key != "date" and _score_value(test, key, value.raw)
        ]


def _word_confidence(page: PageText) -> list[tuple[int, int, float]]:
    words = page.structured.get("words", [])
    tokens = list(re.finditer(r"\S+", page.text))
    if [token[0] for token in tokens] != [word["text"] for word in words]:
        return []
    return [(token.start(), token.end(), word["conf"]) for token, word in zip(tokens, words) if "conf" in word]


@step("labelled_parse")
def labelled_parse(ctx: Context, cfg: dict) -> StepResult:
    pages = ctx.get(cfg["text_from"]).output
    if not isinstance(pages, list) or not all(isinstance(page, PageText) for page in pages):
        raise ValueError("text_from must refer to a list of PageText")
    notes: dict = {"unsupported": list(UNSUPPORTED)}
    if not any(page.text.strip() for page in pages):
        if pages and all(page.structured.get("text_layer") is False for page in pages):
            notes["no_text_layer"] = True
        return StepResult(DocumentRecord(), notes=notes)

    fields = {path: Reading(status="blank") for path in FIELD_ALIASES}
    reports: dict[str, TestRecord] = {}
    section = cfg.get("section")
    labels = TRANSCRIPT_LABELS if section == "transcript" else FIELD_LABELS
    allow_transcript_fields = section in (None, "unknown", "transcript")

    def put(readings, key, path, value, page, words):
        first = readings.get(key)
        typ = ctx.spec.type_of(path) if key != "date" else "date"
        confidences = [confidence for start, end, confidence in words
                       if start < value.start + len(value.raw) and end > value.start]
        evidence = {"value": value.raw, "page": page, "evidence": value.evidence, "needs_review": True}
        if first and first.status == "present":
            known = [first.value, *first.alternatives]
            if comparison_key(value.raw, typ) not in {comparison_key(raw, typ) for raw in known}:
                first.alternatives.append(value.raw)
                if confidences:
                    evidence["ocr_min_word_confidence"] = min(confidences)
                notes.setdefault("alternative_evidence", {}).setdefault(path, []).append(evidence)
            return
        readings[key] = Reading(**evidence)
        if confidences:
            notes.setdefault("ocr_min_word_confidence", {})[path] = min(confidences)

    for page in pages:
        lines = _line_cells(page.text)
        words = _word_confidence(page)
        for path, value in _values(lines, labels):
            if path.startswith("transcript.") and not allow_transcript_fields:
                continue
            if _valid(path, value):
                put(fields, path, f"fields.{path}", value, page.page, words)

        if section == "transcript" and fields["transcript.school_name"].status == "blank":
            candidates = list(_school_heading(lines))
            if len(candidates) == 1:
                put(fields, "transcript.school_name", "fields.transcript.school_name", candidates[0], page.page, words)

        titles = [_Value(match[1], offset + cell.start(), cell[0]) for offset, cells in lines for cell in cells
                  if (match := TEST_TITLE.fullmatch(cell[0].strip()))]
        test = {"act_report": "act", "accuplacer_report": "accuplacer"}.get(section)
        if len(titles) > 1 or (titles and test and titles[0].raw.lower() != test):
            continue
        if titles:
            title = titles[0]
            test = title.raw.lower()
        elif test:
            heading = next((cell for _, cells in lines for cell in cells
                            if re.match(r"Student Score (?:Report|History)\b", cell[0], re.I)), None)
            if heading is None:
                continue
            title = _Value(test.upper(), -100, heading[0])
        else:
            continue
        for date, scores in _score_sessions(lines, test):
            if not scores:
                continue
            base = f"tests[{test}@{normalize(date.raw, 'date') if date else 'nodate'}]"
            if base not in reports:
                headings: dict[str, Reading] = {}
                put(headings, "test", f"{base}.test", title, page.page, words)
                if date:
                    put(headings, "date", f"{base}.date", date, page.page, words)
                reports[base] = TestRecord(**headings)
            for key, value in scores:
                put(reports[base].scores, key, f"{base}.scores.{key}", value, page.page, words)

    return StepResult(DocumentRecord(fields=fields, tests=list(reports.values())), notes=notes)
