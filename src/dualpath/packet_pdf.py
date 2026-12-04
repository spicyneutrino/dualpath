"""Printable review and source packet exports."""

import re
from datetime import datetime, timezone
from itertools import zip_longest
from unicodedata import category

import pymupdf
from pydantic import ValidationError

from .courses import _label as _course_field_label
from .domain import AuditEvent, Evidence, FieldValue, Issue, SourceDocument
from .service import ReviewSummary

_WIDTH, _HEIGHT = 612, 792
_MARGIN, _BOTTOM = 42, 738
_BODY_SIZE, _LINE = 10, 14
_INK = (0.12, 0.18, 0.24)
_MUTED = (0.29, 0.35, 0.41)
_RULE = (0.82, 0.85, 0.88)
_TINT = (0.93, 0.95, 0.97)
_ALERT = (0.51, 0.24, 0.09)
_GREEN_WASH = (0.91, 0.96, 0.94)
_AMBER_WASH = (0.99, 0.95, 0.88)
_ACCENT = (0.06, 0.35, 0.31)
_MODE_LABELS = {
    "fixture": "Sample extraction · Training use only",
    "unknown": "Extraction method unknown",
}
_OUTCOMES = {
    "met": "Met",
    "not_met": "Not met",
    "unknown": "Undetermined",
    "needs_review": "Needs review",
}
_DOCUMENTS = {
    "application_academic": "Academic application",
    "application_cte": "CTE application",
    "act_report": "ACT score report",
    "accuplacer_report": "ACCUPLACER score report",
    "unknown": "Unclassified document",
}
_LABELS = {
    "student_id": "Student ID",
    "ssn": "Social Security number",
    "act_id": "ACT ID",
    "current_grade": "Grade level",
    "student_grade_level": "Grade level",
    "reported_gpa": "GPA on counselor certification",
    "cumulative_gpa": "Cumulative GPA",
    "weighted_gpa": "Weighted GPA",
    "student_signature_present": "Student signature",
    "guardian_signature_present": "Guardian signature",
    "certifier_signature_present": "Certifier signature",
}
_KEY_FIELDS = (
    "fields.application.high_school_name", "fields.application.term_requested",
    "fields.application.program_type", "fields.application.cte_program",
    "fields.application.current_grade", "fields.transcript.student_grade_level",
    "fields.application.student_signature_present",
    "fields.application.guardian_signature_present", "fields.certification.certifier_signature_present",
)
_GPA_FIELDS = (
    "fields.transcript.cumulative_gpa",
    "fields.transcript.weighted_gpa",
    "fields.certification.reported_gpa",
)
_TEST_SCORE_PATH = re.compile(r"tests\[([^@\]]+)(?:@([^\]]+))?\]\.scores\.(.+)")
_SCORE_NAMES = {
    "qas": "Quantitative Reasoning, Algebra, and Statistics",
    "aaf": "Advanced Algebra and Functions",
    "percentile": "Composite percentile",
}
_ACT_ORDER = ("composite", "english", "math", "reading", "science", "writing", "percentile")
_VALUE_COLUMNS = (("Measure", 177), ("Value", 132), ("Review / source", 219))
_REVIEW_ACTIONS = {
    "correct": "Field corrected", "resolve_issue": "Issue resolved", "approve": "Review approved",
    "reopen": "Review reopened", "assign_packet": "Packet assigned", "link_identity": "Student link confirmed",
    "label_page": "Page label updated", "match": "Student match confirmed",
}


def _display(value: str | None) -> str:
    return value if value and value.strip() else "Not recorded"


