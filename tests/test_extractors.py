"""Offline tests for the native, Tesseract and Textract steps. Textract responses are replayed from
fixtures captured once on an invented form (tests/fixtures/synthetic.py)."""

from __future__ import annotations

import io
import json
import shutil
import sys
from pathlib import Path

import pymupdf
import pytest
from PIL import Image

from dualpath import runtime
from dualpath.documents import Document, Page
from dualpath.extractors import native, tesseract, textract
from dualpath.pipeline import STEPS, Context, _load_steps
from dualpath.schema import FieldSpec, RecordSpec

FIX = Path(__file__).parent / "fixtures"
sys.path.insert(0, str(FIX))
import synthetic  # noqa: E402

_load_steps()


def blocks(name: str) -> list[dict]:
    return json.loads((FIX / f"textract_{name}.json").read_text())


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(runtime, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(runtime, "LEDGER", tmp_path / "ledger.jsonl")


def make_ctx(png: bytes | None = None, services=("textract",), approve=True, path="x.png") -> Context:
    page = Page(1, png or synthetic.make_png())
    doc = Document("synthetic", Path(path), (page,), frozenset({page.sha256}) if approve else frozenset(),
                   frozenset(services))
    return Context(doc, RecordSpec.model_validate(synthetic.SPEC))


class FakeTextract:
    """Replays fixture blocks and counts calls."""

    def __init__(self, name: str):
        self.name, self.calls = name, []

    def _resp(self):
        return {"Blocks": blocks(self.name), "DocumentMetadata": {"Pages": 1}, "ResponseMetadata": {"RetryAttempts": 0}}

    def detect_document_text(self, **kw):
        self.calls.append(("detect", kw))
        return self._resp()

    def analyze_document(self, **kw):
        self.calls.append(("analyze", kw))
        return self._resp()


# --- Textract parsing -------------------------------------------------------

def test_detect_blocks_to_pagetext():
    pt = textract.blocks_to_pagetext(1, blocks("detect"), [])
    assert pt.text.splitlines()[:2] == ["Riverside Camp Registration", "Camper Name: Jordan Testwell"]
    assert pt.structured == {"kv": [], "tables_md": [], "layout": [], "signatures": 0, "queries": {}}


def test_analyze_blocks_kv_tables_layout():
    pt = textract.blocks_to_pagetext(1, blocks("analyze"), ["TABLES", "FORMS", "LAYOUT"])
    kv = {e["key"]: e["value"] for e in pt.structured["kv"]}
    assert kv["Camper Name:"] == "Jordan Testwell"
    assert kv["City:"] == "Springfield"
    assert kv["Guardian Signature:"] == ""
    assert pt.structured["tables_md"] == [
        "| Item | Qty | Price |\n| --- | --- | --- |\n| Canoe | 2 | 40.00 |\n| Tent | 1 | 25.50 |"]
    types = [e["type"] for e in pt.structured["layout"]]
    assert types == ["TITLE", "TEXT", "TEXT", "TABLE", "TEXT"]
    assert pt.text.startswith("Riverside Camp Registration\nCamper Name")


def test_layout_order_overrides_line_order():
    b = [
        {"Id": "l1", "BlockType": "LINE", "Text": "right"},
        {"Id": "l2", "BlockType": "LINE", "Text": "left"},
        {"Id": "a", "BlockType": "LAYOUT_TEXT", "Relationships": [{"Type": "CHILD", "Ids": ["l2"]}],
         "Geometry": {"BoundingBox": {"Left": 0, "Top": 0, "Width": 1, "Height": 1}}},
        {"Id": "c", "BlockType": "LAYOUT_LIST", "Relationships": [{"Type": "CHILD", "Ids": ["d"]}],
         "Geometry": {"BoundingBox": {"Left": 0, "Top": 0, "Width": 1, "Height": 1}}},
        {"Id": "d", "BlockType": "LAYOUT_TEXT", "Relationships": [{"Type": "CHILD", "Ids": ["l1"]}],
         "Geometry": {"BoundingBox": {"Left": 0, "Top": 0, "Width": 1, "Height": 1}}},
        {"Id": "s", "BlockType": "SIGNATURE"},
    ]
    pt = textract.blocks_to_pagetext(2, b, ["LAYOUT"])
    assert pt.page == 2
    assert pt.text == "left\nright"
    assert [e["type"] for e in pt.structured["layout"]] == ["TEXT", "LIST"]
    assert pt.structured["signatures"] == 1


def test_query_answers_parse():
    q = textract.parse_queries(blocks("queries"), textract._index(blocks("queries")))
    assert q["camper.name"]["text"] == "Jordan Testwell"
    assert q["camper.birth_date"]["confidence"] > 50
    assert q["camper.city"]["query"] == "What is the camper city?"


# --- query building and mapping ---------------------------------------------

def test_build_query():
    assert textract.build_query(FieldSpec(path="student.first_name")) == "What is the student first name?"
    assert textract.build_query(FieldSpec(path="a.b", description="the thing")) == "What is the a b? (the thing)"
    assert textract.build_query(FieldSpec(path="a.signed", type="bool")).startswith("Is the a signed?")


def test_map_answers_blank_review_and_best_page():
    specs = [FieldSpec(path=p) for p in ("a", "b", "c", "d")]
    qt = {s.path: f"What is {s.path}?" for s in specs}
    answers = {
        1: {"a": {"text": "low", "confidence": 30.0, "alternatives": []},
            "b": {"text": "p1", "confidence": 60.0, "alternatives": []},
            "c": {"text": None, "confidence": None, "alternatives": []}},
        2: {"b": {"text": "p2", "confidence": 90.0, "alternatives": ["x"]}},
    }
    out = textract.map_answers(specs, qt, answers, threshold=50)
    assert (out["a"].value, out["a"].page, out["a"].needs_review) == ("low", 1, True)
    assert out["a"].evidence == "What is a? (confidence 30.0)"
    assert (out["b"].value, out["b"].page, out["b"].needs_review) == ("p2", 2, False)
    assert out["b"].alternatives == ["p1", "x"]
    assert out["c"].status == "blank" and out["c"].evidence == "What is c?"
    assert out["d"].status == "blank" and out["d"].page is None


def test_field_and_page_selection():
    ctx = make_ctx()
    ctx.spec = RecordSpec.model_validate({"name": "t", "fields": [{"path": "s.a"}, {"path": "s.b"}, {"path": "t.c"}]})
    assert [f.path for f in textract._select_fields(ctx, {"fields": ["s."]})] == ["s.a", "s.b"]
    assert [f.path for f in textract._select_fields(ctx, {})] == ["s.a", "s.b", "t.c"]
    assert textract._pages_for("s.a", [1, 2]) == [1, 2]
    assert textract._pages_for("t.c", {"s.": [1], "t.c": [3, 2]}) == [2, 3]
    assert textract._pages_for("x", {"s.": [1]}) == []


# --- Textract steps against a fake client ------------------------------------

def test_textract_step_detect_caches_and_costs(monkeypatch):
    fake = FakeTextract("detect")
    monkeypatch.setattr(textract, "_client", lambda: fake)
    ctx = make_ctx()
    res = STEPS["textract"](ctx, {"features": []})
    assert fake.calls[0][0] == "detect" and "FeatureTypes" not in fake.calls[0][1]
    assert res.output[0].text.startswith("Riverside")
    assert res.calls[0].provider == "textract" and res.calls[0].cost_usd == pytest.approx(0.0015)
    again = STEPS["textract"](ctx, {"features": []})
    assert len(fake.calls) == 1 and again.calls[0].cache_hit


def test_textract_step_analyze_sends_features(monkeypatch):
    fake = FakeTextract("analyze")
    monkeypatch.setattr(textract, "_client", lambda: fake)
    res = STEPS["textract"](make_ctx(), {"features": ["TABLES", "FORMS", "LAYOUT", "SIGNATURES"]})
    kind, kw = fake.calls[0]
    assert kind == "analyze" and kw["FeatureTypes"] == ["FORMS", "LAYOUT", "SIGNATURES", "TABLES"]
    assert res.output[0].structured["tables_md"]
    assert res.calls[0].cost_usd == pytest.approx(0.0725)


def test_textract_refuses_unapproved_pages(monkeypatch):
    fake = FakeTextract("detect")
    monkeypatch.setattr(textract, "_client", lambda: fake)
    with pytest.raises(PermissionError):
        STEPS["textract"](make_ctx(approve=False), {})
    with pytest.raises(PermissionError):
        STEPS["textract"](make_ctx(services=("bedrock",)), {})
    assert fake.calls == []


def test_textract_rejects_bad_features(monkeypatch):
    monkeypatch.setattr(textract, "_client", lambda: FakeTextract("detect"))
    with pytest.raises(ValueError):
        STEPS["textract"](make_ctx(), {"features": ["NOPE"]})
    with pytest.raises(ValueError):
        STEPS["textract"](make_ctx(), {"features": ["QUERIES"]})


def test_textract_queries_step_maps_fields(monkeypatch):
    fake = FakeTextract("queries")
    monkeypatch.setattr(textract, "_client", lambda: fake)
    res = STEPS["textract_queries"](make_ctx(), {"pages": [1], "threshold": 80})
    f = res.output.fields
    assert f["camper.name"].value == "Jordan Testwell" and f["camper.name"].page == 1
    assert "What is the camper name?" in f["camper.name"].evidence
    assert f["camper.guardian_signature_present"].needs_review  # confidence 71 < 80
    sent = fake.calls[0][1]["QueriesConfig"]["Queries"]
    assert {q["Alias"] for q in sent} == {s["path"] for s in synthetic.FIELDS}
    assert fake.calls[0][1]["FeatureTypes"] == ["QUERIES"]
    assert res.calls[0].cost_usd == pytest.approx(0.015)


def test_textract_queries_batches_over_the_limit(monkeypatch):
    fake = FakeTextract("queries")
    monkeypatch.setattr(textract, "_client", lambda: fake)
    ctx = make_ctx()
    ctx.spec = RecordSpec.model_validate({"name": "t", "fields": [{"path": f"g.f{i}"} for i in range(20)]})
    res = STEPS["textract_queries"](ctx, {"pages": [1]})
    sizes = sorted(len(c[1]["QueriesConfig"]["Queries"]) for c in fake.calls)
    assert sizes == [5, 15]
    assert len(res.calls) == 2 and len(res.output.fields) == 20
    assert all(r.status == "blank" for r in res.output.fields.values())


def test_textract_queries_restricts_fields(monkeypatch):
    fake = FakeTextract("queries")
    monkeypatch.setattr(textract, "_client", lambda: fake)
    res = STEPS["textract_queries"](make_ctx(), {"pages": [1], "fields": ["camper.city"]})
    assert list(res.output.fields) == ["camper.city"]
    assert len(fake.calls[0][1]["QueriesConfig"]["Queries"]) == 1


# --- native text layer -------------------------------------------------------

def text_pdf(path: Path, n: int = 1) -> Path:
    pdf = pymupdf.open()
    for i in range(n):
        pdf.new_page().insert_text((72, 100), f"Invented line {i + 1} Springfield")
    pdf.save(path)
    return path


def image_pdf(path: Path) -> Path:
    pdf = pymupdf.open()
    pdf.new_page().insert_image(pymupdf.Rect(0, 0, 300, 300), stream=synthetic.make_png())
    pdf.save(path)
    return path


@pytest.mark.parametrize("kind", ["pymupdf", "pdfplumber"])
def test_native_text_layer(tmp_path, kind):
    ctx = make_ctx(path=text_pdf(tmp_path / "t.pdf", 2))
    res = STEPS[kind](ctx, {})
    assert [p.page for p in res.output] == [1, 2]
    assert "Invented line 2" in res.output[1].text
    words = res.output[0].structured["words"]
    assert words[0]["text"] == "Invented" and len(words[0]["box"]) == 4
    assert res.notes["text_layer"] == {1: True, 2: True}


@pytest.mark.parametrize("kind", ["pymupdf", "pdfplumber"])
def test_native_image_only_and_non_pdf(tmp_path, kind):
    res = STEPS[kind](make_ctx(path=image_pdf(tmp_path / "i.pdf")), {})
    assert res.output[0].text == "" and res.output[0].structured["text_layer"] is False
    assert res.notes == {"text_layer": {1: False}}
    res = STEPS[kind](make_ctx(), {})
    assert res.output[0].text == "" and res.notes == {"text_layer": {1: False}}


@pytest.mark.parametrize("kind", ["pymupdf", "pdfplumber"])
def test_native_pdf_override(tmp_path, kind):
    res = STEPS[kind](make_ctx(), {"pdf": str(text_pdf(tmp_path / "o.pdf"))})
    assert "Invented line 1" in res.output[0].text


# --- Tesseract ---------------------------------------------------------------

needs_tesseract = pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")


@needs_tesseract
def test_tesseract_reads_and_caches():
    ctx = make_ctx()
    res = STEPS["tesseract"](ctx, {})
    page = res.output[0]
    assert "Registration" in page.text and "Springfield" in page.text
    assert page.structured["mean_conf"] > 70 and page.structured["words"][0]["box"]
    rec = res.calls[0]
    assert (rec.provider, rec.cost_usd, rec.cache_hit) == ("local", 0, False) and rec.latency_ms > 0
    assert STEPS["tesseract"](ctx, {}).calls[0].cache_hit
    assert not runtime.LEDGER.exists()


@needs_tesseract
def test_tesseract_rotate_and_auto_rotate():
    im = Image.open(io.BytesIO(synthetic.make_png())).rotate(90, expand=True, fillcolor=255)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    ctx = make_ctx(buf.getvalue())
    manual = STEPS["tesseract"](ctx, {"rotate": {1: 270}}).output[0]
    assert "Registration" in manual.text and manual.structured["rotate_ccw"] == 270
    auto = STEPS["tesseract"](ctx, {"auto_rotate": True}).output[0]
    assert "Registration" in auto.text and auto.structured["rotate_ccw"] == 270


@needs_tesseract
def test_tesseract_preprocess_and_scale():
    ctx = make_ctx()
    for cfg in ({"preprocess": "binarize"}, {"preprocess": "deskew"}, {"dpi_scale": 0.5, "psm": 4}):
        assert "Registration" in STEPS["tesseract"](ctx, cfg).output[0].text
    with pytest.raises(ValueError):
        STEPS["tesseract"](ctx, {"preprocess": "nope"})


def test_skew_angle_recovers_small_rotation():
    im = Image.open(io.BytesIO(synthetic.make_png())).rotate(2, expand=True, fillcolor=255)
    assert tesseract._skew_angle(im) == pytest.approx(-2, abs=0.5)


def test_parse_tsv_mean_confidence():
    head = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    tsv = head + "4\t1\t1\t1\t1\t0\t0\t0\t9\t9\t-1\t\n5\t1\t1\t1\t1\t1\t10\t20\t30\t40\t80\tfoo\n5\t1\t1\t1\t1\t2\t50\t20\t30\t40\t60\tbar\n"
    words, mean = tesseract._parse_tsv(tsv)
    assert [w["text"] for w in words] == ["foo", "bar"] and mean == 70
    assert words[0]["box"] == [10, 20, 40, 60]
    assert tesseract._parse_tsv(head) == ([], None)
