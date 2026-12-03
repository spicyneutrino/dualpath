"""Drawing helpers shared by the T2 and T3 transcript templates."""

from __future__ import annotations


def draw_name(p, s, x: float, y: float, size: float = 8, font: str = "sans", order: str = "last_first",
              bold: bool = False) -> float:
    """Student name with last and first recorded as separate boxes. Returns the x where the name ends."""
    if order == "last_first":
        parts = [("last", s.last), (None, ", "), ("first", s.first), (None, f" {s.middle}.")]
    else:
        parts = [("first", s.first), (None, f" {s.middle}. "), ("last", s.last)]
    for field, txt in parts:
        r = (p.value(("field", f"student.{field}_name"), txt, x, y, size=size, font=font, bold=bold) if field
             else p.text(x, y, txt, size, font, bold))
        x = r[2]
    return x