class _Text:
    def __init__(self) -> None:
        self.regular = pymupdf.Font("cjk")
        self.font_buffer = self.regular.buffer

    def wrap(self, value: str, width: float, size: float = _BODY_SIZE) -> list[str]:
        # Keep unsupported code points visible instead of emitting blank glyphs.
        safe = "".join(
            char if char == "\n" or (category(char)[0] != "C" and self.regular.has_glyph(ord(char)))
            else f"[U+{ord(char):04X}]"
            for char in _display(value).replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
        )
        lines = []
        for paragraph in safe.split("\n"):
            line = ""
            used = 0.0
            for token in re.findall(r"\s+|\S+", paragraph):
                token_width = self.regular.text_length(token, fontsize=size)
                if used + token_width > width and line:
                    lines.append(line.rstrip())
                    line, used = "", 0.0
                if token.isspace() and not line:
                    continue
                if token_width <= width:
                    line += token
                    used += token_width
                    continue
                for char, advance in zip(token, self.regular.char_lengths(token, fontsize=size), strict=True):
                    if used + advance > width:
                        lines.append(line.rstrip())
                        line, used = "", 0.0
                    line += char
                    used += advance
            lines.append(line.rstrip())
        return lines

    def write(self, page: pymupdf.Page, x: float, y: float, value: str, *,
              size: float = _BODY_SIZE, color: tuple = _INK, bold: bool = False) -> None:
        if not value:
            return
        fontname = "hebo" if bold else "PacketText"
        if not bold:
            page.insert_font(fontname=fontname, fontbuffer=self.font_buffer)
        page.insert_text((x, y), value, fontname=fontname, fontsize=size, color=color)


