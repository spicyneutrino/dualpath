"""Drawing canvas for synthetic documents. Every value a template draws goes through `GroundTruth.set`, so the
ground truth is exactly what the page shows, with its page and bounding box (PDF points, origin top-left).

Locators name one Reading in the DocumentRecord:
  ("field", path)                         fields[path]
  ("term", ti, col)                       terms[ti].<col>          col: label | grade_level | credits_total | ...
  ("course", ti, ci, col)                 terms[ti].courses[ci].<col>  col: name | final | credit | quality_points
                                          | "marks:<HEADER>"
  ("test", i, col)                        tests[i].<col>           col: location | "score:<key>"
"""

from __future__ import annotations

import copy
import io
import math
import random
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

import matplotlib
import pymupdf
from PIL import Image, ImageDraw, ImageFont

from ..schema import CourseRow, DocumentRecord, Reading, TermBlock, TestRecord

PAGE_SIZES = {"letter": (612, 792), "legal": (612, 1008), "a4": (595, 842)}
BANNER = "SYNTHETIC SAMPLE - FICTIONAL DATA - NOT AN OFFICIAL RECORD"
FONTS = {"sans": ("helv", "hebo"), "serif": ("tiro", "tibo"), "mono": ("cour", "cobo")}
INK = [(0.08, 0.12, 0.45), (0.1, 0.1, 0.1), (0.05, 0.2, 0.5)]
MPL_FONTS = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
HAND_FONTS = ["DejaVuSans-Oblique.ttf", "DejaVuSerif-Italic.ttf", "DejaVuSansMono-Oblique.ttf"]
Rect = tuple[float, float, float, float]


@dataclass
class Box:
    locator: tuple
    page: int  # 1-based
    rect: Rect  # x0, y0, x1, y1 in PDF points
    mode: str  # typed | composite (joined from several printed cells) | handwritten | checkbox | signature | redaction | seal | blank


@dataclass
class GroundTruth:
    record: DocumentRecord = field(default_factory=DocumentRecord)
    boxes: list[Box] = field(default_factory=list)
    annotations: list[dict] = field(default_factory=list)

    def new_term(self, school_year: str) -> int:
        """school_year is the alignment key (not scored); label and totals are set when drawn."""
        self.record.terms.append(TermBlock(school_year=Reading(value=school_year)))
        return len(self.record.terms) - 1

    def new_course(self, ti: int) -> int:
        self.record.terms[ti].courses.append(CourseRow(name=Reading(status="blank")))
        return len(self.record.terms[ti].courses) - 1

    def new_test(self, test: str, date: str) -> int:
        """test name and date are alignment keys (not scored); scores and location are set when drawn."""
        self.record.tests.append(TestRecord(test=Reading(value=test), date=Reading(value=date)))
        return len(self.record.tests) - 1

    def set(self, loc: tuple, value: str | None, page: int, rect: Rect, mode: str = "typed",
            status: str | None = None, note: str | None = None) -> None:
        st = status or ("present" if value not in (None, "") else "blank")
        r = Reading(value=value if st == "present" else None, status=st, page=page,
                    evidence=f"{mode}{': ' + note if note else ''}")
        _assign(self.record, loc, r)
        self.boxes.append(Box(loc, page, tuple(round(v, 2) for v in rect), mode))

    def annotate(self, kind: str, loc: tuple, note: str = "") -> None:
        """kind: in_progress | conflict | intentionally_blank | redacted | masked | derived."""
        self.annotations.append({"kind": kind, "locator": list(loc), "note": note})

    def observable(self, visibility: list[dict]) -> DocumentRecord:
        """Record as seen after augmentation. visibility[i] = {"visible": fraction, "cause": str} for boxes[i].
        Mostly hidden values become illegible (or redacted when a redaction box covers them); partly hidden
        ones keep their value and are flagged needs_review, so strict metrics can exclude them."""
        rec = copy.deepcopy(self.record)
        for box, vis in zip(self.boxes, visibility):
            r = _get(rec, box.locator)
            if r is None or r.status != "present":
                continue
            if vis["visible"] < 0.5 and box.locator[0] == "course" and box.locator[3] == "name":
                # the name is the row's alignment key: keep it, but never score it as readable
                r.needs_review = True
                r.evidence = f"{r.evidence}; hidden by {vis['cause']}, kept as row key"
            elif vis["visible"] < 0.5:
                status = "redacted" if vis["cause"] == "redaction" else "illegible"
                _assign(rec, box.locator, Reading(status=status, page=r.page, needs_review=status == "illegible",
                                                  evidence=f"{r.evidence}; hidden by {vis['cause']}"))
            elif vis["visible"] < 0.95:
                r.needs_review = True
                r.evidence = f"{r.evidence}; partly hidden by {vis['cause']}"
        return rec


