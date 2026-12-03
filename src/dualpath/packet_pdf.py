"""Printable review and source packet exports."""

import re
from collections import defaultdict
from itertools import zip_longest
from unicodedata import category

import pymupdf

from .domain import AuditEvent, FieldValue
from .service import ReviewSummary

_WIDTH, _HEIGHT = 612, 792
_MARGIN, _BOTTOM = 42, 738
_BODY_SIZE, _LINE = 10, 14
_INK = (0.12, 0.18, 0.24)
_MUTED = (0.29, 0.35, 0.41)
_RULE = (0.82, 0.85, 0.88)
_TINT = (0.93, 0.95, 0.97)
_ALERT = (0.51, 0.24, 0.09)
_MODE_LABELS = {
    "fixture": "FIXTURE EXTRACTION - NOT A REAL READ",
    "real": "REAL EXTRACTION",
    "unknown": "EXTRACTION MODE UNKNOWN",
}

_SECTIONS = (
    "Student", "Application", "Certification", "Transcript terms and courses", "Tests", "Other values",
)
_OUTCOMES = {
    "met": "met",
    "not_met": "not_met",
    "unknown": "unknown — Undetermined",
    "needs_review": "needs_review — Review required",
}


def _display(value: str | None) -> str:
    return value if value and value.strip() else "(none)"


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
        self.page = self.pdf.new_page(width=_WIDTH, height=_HEIGHT)
        header = f"Case {self.summary.case_id}  |  Status {self.summary.status}"
        self.y = 37
        for line in self.text.wrap(header, _WIDTH - 2 * _MARGIN):
            self.text.write(self.page, _MARGIN, self.y, line, color=_MUTED)
            self.y += _LINE
        self.line(self.y - 3)
        self.y += 19

    def line(self, y: float) -> None:
        self.page.draw_line((_MARGIN, y), (_WIDTH - _MARGIN, y), color=_RULE, width=0.5)

    def banner(self, label: str, *, attention: bool, size: float = 11) -> None:
        self.page.draw_rect((_MARGIN, self.y, _WIDTH - _MARGIN, self.y + 27),
                            color=None, fill=(0.99, 0.93, 0.85) if attention else _TINT)
        self.text.write(self.page, _MARGIN + 9, self.y + 18, label, size=size, bold=True,
                        color=_ALERT if attention else _INK)
        self.y += 36

    def title(self) -> None:
        self.text.write(self.page, _MARGIN, self.y + 17, "Review summary", size=24, bold=True)
        self.y += 34
        self.banner(_MODE_LABELS[self.summary.extraction_mode],
                    attention=self.summary.extraction_mode != "real", size=13)
        if self.summary.status != "approved":
            self.banner("DRAFT, not approved", attention=True)

    def table(self, title: str, columns: tuple[tuple[str, int], ...], rows: list[tuple[str, ...]],
              *, attention: frozenset[int] = frozenset()) -> None:
        def heading(continued: bool = False) -> None:
            label = f"{title} (continued)" if continued else title
            self.text.write(self.page, _MARGIN, self.y + 11, label, size=12, bold=True)
            self.y += 18
            if columns[0][0]:
                self.page.draw_rect((_MARGIN, self.y, _WIDTH - _MARGIN, self.y + 20), color=None, fill=_TINT)
                x = _MARGIN
                for name, width in columns:
                    self.text.write(self.page, x + 7, self.y + 14, name, size=9, bold=True)
                    x += width
                self.y += 20

        for index, row in enumerate(rows or [("(none)",)]):
            wrapped = [self.text.wrap(value, width - 14) for value, (_, width) in zip(row, columns)]
            # Short rows stay together. Longer rows can continue even beyond a full page.
            needed = min(10 + _LINE * max(map(len, wrapped)), 80)
            if index == 0:
                heading_height = 38 if columns[0][0] else 18
                if self.y + heading_height + needed > _BOTTOM:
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
                    self.text.write(self.page, x + 7, self.y + 10, part,
                                    color=_ALERT if index in attention else _INK)
                    x += width
                self.y += _LINE
            self.y += 5
            self.line(self.y)
        self.y += 12

    def number_pages(self) -> None:
        for index, page in enumerate(self.pdf, 1):
            self.text.write(page, _MARGIN, 765, f"Page {index} of {len(self.pdf)}", color=_MUTED)


def _section(path: str) -> str:
    if path.startswith("terms["):
        return "Transcript terms and courses"
    if path.startswith("tests["):
        return "Tests"
    group = path.removeprefix("fields.").partition(".")[0].title()
    return group if group in _SECTIONS[:3] else "Other values"


def _value_row(path: str, field: FieldValue, correction: AuditEvent | None) -> tuple[str, str, str]:
    details = [_display(field.raw)]
    state = field.state
    if field.corrected:
        state += "\nCorrected"
        details.append(f"Original  {_display(field.original_raw)}")
        if correction:
            details += [f"Corrected by  {_display(correction.actor)}", f"Reason  {_display(correction.reason)}"]
    if field.state == "conflicting" or (field.corrected and field.candidates):
        details.extend(f"Candidate {index}  {_display(candidate.raw)} ({candidate.state})"
                       for index, candidate in enumerate(field.candidates, 1))
    return path, "\n".join(details), state


def _render_summary(pdf: pymupdf.Document, summary: ReviewSummary, text: _Text) -> None:
    layout = _SummaryLayout(pdf, summary, text)
    layout.title()
    text_column = (("", 528),)
    layout.table("Roster match", text_column, [
        (f"Matched  {summary.roster_id}" if summary.roster_id else "Unmatched",),
    ])
    layout.table("Documents", (("Label", 353), ("Pages", 175)), [
        (_display(doc.label), ", ".join(map(str, doc.pages))) for doc in summary.documents
    ])

    values = {value.path: value for value in summary.student.values()}
    values.update(summary.values)
    corrections = {event.path: event for event in summary.audit if event.kind == "correct"}
    sections = defaultdict(list)
    for path, field in values.items():
        sections[_section(path)].append(_value_row(path, field, corrections.get(path)))
    field_columns = (("Path", 195), ("Value", 235), ("State", 98))
    for section in _SECTIONS:
        if sections[section] or section == "Student":
            layout.table(section, field_columns, sections[section])

    layout.table("OPEN ISSUES", (("Severity", 86), ("Issue and path", 442)), [
        (issue.severity, f"{_display(issue.message)}\nPath  {_display(issue.path)}")
        for issue in summary.open_issues
    ])
    rule_rows = [
        (f"{_OUTCOMES[rule.outcome]}  |  {_display(rule.title)} [{rule.rule_id}]\n"
         f"Reason  {_display(rule.reason)}\nSource  {_display(rule.source)}",)
        for rule in summary.rules
    ]
    offset = int(summary.rules_source_name is not None)
    if summary.rules_source_name is not None:
        rule_rows.insert(0, (f"Ruleset  {summary.rules_source_name}",))
    layout.table("Documented rules", text_column, rule_rows,
                 attention=frozenset(index for index, rule in enumerate(summary.rules, offset)
                                     if rule.outcome in {"unknown", "needs_review"}))
    layout.table("AUDIT TRAIL", (("Time / actor / kind", 189), ("Path / change / reason", 339)), [
        (f"{_display(event.ts)}\n{_display(event.actor)}\n{event.kind}",
         f"Path  {_display(event.path)}\n{_display(event.old)} → {_display(event.new)}\n"
         f"Reason  {_display(event.reason)}")
        for event in summary.audit
    ])
    layout.number_pages()


def build_summary_pdf(summary: ReviewSummary) -> bytes:
    with pymupdf.open() as pdf:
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