class _SummaryLayout:
    def __init__(self, pdf: pymupdf.Document, summary: ReviewSummary, text: _Text) -> None:
        self.pdf = pdf
        self.summary = summary
        self.text = text
        self.new_page()

    def new_page(self) -> None:
        first = not len(self.pdf)
        self.page = self.pdf.new_page(width=_WIDTH, height=_HEIGHT)
        self.text.write(self.page, _MARGIN, 34, "DUALPATH", size=10, bold=True, color=_ACCENT)
        self.text.write(self.page, _MARGIN + 75, 34, "Dual-credit review summary" if first else "Review record",
                        size=9, color=_MUTED)
        self.line(46)
        self.y = 60

    def line(self, y: float) -> None:
        self.page.draw_line((_MARGIN, y), (_WIDTH - _MARGIN, y), color=_RULE, width=0.5)

    def icon(self, x: float, y: float, kind: str, color: tuple) -> None:
        if kind == "document":
            self.page.draw_rect((x - 5, y - 7, x + 5, y + 7), color=color, width=0.9)
            for offset in (-2, 2):
                self.page.draw_line((x - 2.5, y + offset), (x + 2.5, y + offset), color=color, width=0.9)
            return
        self.page.draw_circle((x, y), 8, color=color, width=0.9)
        if kind == "check":
            self.page.draw_polyline([(x - 4, y), (x - 1, y + 3), (x + 4, y - 3)], color=color, width=1.25)
        elif kind == "clock":
            self.page.draw_polyline([(x, y - 4), (x, y), (x + 3, y + 2)], color=color, width=1.15)
        else:
            self.page.draw_line((x, y - 4), (x, y + 1), color=color, width=1.15)
            self.page.draw_circle((x, y + 4), 0.55, color=None, fill=color)

    def title(self, name: str, override: bool, blockers: int, other_items: int) -> None:
        self.y += 4
        name_lines = self.text.wrap(name, _WIDTH - 2 * _MARGIN, 28)
        if len(name_lines) > 3:
            name_lines = [*name_lines[:2], name_lines[2][:22].rstrip() + "…"]
        for line in name_lines:
            self.text.write(self.page, _MARGIN, self.y + 18, line, size=28)
            self.y += 31
        self.y += 5
        status = self.summary.status.replace("_", " ").capitalize()
        approved = self.summary.status == "approved"
        if approved:
            status = "Packet review approved with override" if override else "Packet review approved"
        else:
            status = f"{status} · Draft, not approved"
        attention = override or blockers > 0
        ink = _ALERT if attention else _ACCENT
        wash = _AMBER_WASH if attention else _GREEN_WASH if approved else _TINT
        self.page.draw_rect((_MARGIN, self.y, _WIDTH - _MARGIN, self.y + 42), color=None, fill=wash)
        self.icon(_MARGIN + 20, self.y + 21, "alert" if attention else "check" if approved else "clock", ink)
        self.text.write(self.page, _MARGIN + 41, self.y + 18, status, size=13, bold=True, color=ink)
        counts = f"{blockers} blocking"
        if other_items:
            counts += f" · {other_items} other open " + ("item" if other_items == 1 else "items")
        self.text.write(self.page, _MARGIN + 41, self.y + 32, counts, size=9, color=_MUTED)
        self.y += 56
        for notice in filter(None, (_MODE_LABELS.get(self.summary.extraction_mode),
                                    "Packet review and course eligibility are separate.")):
            self.text.write(self.page, _MARGIN, self.y, notice, color=_MUTED)
            self.y += _LINE
        self.y += 8

    def context(self, roster_id: str | None, due: str | None, note: str = "") -> bool:
        columns = [("ROSTER MATCH", f"Matched · {roster_id}" if roster_id else "Unmatched")]
        if due:
            columns.append(("FOLLOW-UP DUE", due))
        wrapped = [self.text.wrap(value, 245, 12) for _, value in columns]
        height = max(map(len, wrapped))
        if height > 3:
            self.entries("Case details", [(label.capitalize(), value, "") for label, value in columns])
            return False
        note_lines = self.text.wrap(note, 245, 9.5) if due and note else []
        inline = 0 < len(note_lines) <= 2
        for index, ((label, _), lines) in enumerate(zip(columns, wrapped, strict=True)):
            x = _MARGIN + index * 271
            self.text.write(self.page, x, self.y, label, size=8, bold=True, color=_MUTED)
            for offset, line in enumerate(lines):
                self.text.write(self.page, x, self.y + 15 + offset * 13, line, size=12, color=_INK)
        if inline:
            for index, line in enumerate(note_lines):
                self.text.write(self.page, _MARGIN + 271, self.y + 14 + len(wrapped[1]) * 13 + index * 11,
                                line, size=9.5)
        self.y += max(height * 13, len(wrapped[-1]) * 13 + (11 * len(note_lines) if inline else 0)) + 23
        return inline

    def record(self, columns: tuple[list[tuple[str, list[tuple[str, str, str]]]], ...]) -> bool:
        """Set the academic record in parallel columns when the whole block fits."""
        gap = 24
        width = (_WIDTH - 2 * _MARGIN - gap) / 2
        value_width = 80
        groups_by_column = []
        heights = []
        for sections in columns:
            groups = []
            for title, rows in sections:
                heading = self.text.wrap(title, width - 6, 12)
                prepared = []
                for label, value, detail in rows:
                    labels = self.text.wrap(label, width - value_width - 9, 9) if label else []
                    primary, _, extra = value.partition("\n")
                    readings = self.text.wrap(primary, value_width - 5, 10) if primary else []
                    notes = [line for item in (extra, detail.replace("\n", " · ")) if item
                             for line in self.text.wrap(item, width - 8, 8.5)]
                    height = max(len(labels), len(readings)) * 12 + len(notes) * 10 + 4
                    prepared.append((labels, readings, notes, height))
                groups.append((heading, prepared))
            groups_by_column.append(groups)
            heights.append(sum(13 * len(heading) + 9 + sum(row[3] for row in rows)
                               for heading, rows in groups))
        if self.y + max(heights) + 10 > _BOTTOM:
            return False

        for index, groups in enumerate(groups_by_column):
            x = _MARGIN + index * (width + gap)
            y = self.y
            for heading, rows in groups:
                for line in heading:
                    self.text.write(self.page, x, y + 10, line, size=12, color=_ACCENT, bold=True)
                    y += 13
                self.page.draw_line((x, y + 2), (x + width, y + 2), color=_RULE, width=0.65)
                y += 6
                for labels, readings, notes, height in rows:
                    for offset, label in enumerate(labels):
                        self.text.write(self.page, x, y + 9 + offset * 12, label, size=9)
                    for offset, reading in enumerate(readings):
                        self.text.write(self.page, x + width - value_width, y + 9 + offset * 12, reading, size=10)
                    detail_y = y + max(len(labels), len(readings)) * 12
                    for offset, note in enumerate(notes):
                        self.text.write(self.page, x, detail_y + 7 + offset * 10, note, size=8.5, color=_MUTED)
                    y += height
                y += 3
        self.y += max(heights) + 14
        return True

    def documents(self, documents: list[SourceDocument]) -> None:
        if not documents:
            self.entries("Documents on file", [("", "No classified documents", "")])
            return
        column = (_WIDTH - 2 * _MARGIN) / 3
        for index in range(0, len(documents), 3):
            row = documents[index:index + 3]
            labels = [self.text.wrap(_document_label(doc), column - 35, 10) for doc in row]
            pages = [self.text.wrap(
                "Packet " + ("page " if len(doc.pages) == 1 else "pages ") + ", ".join(map(str, doc.pages)),
                column - 35, 9,
            ) for doc in row]
            height = max(len(label) + len(page) for label, page in zip(labels, pages, strict=True)) * _LINE + 14
            if height > 110:
                self.entries("Documents on file", [
                    (_document_label(doc), ", ".join(map(str, doc.pages)), "document") for doc in documents[index:]
                ])
                return
            next_page = self.y + height + (30 if index == 0 else 0) > _BOTTOM
            if next_page:
                self.new_page()
            if index == 0 or next_page:
                title = "Documents on file" + (" (continued)" if index else "")
                self.text.write(self.page, _MARGIN, self.y + 12, title, size=14, bold=True, color=_ACCENT)
                self.y += 30
            for cell, (label, page) in enumerate(zip(labels, pages, strict=True)):
                x = _MARGIN + cell * column
                if cell:
                    self.page.draw_line((x - 5, self.y), (x - 5, self.y + height - 14), color=_RULE, width=0.5)
                self.icon(x + 8, self.y + 8, "document", _ACCENT)
                for line_index, line in enumerate(label + page):
                    is_title = line_index < len(label)
                    self.text.write(self.page, x + 22, self.y + 10 + line_index * _LINE, line,
                                    size=10 if is_title else 9, color=_INK if is_title else _MUTED)
            self.y += height
        self.y += 12

    def entries(self, title: str, rows: list[tuple[str, str, str]]) -> None:
        # A flowing list keeps long reasons and notes printable without forcing a grid.
        if not rows:
            return

        def heading(continued: bool = False) -> None:
            label = f"{title} (continued)" if continued else title
            self.text.write(self.page, _MARGIN, self.y + 13, label, size=14, bold=True, color=_ACCENT)
            self.y += 29

        if self.y + 72 > _BOTTOM:
            self.new_page()
        heading()
        for label, detail, symbol in rows:
            x = _MARGIN + (23 if symbol else 0)
            width = _WIDTH - _MARGIN - x
            header = self.text.wrap(label, width, 10) if label else []
            body = self.text.wrap(detail, width, 10) if detail else []
            lines = [(line, True) for line in header] + [(line, False) for line in body]
            if self.y + min(len(lines), 3) * _LINE > _BOTTOM:
                self.new_page()
                heading(continued=True)
            color = _ALERT if symbol == "alert" else _ACCENT
            if symbol:
                self.icon(_MARGIN + 8, self.y + 6, symbol, color)
            for line, is_label in lines:
                if self.y + _LINE > _BOTTOM:
                    self.new_page()
                    heading(continued=True)
                self.text.write(self.page, x, self.y + 9, line, color=color if is_label else _INK)
                self.y += _LINE
            self.y += 8
        self.y += 10

    def table(self, title: str, columns: tuple[tuple[str, int], ...], rows: list[tuple[str, ...]]) -> None:
        def heading(continued: bool = False) -> None:
            label = f"{title} (continued)" if continued else title
            self.text.write(self.page, _MARGIN, self.y + 11, label, size=12, bold=True, color=_ACCENT)
            self.y += 18
            self.line(self.y)
            x = _MARGIN
            for name, width in columns:
                self.text.write(self.page, x + 7, self.y + 14, name, size=9, bold=True)
                x += width
            self.y += 20

        for index, row in enumerate(rows):
            wrapped = [self.text.wrap(value, width - 14) if value else [""] for value, (_, width) in zip(row, columns)]
            # Short rows stay together. Longer rows can continue even beyond a full page.
            needed = min(10 + _LINE * max(map(len, wrapped)), 80)
            if index == 0:
                if self.y + 38 + needed > _BOTTOM:
                    self.new_page()
                heading()
            elif self.y + needed > _BOTTOM:
                self.new_page()
                heading(continued=True)
            self.y += 5
            for parts in zip_longest(*wrapped, fillvalue=""):
                if self.y + _LINE + 5 > _BOTTOM:
                    self.new_page()
                    heading(continued=True)
                    self.y += 5
                x = _MARGIN
                for part, (_, width) in zip(parts, columns):
                    self.text.write(self.page, x + 7, self.y + 10, part)
                    x += width
                self.y += _LINE
            self.y += 5
            self.line(self.y)
        self.y += 12

    def number_pages(self) -> None:
        for index, page in enumerate(self.pdf, 1):
            self.page = page
            self.line(744)
            reference = self.text.wrap(f"Case reference  {self.summary.case_id}", 390, 8)[0]
            self.text.write(page, _MARGIN, 765, reference, size=8, color=_MUTED)
            self.text.write(page, 490, 765, f"Page {index} of {len(self.pdf)}", color=_MUTED)