def _target(rec: DocumentRecord, loc: tuple):
    kind = loc[0]
    if kind == "field":
        return rec.fields, loc[1], "dict"
    if kind == "term":
        return rec.terms[loc[1]], loc[2], "attr"
    if kind == "course":
        row = rec.terms[loc[1]].courses[loc[2]]
        if loc[3].startswith("marks:"):
            return row.marks, loc[3].split(":", 1)[1], "dict"
        return row, loc[3], "attr"
    if kind == "test":
        t = rec.tests[loc[1]]
        if loc[2].startswith("score:"):
            return t.scores, loc[2].split(":", 1)[1], "dict"
        return t, loc[2], "attr"
    raise ValueError(f"bad locator {loc}")


def _assign(rec: DocumentRecord, loc: tuple, r: Reading) -> None:
    obj, key, how = _target(rec, loc)
    if how == "dict":
        obj[key] = r
    else:
        setattr(obj, key, r)


def _get(rec: DocumentRecord, loc: tuple) -> Reading | None:
    obj, key, how = _target(rec, loc)
    return obj.get(key) if how == "dict" else getattr(obj, key)


@dataclass
class TableStyle:
    font: str = "sans"
    size: float = 7.5
    row_h: float = 12.0
    pad: float = 2.5
    borders: str = "grid"  # grid | horizontal | outer | none
    header_fill: float | None = 0.88  # gray level, None for no fill
    header_bold: bool = True
    zebra: float | None = None
    line_w: float = 0.5


@dataclass
class Col:
    header: str
    width: float
    align: str = "left"  # left | center | right


class Doc:
    """One rendered document (one PDF). Templates draw on pages; ground truth accumulates in `gt`."""

    def __init__(self, template_id: str, size: str = "letter", landscape: bool = False, seed: int = 0):
        w, h = PAGE_SIZES[size]
        self.size = (h, w) if landscape else (w, h)
        self.template_id = template_id
        self.pdf = pymupdf.open()
        self.gt = GroundTruth()
        self.pages: list[Page] = []
        self.rng = random.Random(seed)

    def page(self) -> Page:
        p = Page(self, self.pdf.new_page(width=self.size[0], height=self.size[1]), len(self.pages) + 1)
        self.pages.append(p)
        p._chrome()
        return p

    def finish(self) -> bytes:
        n = len(self.pages)
        for p in self.pages:
            p.pg = self.pdf[p.n - 1]  # earlier page handles go stale once later pages are added
            p.text(self.size[0] / 2, self.size[1] - 10, f"{BANNER}  |  {self.template_id}  |  page {p.n} of {n}",
                   size=5.5, color=(0.45, 0.45, 0.45), align="center")
        self.pdf.set_metadata({"producer": "dualpath synthetic generator", "creator": "dualpath",
                               "title": f"SYNTHETIC {self.template_id}", "creationDate": "D:20260101000000",
                               "modDate": "D:20260101000000"})
        return self.pdf.tobytes(garbage=3, deflate=True, no_new_id=True)


