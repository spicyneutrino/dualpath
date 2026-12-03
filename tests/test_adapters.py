import json
import shutil
from pathlib import Path

import pymupdf
import pytest

from dualpath import pipeline
from dualpath.documents import Document, Page, load
from dualpath.domain import ExtractionResult
from dualpath.extractors.adapters import FixtureExtractor, PipelineExtractor, get_extractor, list_extractors
from dualpath.runtime import CallRecord, ROOT
from dualpath.schema import DocumentRecord, RecordSpec


SPEC = RecordSpec(name="invented", fields=[])


def source(tmp_path, services=(), approved=()):
    return Document("invented", tmp_path / "packet", (Page(1, b"a"), Page(2, b"b"), Page(3, b"c")),
                    frozenset(approved), frozenset(services))


def checked(result):
    serialized = result.model_dump_json()
    assert ExtractionResult.model_validate_json(serialized).model_dump_json() == serialized
    return result


@pytest.mark.parametrize(("label", "scope"), [
    ("application_academic", ["student", "application", "certification"]),
    ("app_cte", ["student", "application", "certification"]),
    ("transcript", ["student", "transcript", "terms"]),
    ("act_report", ["tests"]),
    ("accuplacer_report", ["tests"]),
    ("supplemental", ["student", "recommendation"]),
])
def test_pipeline_scope_and_uploaded_page_numbers(monkeypatch, tmp_path, label, scope):
    def extract(ctx, cfg):
        assert cfg["scope"] == [scope]
        assert [p.number for p in ctx.document.pages] == [1, 2]
        assert ctx.document.page(2).png == b"c"
        assert ctx.document.cloud_approved == frozenset({"approval"})
        assert ctx.document.cloud_services == frozenset({"bedrock"})
        return pipeline.StepResult(DocumentRecord.model_validate({
            "fields": {"person": {"value": "Example", "page": 2}},
            "terms": [{"school_year": {"value": "2030", "page": 1}}],
            "tests": [{"date": {"value": "01/12/2030", "page": 2}}],
        }), [CallRecord("mock", "local", "fake", "unused", cost_usd=0.01),
             CallRecord("mock", "local", "fake", "unused", cost_usd=0.02, cache_hit=True)])

    monkeypatch.setattr(pipeline, "STEP_MODULES", [])
    monkeypatch.setitem(pipeline.STEPS, "llm_extract", extract)
    steps = [{"id": "read", "kind": "llm_extract", "scope": [["original"]]}]
    result = checked(PipelineExtractor("invented", steps, output="read").extract(
        source(tmp_path, ["bedrock"], ["approval"]), [2, 3], label, SPEC))
    assert result.record.fields["person"].page == 3
    assert result.record.terms[0].school_year.page == 2
    assert result.record.tests[0].date.page == 3
    assert result.notes["steps"]["read"]["record"]["fields"]["person"]["page"] == 3
    assert result.notes["call_count"] == 2
    assert result.cost_usd == 0.01
    assert steps[0]["scope"] == [["original"]]


@pytest.mark.parametrize(("name", "services", "approved", "denied"), [
    ("nova-lite-images", (), (), "bedrock"),
    ("textract-nova-hybrid", (), (), "bedrock"),
    ("textract-nova-hybrid", ("bedrock",), (Page(2, b"b").sha256,), "textract"),
    ("nova-lite-images", ("bedrock",), (Page(1, b"a").sha256,), "cloud-approval manifest"),
])
def test_cloud_refused_before_client_creation(tmp_path, monkeypatch, name, services, approved, denied):
    from dualpath.extractors import bedrock, llm, textract

    def unexpected_client(*args, **kwargs):
        pytest.fail("cloud client created")

    monkeypatch.setattr(pipeline, "STEP_MODULES", [])
    monkeypatch.setattr(pipeline, "STEPS", {"textract": textract.textract_step, "llm_extract": llm.llm_extract})
    monkeypatch.setattr(bedrock, "get_client", unexpected_client)
    monkeypatch.setattr(textract, "_client", unexpected_client)
    monkeypatch.setattr(bedrock.boto3, "client", unexpected_client)
    result = checked(get_extractor(name).extract(source(tmp_path, services, approved), [2], "transcript", SPEC))
    assert result.record == DocumentRecord()
    assert "PermissionError" in result.notes["error"]
    assert denied in result.notes["error"]
    assert result.cost_usd == 0