def _field_label(path: str, values: dict[str, FieldValue]) -> str:
    leaf = path.rsplit(".", 1)[-1]
    if slot := re.fullmatch(r"course_(\d+)_(name|crn)", leaf):
        number, kind = slot.groups()
        return f"Requested course {number}" if kind == "name" else f"Course {number} reference number"
    if score := _TEST_SCORE_PATH.fullmatch(path):
        test, date_key, subject = score.groups()
        date = _test_date(date_key)
        title = f"{test.upper()} {subject.replace('_', ' ')}"
        return f"{title} ({date})" if date else title
    return _LABELS.get(leaf) or _mask_ssn_like(_course_field_label(path, values))


def _test_date(date_key: str | None) -> str:
    if not date_key or date_key == "nodate":
        return ""
    patterns = {6: ("%Y%m",), 8: ("%m%d%Y", "%Y%m%d")}
    for pattern in patterns.get(len(date_key), ()):
        try:
            date = datetime.strptime(date_key, pattern)
        except ValueError:
            continue
        if 1900 <= date.year <= 2100 and date.strftime(pattern) == date_key:
            return date.strftime("%b %Y" if pattern == "%Y%m" else "%b %d, %Y")
    return _mask_ssn_like(date_key)


def _date_time(value: str) -> str:
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return value
    if timestamp.tzinfo is None:
        return f"{timestamp:%b %d, %Y · %H:%M}"
    return f"{timestamp.astimezone(timezone.utc):%b %d, %Y · %H:%M} UTC"