class Page:
    def __init__(self, doc: Doc, pg: pymupdf.Page, n: int):
        self.doc, self.pg, self.n = doc, pg, n
        self.w, self.h = pg.rect.width, pg.rect.height

    @property
    def gt(self) -> GroundTruth:
        return self.doc.gt

    def _chrome(self) -> None:
        cx, cy = self.w / 2, self.h / 2
        self.pg.insert_text((cx - 150, cy + 60), "SYNTHETIC", fontsize=72, fontname="hebo", color=(0.93, 0.93, 0.93),
                            morph=(pymupdf.Point(cx, cy), pymupdf.Matrix(1, 1).prerotate(35)))
        self.text(self.w / 2, 11, BANNER, size=6, color=(0.4, 0.4, 0.4), align="center")

    # ---------------------------------------------------------------- primitives
    def text(self, x: float, y: float, s: str, size: float = 9, font: str = "sans", bold: bool = False,
             color=(0, 0, 0), align: str = "left") -> Rect:
        """Draw `s` with its baseline at y. Returns the text's bounding box."""
        fname = FONTS[font][1 if bold else 0]
        width = pymupdf.get_text_length(s, fontname=fname, fontsize=size)
        x0 = x - width if align == "right" else x - width / 2 if align == "center" else x
        if s:
            self.pg.insert_text((x0, y), s, fontsize=size, fontname=fname, color=color)
        return (x0, y - size * 0.8, x0 + width, y + size * 0.22)

    def width(self, s: str, size: float = 9, font: str = "sans", bold: bool = False) -> float:
        return pymupdf.get_text_length(s, fontname=FONTS[font][1 if bold else 0], fontsize=size)

    def line(self, x0, y0, x1, y1, w: float = 0.6, color=(0, 0, 0)) -> None:
        self.pg.draw_line((x0, y0), (x1, y1), color=color, width=w)

    def rect(self, r: Rect, w: float = 0.6, color=(0, 0, 0), fill=None) -> None:
        self.pg.draw_rect(pymupdf.Rect(*r), color=color if w else None, fill=fill, width=w)

    def wrap(self, rect: Rect, s: str, size: float = 8, font: str = "sans", align: int = 0) -> float:
        """Flowing paragraph text; returns unused height (negative when it did not fit)."""
        return self.pg.insert_textbox(pymupdf.Rect(*rect), s, fontsize=size, fontname=FONTS[font][0], align=align)

    # ---------------------------------------------------------------- ground-truth values
    def value(self, loc: tuple, value: str | None, x: float, y: float, size: float = 9, font: str = "sans",
              bold: bool = False, align: str = "left", hand: bool = False, redact: bool = False,
              min_w: float = 40, note: str | None = None) -> Rect:
        """Draw a value and record it. `redact` draws a black box (nothing in the text layer, status redacted).
        `hand` renders it as handwriting (an image, no text layer). None or "" records a blank field."""
        if redact:
            w = max(min_w, self.width(value or "XXXXXXXX", size, font) + 6)
            x0 = x - w if align == "right" else x - w / 2 if align == "center" else x
            r = (x0 - 2, y - size * 0.95, x0 + w, y + size * 0.35)
            self.rect(r, w=0, fill=(0, 0, 0))
            self.gt.set(loc, None, self.n, r, "redaction", status="redacted", note=note)
            return r
        if value in (None, ""):
            w = min(min_w, 60)
            x0 = x - w if align == "right" else x - w / 2 if align == "center" else x
            r = (x0, y - size * 0.8, x0 + w, y + size * 0.22)
            self.gt.set(loc, None, self.n, r, "blank", note=note)
            return r
        r = self.handwriting(x, y, value, size=size * 1.25, align=align) if hand else \
            self.text(x, y, value, size, font, bold, align=align)
        self.gt.set(loc, value, self.n, r, "handwritten" if hand else "typed", note=note)
        return r

    def label_value(self, loc: tuple, label: str, value: str | None, x: float, y: float, size: float = 9,
                    line_to: float | None = None, **kw) -> Rect:
        """`Label: value` on one baseline with an optional fill-in rule under the value."""
        lr = self.text(x, y, label, size, kw.get("font", "sans"), bold=True)
        vx = lr[2] + 4
        if line_to:
            self.line(vx, y + 2, line_to, y + 2, w=0.4)
        return self.value(loc, value, vx + 2, y, size=size, **kw)

    def checkbox(self, x: float, y: float, checked: bool, size: float = 8, label: str = "", shape: str = "box",
                 hand: bool = False) -> Rect:
        """Box (or circle) whose top-left is (x, y), optional label to its right. Returns the box+label rect."""
        r = (x, y, x + size, y + size)
        if shape == "circle":
            self.pg.draw_circle((x + size / 2, y + size / 2), size / 2, color=(0, 0, 0), width=0.6)
            if checked:
                self.pg.draw_circle((x + size / 2, y + size / 2), size / 4, color=(0, 0, 0), fill=(0, 0, 0))
        else:
            self.rect(r, w=0.6)
            if checked:
                c = INK[0] if hand else (0, 0, 0)
                self.line(x + 1.5, y + size * 0.55, x + size * 0.42, y + size - 1.5, w=1.1, color=c)
                self.line(x + size * 0.42, y + size - 1.5, x + size - 1, y + 1, w=1.1, color=c)
        end = x + size
        if label:
            lr = self.text(x + size + 3, y + size * 0.85, label, size=size)
            end = lr[2]
        return (x, y, end, y + size)

    def choice(self, loc: tuple, options: list[str], selected: str | None, x: float, y: float, size: float = 8,
               gap: float = 14, shape: str = "box", hand: bool = False) -> Rect:
        """A row of labelled checkboxes recorded as one value: the selected option's label (blank if none)."""
        x0, cx = x, x
        for opt in options:
            r = self.checkbox(cx, y, opt == selected, size, opt, shape, hand)
            cx = r[2] + gap
        rect = (x0, y, cx - gap, y + size)
        self.gt.set(loc, selected, self.n, rect, "checkbox")
        return rect

    def handwriting(self, x: float, y: float, s: str, size: float = 11, align: str = "left",
                    rng: random.Random | None = None) -> Rect:
        """Jittered italic glyphs rendered to a transparent image (no text layer). Baseline at y."""
        rng = rng or self.doc.rng
        png, w_pt, h_pt = _hand_png(s, size, rng.randrange(1 << 30))
        x0 = x - w_pt if align == "right" else x - w_pt / 2 if align == "center" else x
        r = (x0, y - h_pt * 0.78, x0 + w_pt, y + h_pt * 0.22)
        self.pg.insert_image(pymupdf.Rect(*r), stream=png)
        return r

    def signature(self, loc: tuple | None, r: Rect, signed: bool, rng: random.Random | None = None) -> Rect:
        """Random cursive-like scribble inside r (never a real signature). Recorded as a yes/no field."""
        rng = rng or self.doc.rng
        if signed:
            x0, y0, x1, y1 = r
            mid = (y0 + y1) / 2
            n = rng.randint(5, 9)
            pts = [pymupdf.Point(x0 + (x1 - x0) * (0.05 + 0.85 * i / n) + rng.uniform(-4, 4),
                                 mid + rng.uniform(-0.38, 0.38) * (y1 - y0)) for i in range(n + 1)]
            sh = self.pg.new_shape()
            for a, b in zip(pts, pts[1:]):
                c1 = pymupdf.Point(a.x + rng.uniform(-6, 10), a.y + rng.uniform(-9, 9))
                c2 = pymupdf.Point(b.x + rng.uniform(-10, 6), b.y + rng.uniform(-9, 9))
                sh.draw_bezier(a, c1, c2, b)
            sh.finish(color=rng.choice(INK), width=rng.uniform(0.7, 1.2), closePath=False)
            sh.commit()
        if loc:
            self.gt.set(loc, "yes" if signed else "no", self.n, r, "signature")
        return r

    def seal(self, loc: tuple | None, cx: float, cy: float, radius: float, text: str = "SYNTHETIC SEAL") -> Rect:
        """Embossed-style ring seal with fictional text. Recorded as a yes field when loc is given."""
        gray = (0.55, 0.55, 0.6)
        self.pg.draw_circle((cx, cy), radius, color=gray, width=1.2)
        self.pg.draw_circle((cx, cy), radius * 0.78, color=gray, width=0.6)
        for i, ch in enumerate(text):
            a = math.pi * (1.1 + 0.8 * i / max(1, len(text) - 1))
            px, py = cx + radius * 0.88 * math.cos(a), cy + radius * 0.88 * math.sin(a)
            self.pg.insert_text((px - 2, py + 2), ch, fontsize=radius * 0.18, fontname="hebo", color=gray,
                                morph=(pymupdf.Point(px, py), pymupdf.Matrix(1, 1).prerotate(math.degrees(a) + 90)))
        self.text(cx, cy + 3, "SAMPLE", size=radius * 0.2, bold=True, color=gray, align="center")
        r = (cx - radius, cy - radius, cx + radius, cy + radius)
        if loc:
            self.gt.set(loc, "yes", self.n, r, "seal")
        return r

    def table(self, x: float, y: float, cols: list[Col], rows: list[list], style: TableStyle | None = None,
              header: bool = True) -> tuple[list[list[Rect]], float]:
        """Rows of cells. A cell is a str, or (str|None, locator) to record it in the ground truth, or
        (str|None, locator, {"hand": True, "redact": True}). Returns cell rects (body rows) and the bottom y."""
        st = style or TableStyle()
        total = sum(c.width for c in cols)
        cy = y
        if header:
            if st.header_fill is not None:
                self.rect((x, cy, x + total, cy + st.row_h), w=0, fill=(st.header_fill,) * 3)
            cx = x
            for c in cols:
                self._cell(cx, cy, c, c.header, st, bold=st.header_bold)
                cx += c.width
            if st.borders in ("grid", "horizontal"):
                self.line(x, cy + st.row_h, x + total, cy + st.row_h, w=st.line_w)
            cy += st.row_h
        rects: list[list[Rect]] = []
        for i, row in enumerate(rows):
            if st.zebra is not None and i % 2:
                self.rect((x, cy, x + total, cy + st.row_h), w=0, fill=(st.zebra,) * 3)
            cx, rr = x, []
            for c, cell in zip(cols, row):
                text, loc, opts = (cell, None, {}) if not isinstance(cell, tuple) else (
                    cell + ({},) if len(cell) == 2 else cell)
                if loc is None:
                    rr.append(self._cell(cx, cy, c, text or "", st))
                else:
                    bx = cx + st.pad if c.align == "left" else cx + c.width - st.pad if c.align == "right" else cx + c.width / 2
                    rr.append(self.value(loc, text, bx, cy + st.row_h - st.pad - 1.5, size=st.size, font=st.font,
                                         align=c.align, min_w=c.width - 2 * st.pad, **opts))
                cx += c.width
            rects.append(rr)
            if st.borders == "horizontal":
                self.line(x, cy + st.row_h, x + total, cy + st.row_h, w=st.line_w * 0.6, color=(0.5, 0.5, 0.5))
            cy += st.row_h
        if st.borders == "grid":
            cx = x
            for c in cols:
                self.line(cx, y, cx, cy, w=st.line_w)
                cx += c.width
            self.line(cx, y, cx, cy, w=st.line_w)
            for k in range(len(rows) + (1 if header else 0) + 1):
                self.line(x, y + k * st.row_h, x + total, y + k * st.row_h, w=st.line_w)
        elif st.borders == "outer":
            self.rect((x, y, x + total, cy), w=st.line_w)
        return rects, cy

    def _cell(self, cx: float, cy: float, c: Col, s: str, st: TableStyle, bold: bool = False) -> Rect:
        bx = cx + st.pad if c.align == "left" else cx + c.width - st.pad if c.align == "right" else cx + c.width / 2
        return self.text(bx, cy + st.row_h - st.pad - 1.5, s, st.size, st.font, bold, align=c.align)