def test_local_text_and_pipeline_failure(tmp_path, monkeypatch):
    def text(ctx, cfg):
        return pipeline.StepResult([pipeline.PageText(1, "Example text")])

    def fail(ctx, cfg):
        raise ValueError("bad input")

    monkeypatch.setattr(pipeline, "STEP_MODULES", [])
    monkeypatch.setattr(pipeline, "STEPS", {"tesseract": text, "fail": fail})
    doc = source(tmp_path)
    result = checked(get_extractor("tesseract-text").extract(doc, [3], "transcript", SPEC))
    assert result.record == DocumentRecord()
    assert result.notes["steps"]["ocr"]["text_pages"] == [{"page": 3, "text": "Example text"}]
    extractor = PipelineExtractor("broken", [{"id": "ocr", "kind": "tesseract"}, {"id": "fail", "kind": "fail"}],
                                  output="ocr")
    broken = checked(extractor.extract(doc, [3], "transcript", SPEC))
    assert broken.record == DocumentRecord()
    assert "ValueError: bad input" in broken.notes["error"]


def test_native_pdf_step_only_reads_selected_pages(tmp_path):
    path = tmp_path / "invented.pdf"
    with pymupdf.open() as pdf:
        for word in ("First", "Second", "Third"):
            pdf.new_page(width=150, height=90).insert_text((20, 40), word)
        pdf.save(path)

    extractor = PipelineExtractor("native", [{"id": "read", "kind": "pymupdf"}])
    result = checked(extractor.extract(load(path), [3, 1], "unknown", SPEC))
    assert result.notes["steps"]["read"]["text_pages"] == [
        {"page": 3, "text": "Third"},
        {"page": 1, "text": "First"},
    ]


def test_fixture_dev_packet():
    dataset = ROOT / "data/synthetic/v1"
    manifest = dataset / "dataset.json"
    if not manifest.is_file():
        pytest.skip("synthetic dataset is absent")
    packet = next(entry for entry in json.loads(manifest.read_text())["packets"] if entry["split"] == "dev")
    folder = dataset / "packets" / packet["packet_id"]
    meta = json.loads((folder / "meta.json").read_text())
    selected = next(row for row in meta["pages"] if row["packet_page"] > 1 and row["doc_page"] == 1)
    pages = [row["packet_page"] for row in meta["pages"] if row["variant_id"] == selected["variant_id"]]
    variant = dataset / "variants" / selected["variant_id"]
    expected = DocumentRecord.model_validate_json((variant / "ground_truth.json").read_text())
    result = checked(FixtureExtractor(dataset).extract(load(folder / "pages"), pages, "unknown", SPEC))
    assert result.method == "fixture"
    assert result.notes["fixture"] is True
    assert result.record.fields.keys() == expected.fields.keys()
    assert expected.fields or expected.terms or expected.tests
    for key, reading in expected.fields.items():
        actual = result.record.fields[key]
        assert actual.model_dump(exclude={"page"}) == reading.model_dump(exclude={"page"})
        assert actual.page == (pages[reading.page - 1] if reading.page is not None else None)
    assert len(result.record.terms) == len(expected.terms)
    assert len(result.record.tests) == len(expected.tests)


def test_fixture_copied_variant_and_sealed_eval(tmp_path, monkeypatch):
    dataset = tmp_path / "dataset"
    variant = dataset / "variants" / "invented"
    pages = variant / "pages"
    pages.mkdir(parents=True)
    (pages / "p001.png").write_bytes(b"one")
    (pages / "p002.png").write_bytes(b"two")
    (variant / "ground_truth.json").write_text(json.dumps({"fields": {
        "hidden": {"status": "redacted", "page": 2, "needs_review": True},
        "outside": {"value": "Outside", "page": 1},
    }}))
    (dataset / "dataset.json").write_text(json.dumps({
        "variants": [
            {"variant_id": "sealed", "split": "eval-unseen", "path": "pages", "n_pages": 2},
            {"variant_id": "invented", "split": "dev", "path": "pages", "n_pages": 2},
        ],
        "packets": [],
    }))
    original_read = Path.read_text

    def read(path, *args, **kwargs):
        assert "sealed" not in path.parts
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    copied = tmp_path / "uploaded"
    shutil.copytree(pages, copied)
    result = checked(FixtureExtractor(dataset).extract(load(copied), [2], "unknown", SPEC))
    assert set(result.record.fields) == {"hidden"}
    assert result.record.fields["hidden"].status == "redacted"
    assert result.record.fields["hidden"].needs_review
    assert result.record.fields["hidden"].page == 2
    missing = checked(FixtureExtractor(dataset).extract(source(tmp_path), [2], "unknown", SPEC))
    assert missing.record == DocumentRecord()
    assert missing.notes["fixture"] and missing.notes["error"]


def test_registry():
    assert set(list_extractors()) == {
        "fixture", "tesseract-text", "tesseract-labelled", "native-labelled",
        "nova-lite-images", "nova-lite-tiled", "sonnet-4.6-tiled", "textract-nova-hybrid", "textract-nova-tiled-hybrid",
    }
    for name in list_extractors():
        assert get_extractor(name).name == name
    with pytest.raises(KeyError):
        get_extractor("missing")