def _mask_ssn_like(text: str) -> str:
    return re.sub(r"(?<!\d)(?:\d{3}-\d{2}-\d{4}|\d{9})(?!\d)", "[withheld]", text)


def _plain_paths(text: str, values: dict[str, FieldValue]) -> str:
    expanded = re.sub(
        r"(?:fields\.[\w.]+|(?:terms|tests)\[[^\]\n]+\](?:\.courses\[[^\]\n]+\])?(?:\.\w+)+)",
        lambda match: _field_label(match[0].rstrip("."), values) + ("." if match[0].endswith(".") else ""),
        text.removeprefix("definition_difference: "),
    )
    return _mask_ssn_like(expanded)


def _document_label(doc: SourceDocument) -> str:
    return _DOCUMENTS.get(doc.label, doc.label.replace("_", " ").capitalize())


def _sources(evidence: list[Evidence], documents: list[SourceDocument]) -> str:
    labels = []
    for item in evidence:
        eligible = [doc for doc in documents if item.page is None or item.page in doc.pages]
        exact = [doc for doc in eligible if item.document_id == doc.id]
        candidates = exact or [doc for doc in eligible if item.document_id in doc.previous_ids]
        label = _document_label(candidates[0]) if len(candidates) == 1 else ""
        if label and item.page:
            labels.append(f"{label} · p. {item.page}")
        elif label:
            labels.append(label)
        elif item.page:
            labels.append(f"Packet p. {item.page}")
        elif item.method == "roster":
            labels.append("Roster")
    return ", ".join(dict.fromkeys(labels))


def _sensitive(path: str | None) -> bool:
    return path is not None and path.rsplit(".", 1)[-1] in {"ssn", "social_security_number"}