@lru_cache(maxsize=8)
def _font(name: str, px: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(MPL_FONTS / name), px)


def _hand_png(s: str, size_pt: float, seed: int) -> tuple[bytes, float, float]:
    """Render handwriting-like text at 300 dpi: per-glyph size, rotation and baseline jitter, ink color."""
    rng = random.Random(seed)
    scale = 300 / 72
    px = max(8, int(size_pt * scale))
    font = _font(rng.choice(HAND_FONTS), px)
    ink = tuple(int(255 * c) for c in rng.choice(INK)) + (255,)
    glyphs = []
    for ch in s:
        f = _font(font.path.split("/")[-1], max(8, int(px * rng.uniform(0.9, 1.1))))
        w = int(f.getlength(ch)) + 2
        g = Image.new("RGBA", (w + 6, int(px * 1.6)), (0, 0, 0, 0))
        ImageDraw.Draw(g).text((3, int(px * 0.2)), ch, font=f, fill=ink)
        glyphs.append((g.rotate(rng.uniform(-7, 7), resample=Image.BICUBIC, expand=False), w))
    width = sum(w + 2 for _, w in glyphs) + px // 2 + 12  # room for spacing jitter and the last glyph's overhang
    img = Image.new("RGBA", (max(1, width), int(px * 1.8)), (0, 0, 0, 0))
    cx = 4
    for g, w in glyphs:
        img.alpha_composite(g, (cx, int(rng.uniform(-0.06, 0.06) * px) + int(px * 0.1)))
        cx += w + rng.randint(-1, 2)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue(), img.width / scale, img.height / scale


def boxes_json(gt: GroundTruth) -> list[dict]:
    return [{**asdict(b), "locator": list(b.locator)} for b in gt.boxes]
