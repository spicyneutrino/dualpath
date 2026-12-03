"""Invented one-page form for Textract fixtures. Run as a script to re-capture them (paid, ~$0.09)."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
FIELDS = [
    {"path": "camper.name", "description": "full name of the camper"},
    {"path": "camper.birth_date", "type": "date"},
    {"path": "camper.city"},
    {"path": "camper.guardian_signature_present", "type": "bool"},
    {"path": "camper.middle_name"},
]
SPEC = {"name": "synthetic", "fields": FIELDS}


def make_png() -> bytes:
    im = Image.new("L", (1700, 1500), 255)
    d = ImageDraw.Draw(im)
    big, body = ImageFont.load_default(size=56), ImageFont.load_default(size=38)
    d.text((120, 90), "Riverside Camp Registration", font=big, fill=0)
    for y, line in enumerate(["Camper Name: Jordan Testwell", "Date of Birth: 01/02/2010",
                              "City: Springfield", "Phone: 555-0142"]):
        d.text((120, 260 + y * 80), line, font=body, fill=0)
    d.text((120, 620), "Activities:   [X] Swimming    [ ] Archery", font=body, fill=0)
    x0, y0, cw, ch = 120, 740, 380, 90
    rows = [["Item", "Qty", "Price"], ["Canoe", "2", "40.00"], ["Tent", "1", "25.50"]]
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            box = (x0 + c * cw, y0 + r * ch, x0 + (c + 1) * cw, y0 + (r + 1) * ch)
            d.rectangle(box, outline=0, width=3)
            d.text((box[0] + 20, box[1] + 22), text, font=body, fill=0)
    d.text((120, 1130), "Guardian Signature:", font=body, fill=0)
    d.line((120, 1260, 800, 1260), fill=0, width=3)
    d.line([(200, 1230), (260, 1180), (310, 1250), (380, 1170), (450, 1240), (560, 1190), (640, 1235)],
           fill=0, width=5, joint="curve")
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def capture() -> None:
    from dualpath.documents import Document, Page
    from dualpath.extractors.textract import analyze_page, build_query, textract_queries_step
    from dualpath.pipeline import Context
    from dualpath.schema import RecordSpec

    png = make_png()
    (HERE / "form.png").write_bytes(png)
    page = Page(1, png)
    doc = Document("synthetic", HERE / "form.png", (page,), frozenset({page.sha256}), frozenset({"textract"}))
    ctx = Context(doc, RecordSpec.model_validate(SPEC))
    for name, feats in {"detect": [], "analyze": ["TABLES", "FORMS", "LAYOUT", "SIGNATURES"]}.items():
        resp, rec = analyze_page(ctx, page, feats, [], "capture")
        (HERE / f"textract_{name}.json").write_text(json.dumps(resp["blocks"], indent=1))
        print(name, rec.cost_usd, rec.cache_hit)
    qs = [{"text": build_query(f), "alias": f.path} for f in ctx.spec.fields]
    resp, rec = analyze_page(ctx, page, ["QUERIES"], qs, "capture")
    (HERE / "textract_queries.json").write_text(json.dumps(resp["blocks"], indent=1))
    print("queries", rec.cost_usd, rec.cache_hit)
    step_res = textract_queries_step(ctx, {"pages": [1]})
    print("step cache hits:", [c.cache_hit for c in step_res.calls])


if __name__ == "__main__":
    sys.exit(capture())