def _override_blockers(event: AuditEvent) -> list[Issue]:
    entries = event.detail.get("blocking_issues")
    blockers = []
    if isinstance(entries, list):
        for entry in entries:
            try:
                blockers.append(Issue.model_validate(entry))
            except ValidationError:
                continue
    return blockers


def _issue_text(issue: Issue, values: dict[str, FieldValue], documents: list[SourceDocument]) -> str:
    message = _plain_paths(issue.message, values)
    if _sensitive(issue.path):
        message = f"Social Security number · {issue.kind.replace('_', ' ')}"
    return "\n".join(filter(None, (
        message,
        _field_label(issue.path, values) if issue.path and issue.path not in issue.message
        and not _sensitive(issue.path) else "",
        _sources(issue.evidence, documents),
    )))


def _activity_row(event: AuditEvent, values: dict[str, FieldValue],
                  documents: list[SourceDocument]) -> tuple[str, str]:
    override = event.kind == "approve" and event.detail.get("override")
    action = "Approval override" if override else _REVIEW_ACTIONS[event.kind]
    actor = "Counselor (signed in)" if event.actor.startswith("https://") and "#" in event.actor else event.actor
    details = []
    if event.path:
        details.append(_field_label(event.path, values))
    if event.kind == "correct":
        details.append("Values withheld" if _sensitive(event.path) else f"{_display(event.old)} → {_display(event.new)}")
    if event.reason:
        details.append("Reason withheld from this summary" if _sensitive(event.path) else _plain_paths(event.reason, values))
    if source := _sources(event.evidence, documents):
        details.append(source)
    if override:
        details.extend(f"Blocker at approval: {_issue_text(issue, values, documents)}"
                       for issue in _override_blockers(event))
    return f"{action}\n{actor}\n{_date_time(event.ts)}", "\n".join(details)


def _value_row(label: str, field: FieldValue, documents: list[SourceDocument]) -> tuple[str, str, str]:
    value = field.raw if field.state in {"present", "conflicting"} and field.raw else field.state.replace("_", " ").capitalize()
    state = "Corrected" if field.corrected else {
        "present": "Check reading" if field.needs_review else "",
        "conflicting": "Conflicting readings",
    }.get(field.state, "")
    source = _sources(field.evidence, documents)
    if _sensitive(field.path):
        value = "Values withheld"
    elif field.state == "conflicting" or field.corrected:
        for candidate in field.candidates:
            reading = _display(candidate.raw)
            citation = _sources([candidate.evidence], documents) if candidate.evidence else ""
            value += f"\nAlternative: {reading}" + (f" ({citation})" if citation else "")
    return label, value, "\n".join(filter(None, (state, source)))


def _render_summary(pdf: pymupdf.Document, summary: ReviewSummary, text: _Text) -> None:
    values = {value.path: value for value in summary.student.values()}
    values.update(summary.values)
    def shown(path: str) -> str:
        item = values.get(path)
        return item.raw.strip() if item and item.raw and item.state == "present" else ""

    name = shown("fields.student.name") or " ".join(filter(None, (
        shown("fields.student.first_name"), shown("fields.student.last_name"),
    ))) or "Student name unverified"
    approval = next((event for event in reversed(summary.audit) if event.kind == "approve"), None)
    layout = _SummaryLayout(pdf, summary, text)
    override = approval if approval and summary.status == "approved" and approval.detail.get("override") else None
    documents = summary.documents
    eligibility_messages = {f"{rule.title}: {rule.reason}" for rule in summary.rules
                            if rule.outcome in {"unknown", "needs_review"}}
    packet_issues = [issue for issue in summary.open_issues if not (
        issue.kind == "rule_unknown" and issue.severity != "blocking" and issue.message in eligibility_messages
    )]
    blocking_count = sum(issue.severity == "blocking" for issue in summary.open_issues)
    layout.title(name, override is not None, blocking_count, len(summary.open_issues) - blocking_count)
    follow_up = summary.follow_up
    follow_up_note = _plain_paths(follow_up.note, values) if follow_up and follow_up.note else ""
    inline_note = layout.context(summary.roster_id, _date_time(follow_up.due_at) if follow_up else None,
                                 "" if override else follow_up_note)
    if override:
        layout.entries("Approval override", [
            *((f"Blocker at approval {index}", _issue_text(issue, values, documents), "alert")
              for index, issue in enumerate(_override_blockers(override), 1)),
            ("Reason", _plain_paths(override.reason, values) if override.reason else "Not recorded", ""),
        ])
    if packet_issues:
        level = {"blocking": "Blocking", "warning": "Warning", "info": "Information"}
        issues = sorted(packet_issues, key=lambda issue: list(level).index(issue.severity))
        layout.entries("Open review items", [
            (level[issue.severity], _issue_text(issue, values, documents),
             "alert" if issue.severity == "blocking" else "") for issue in issues
        ])
    if follow_up_note and not inline_note:
        layout.entries("Follow-up note", [("", follow_up_note, "clock")])
    gpa_fields = [path for path in _GPA_FIELDS if path in values and values[path].state != "missing"]
    gpa_rows = [
        _value_row(_field_label(path, values), values[path], documents) for path in gpa_fields
    ]

    scores: dict[tuple[str, str | None], list[tuple[str, str]]] = {}
    for path, value in values.items():
        if value.state not in {"missing", "not_applicable"} and (score := _TEST_SCORE_PATH.fullmatch(path)):
            test, date_key, subject = score.groups()
            scores.setdefault((test, date_key), []).append((subject, path))
    score_groups = []
    for (test, date_key), test_scores in scores.items():
        if test.casefold() == "act":
            test_scores.sort(key=lambda score: _ACT_ORDER.index(score[0]) if score[0] in _ACT_ORDER else len(_ACT_ORDER))
        date = _test_date(date_key) or "Date not recorded"
        score_groups.append((f"{_mask_ssn_like(test.upper())} scores · {date}", [
            _value_row(_SCORE_NAMES.get(subject, subject.replace("_", " ").capitalize()), values[path], documents)
            for subject, path in test_scores
        ]))

    selected = dict.fromkeys((*_KEY_FIELDS, *(path for path in values
        if re.fullmatch(r"fields\.application\.course_\d+_(?:name|crn)", path))))
    highlights = [path for path in selected if path in values and values[path].state != "missing"]
    application_rows = [
        _value_row(_field_label(path, values), values[path], documents) for path in highlights
    ]
    document_rows = [
        (_document_label(doc), ("p. " if len(doc.pages) == 1 else "pp. ") + ", ".join(map(str, doc.pages)), "")
        for doc in documents
    ]
    left = [(title, rows) for title, rows in (("GPA", gpa_rows), ("Application details", application_rows)) if rows]
    right = []
    for title, rows in score_groups:
        shared = rows[0][2]
        if len(rows) > 1 and shared and all(detail == shared for _, _, detail in rows):
            rows = [(label, value, "") for label, value, _ in rows] + [("", "", f"All scores · {shared}")]
        right.append((title, rows))
    right.append(("Documents on file", document_rows or [("No classified documents", "", "")]))
    if not layout.record((left, right)):
        if gpa_rows:
            layout.table("GPA", _VALUE_COLUMNS, gpa_rows)
        for title, rows in score_groups:
            layout.table(title, (("Score", 177), ("Value", 132), ("Review / source", 219)), rows)
        layout.documents(documents)
        if application_rows:
            layout.table("Application details", (("Field", 177), ("Value", 170), ("Review / source", 181)), application_rows)
    displayed = {*gpa_fields, *highlights, *(path for group in scores.values() for _, path in group)}
    disputes = [path for path, value in values.items() if (value.state == "conflicting" or (value.corrected and value.candidates))
                and path not in displayed]
    if disputes:
        layout.table("Alternative readings", (("Field", 177), ("Readings", 215), ("Source", 136)), [
            _value_row(_field_label(path, values), values[path], documents) for path in disputes
        ])

    if summary.rules or summary.rule_version_stale:
        rows = []
        if summary.rule_version_stale:
            rows.append(("", "Results use an earlier ruleset. Recheck eligibility against the current rules.", "alert"))
        if summary.rules_source_name:
            rows.append(("", f"Ruleset: {summary.rules_source_name}", ""))
        for rule in summary.rules:
            details = [_plain_paths(rule.reason, values)]
            if rule.source:
                details.append(f"Source: {rule.source}")
            rows.append((f"{_OUTCOMES[rule.outcome]}  |  {rule.title}", "\n".join(filter(None, details)), ""))
        layout.entries("Documented eligibility checks", rows)

    reviews = [event for event in reversed(summary.audit)
               if event.kind in _REVIEW_ACTIONS and (event.kind != "match" or event.detail.get("manual"))]
    if reviews:
        rows = []
        for event in reviews:
            action, details = _activity_row(event, values, documents)
            title, _, byline = action.partition("\n")
            rows.append((" · ".join((title, *byline.splitlines())), details, ""))
        layout.entries("Counselor activity", rows)
    layout.number_pages()


def build_summary_pdf(summary: ReviewSummary) -> bytes:
    with pymupdf.open() as pdf:
        pdf.set_metadata({"title": "DualPath · Dual-credit review summary"})
        _render_summary(pdf, summary, _Text())
        pdf.subset_fonts()
        return pdf.tobytes(garbage=3, deflate=True)


def _source_page(pdf: pymupdf.Document, text: _Text, filename: str, number: int,
                 width: float, height: float) -> tuple[pymupdf.Page, pymupdf.Rect]:
    page_width = max(width, _WIDTH)
    label = text.wrap(f"Source {_display(filename)} p.{number}", page_width - 2 * _MARGIN)
    margin = 18 + len(label) * _LINE
    page = pdf.new_page(width=page_width, height=height + margin)
    for index, line in enumerate(label):
        text.write(page, _MARGIN, 19 + index * _LINE, line, color=_MUTED)
    left = (page_width - width) / 2
    return page, pymupdf.Rect(left, margin, left + width, margin + height)


def _append_source(pdf: pymupdf.Document, text: _Text, source: bytes, filename: str) -> None:
    if source.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8")):
        page, rect = _source_page(pdf, text, filename, 1, _WIDTH, _HEIGHT)
        page.insert_image(rect + (18, 18, -18, -18), stream=source)
        return
    if b"%PDF-" not in source[:1024]:
        raise ValueError("Unsupported source file")
    with pymupdf.open(stream=source, filetype="pdf") as original:
        if original.needs_pass or not len(original):
            raise ValueError("Source PDF has no readable pages")
        original.bake()
        for index, original_page in enumerate(original):
            bounds = original_page.rect
            page, rect = _source_page(pdf, text, filename, index + 1, bounds.width, bounds.height)
            if original_page.get_contents():
                page.show_pdf_page(rect, original, index)


class PacketPdfTooLarge(ValueError):
    def __init__(self) -> None:
        super().__init__("Packet PDF exceeds the download size limit. Export the Summary PDF instead.")


def build_packet_pdf(summary: ReviewSummary, source: bytes, filename: str, *,
                     max_bytes: int | None = None) -> bytes:
    with pymupdf.open() as pdf:
        pdf.set_metadata({"title": "DualPath · Reviewed application packet"})
        text = _Text()
        _render_summary(pdf, summary, text)
        summary_pages = len(pdf)
        try:
            _append_source(pdf, text, source, filename)
        except (RuntimeError, ValueError):
            if len(pdf) > summary_pages:
                pdf.delete_pages(summary_pages, len(pdf) - 1)
            page, rect = _source_page(pdf, text, filename, 1, _WIDTH, _HEIGHT)
            text.write(page, _MARGIN, rect.y0 + 35, "Source unreadable", size=16, bold=True, color=_ALERT)
            text.write(page, _MARGIN, rect.y0 + 56, "The uploaded file could not be included in this packet.")
        pdf.subset_fonts()
        data = pdf.tobytes(garbage=3, deflate=True)
        if max_bytes is None or len(data) <= max_bytes:
            return data
        try:
            pdf.rewrite_images(dpi_threshold=230, dpi_target=200, quality=85, bitonal=False)
            data = pdf.tobytes(garbage=4, deflate=True)
        except (RuntimeError, ValueError) as exc:
            raise PacketPdfTooLarge() from exc
        if len(data) > max_bytes:
            raise PacketPdfTooLarge()
        return data
