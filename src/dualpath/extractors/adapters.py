"""Application-layer extractors backed by pipelines or local synthetic fixtures."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pymupdf
from pydantic import BaseModel

from .. import pipeline
from ..documents import IMAGE_SUFFIXES, Document
from ..domain import ExtractionResult, Extractor
from ..runtime import ROOT
from ..schema import DocumentRecord, Reading, RecordSpec

_LABEL_SCOPES = {
    "transcript": ("student", "transcript", "terms"),
    "act_report": ("tests",),
    "accuplacer_report": ("tests",),
    "supplemental": ("student", "recommendation"),
}


def _readings(value):
    # Walk the record itself: flatten omits row keys and can collapse repeated terms.
    if isinstance(value, Reading):
        yield value
    elif isinstance(value, BaseModel):
        for _, item in value:
            yield from _readings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _readings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _readings(item)


def _renumber(record: DocumentRecord, page_map: dict[int, int]) -> DocumentRecord:
    for reading in _readings(record):
        if reading.page is not None:
            reading.page = page_map.get(reading.page)
    return record


def _validate_pages(source: Document, pages: list[int]) -> None:
    if not pages or len(set(pages)) != len(pages) or any(n < 1 or n > len(source.pages) for n in pages):
        raise ValueError("Expected distinct, valid 1-based upload pages")


class PipelineExtractor:
    """Run steps on the selected pages, with an optional spec override at `spec_path`.

    Step configuration uses subset-relative page numbers. Returned evidence uses upload page numbers.
    """

    def __init__(self, name: str, steps: list[dict], output: str | None = None,
                 spec_path: str | Path | None = None, tile_grid: tuple[int, int] | None = None):
        self.name = name
        self.steps = deepcopy(steps)
        self.output = output
        self.spec_path = spec_path
        self.tile_grid = tile_grid

    def extract(self, source: Document, pages: list[int], label: str, spec: RecordSpec) -> ExtractionResult:
        notes: dict = {"steps": {}, "call_count": 0}
        cost = 0.0
        try:
            _validate_pages(source, pages)
            page_map = dict(enumerate(pages, 1))
            document = replace(source, pages=tuple(replace(source.page(n), number=i) for i, n in page_map.items()))
            steps = deepcopy(self.steps)
            scope = _LABEL_SCOPES.get(label)
            if label.startswith(("application_", "app_")):
                scope = ("student", "application", "certification")
            for step in steps:
                if step["kind"] == "llm_extract" and scope:
                    step["scope"] = [list(scope) for _ in (step.get("page_groups") or [pages])]
                if step["kind"] == "llm_extract" and self.tile_grid and step.get("images", True) and "tiles" not in step:
                    step["tiles"] = {i: list(self.tile_grid) for i in range(1, len(pages) + 1)}
                # The existing Bedrock step gates its images. Text-only input needs the same per-page approval.
                if step["kind"] in {"llm_extract", "llm_reconcile", "llm_verify", "escalate"} and (
                    not step.get("images", True) or step.get("text_from")
                ):
                    document.assert_cloud_ok(service="bedrock")

            config = {"name": self.name, "steps": steps}
            if self.output is not None:
                config["output"] = self.output
            run = self._run(document, pages, RecordSpec.load(self.spec_path) if self.spec_path else spec, config)
            cost = sum(call["cost_usd"] for call in run.calls if not call["cache_hit"])
            notes["call_count"] = len(run.calls)
            notes["steps"] = {key: meta["notes"] for key, meta in run.steps.items()}
            for step_notes in notes["steps"].values():
                if "record" in step_notes:
                    step_notes["record"] = _renumber(
                        DocumentRecord.model_validate(step_notes["record"]), page_map
                    ).model_dump()
                for page_text in step_notes.get("text_pages", []):
                    page_text["page"] = page_map.get(page_text["page"])
            if run.error:
                notes["error"] = run.error
            record = DocumentRecord()
            if run.record is not None and not run.error:
                record = _renumber(DocumentRecord.model_validate(run.record), page_map)
        except Exception as exc:
            notes["error"] = f"{type(exc).__name__}: {exc}"
            record = DocumentRecord()
        return ExtractionResult(method=self.name, record=record, cost_usd=cost, notes=notes)

    def _run(self, document: Document, pages: list[int], spec: RecordSpec, config: dict) -> pipeline.PipelineRun:
        native = [s for s in config["steps"] if s["kind"] in {"pymupdf", "pdfplumber"}]
        if not native:
            return pipeline.run_pipeline(document, spec, config)
        # Native steps reopen the PDF and enumerate every page in it.
        with TemporaryDirectory(prefix="dualpath-pages-") as temp:
            path = Path(temp) / "subset.pdf"
            if document.path.suffix.lower() == ".pdf" and document.path.is_file():
                with pymupdf.open(document.path) as pdf:
                    pdf.select([n - 1 for n in pages])
                    pdf.save(path)
            for step in native:
                step["pdf"] = str(path)
            return pipeline.run_pipeline(document, spec, config)


def tesseract_text() -> PipelineExtractor:
    """Return an empty field record with OCR text in notes['steps']['ocr']['text_pages']."""
    return PipelineExtractor("tesseract-text", [{"id": "ocr", "kind": "tesseract"}])


class _LabelledExtractor(PipelineExtractor):
    def __init__(self, name: str, text_kind: str):
        super().__init__(name, [
            {"id": "ocr", "kind": text_kind},
            {"id": "parse", "kind": "labelled_parse", "text_from": "ocr"},
        ])

    def extract(self, source: Document, pages: list[int], label: str, spec: RecordSpec) -> ExtractionResult:
        read, parse = self.steps
        configured = PipelineExtractor(self.name, [read, {**parse, "section": label}])
        result = configured.extract(source, pages, label, spec)
        notes = result.notes["steps"].get("parse", {})
        if notes.get("no_text_layer"):
            result.notes["no_text_layer"] = True
        for alternatives in notes.get("alternative_evidence", {}).values():
            for alternative in alternatives:
                alternative["page"] = pages[alternative["page"] - 1]
        return result


def tesseract_labelled() -> PipelineExtractor:
    return _LabelledExtractor("tesseract-labelled", "tesseract")


def native_labelled() -> PipelineExtractor:
    return _LabelledExtractor("native-labelled", "pymupdf")


def llm_extractor(
    model: str = "nova-lite",
    *,
    strategy: str = "tiled-images",
    tile_grid: tuple[int, int] = (2, 2),
    reasoning: str | None = None,
    max_tokens: int = 8000,
    output_mode: str = "json",
    temperature: float | None = 0.0,
    textract_features: list[str] | None = None,
    name: str | None = None,
    spec_path: str | Path | None = None,
) -> PipelineExtractor:
    """Model-independent LLM extractor factory for any configured Bedrock model and extraction strategy.

    Strategies:
      - `images`: whole-page images to the LLM.
      - `tiled-images`: overlapping `tile_grid` JPEG crops per page to the LLM.
      - `textract-hybrid`: Textract OCR/tables/forms text only to the LLM.
      - `textract-tiled-hybrid`: Textract text plus overlapping tiled page images to the LLM.
    """
    from . import bedrock as bk

    resolved = bk.resolve_model(model)
    bk.check_reasoning(reasoning)
    if strategy not in {"images", "tiled-images", "textract-hybrid", "textract-tiled-hybrid"}:
        raise ValueError(f"Unknown extraction strategy {strategy!r}")
    steps: list[dict] = []
    use_textract = strategy in {"textract-hybrid", "textract-tiled-hybrid"}
    use_images = strategy != "textract-hybrid"
    use_tiles = strategy in {"tiled-images", "textract-tiled-hybrid"}
    if use_textract:
        steps.append({"id": "ocr", "kind": "textract",
                      "features": list(textract_features or ["TABLES", "FORMS", "LAYOUT"])})
    llm_step: dict = {
        "id": "extract", "kind": "llm_extract", "model": resolved.alias, "images": use_images,
        "max_tokens": max_tokens, "output_mode": output_mode, "temperature": temperature,
    }
    if reasoning is not None:
        llm_step["reasoning"] = reasoning
    if use_textract:
        llm_step["text_from"] = "ocr"
    steps.append(llm_step)
    return PipelineExtractor(
        name or f"{resolved.alias}-{strategy}",
        steps,
        spec_path=spec_path,
        tile_grid=tile_grid if use_tiles else None,
    )


def nova_lite_images() -> PipelineExtractor:
    """Extract fields from approved page images with Nova Lite."""
    return PipelineExtractor("nova-lite-images", [
        {"id": "extract", "kind": "llm_extract", "model": "nova-lite", "images": True},
    ])


def nova_lite_tiled() -> PipelineExtractor:
    """Extract fields from approved page images using 2x2 overlapping tiles with Nova Lite."""
    return llm_extractor("nova-lite", strategy="tiled-images", name="nova-lite-tiled")


def sonnet_tiled() -> PipelineExtractor:
    """Extract fields from approved page images using 2x2 tiles with Claude Sonnet 4.6 (best measured, 2026-11-24)."""
    return llm_extractor("claude-sonnet-4.6", strategy="tiled-images", name="sonnet-4.6-tiled")


def textract_nova_hybrid() -> PipelineExtractor:
    """Extract fields with Nova Lite from approved Textract text and layout output."""
    return PipelineExtractor("textract-nova-hybrid", [
        {"id": "ocr", "kind": "textract", "features": ["TABLES", "FORMS", "LAYOUT"]},
        {"id": "extract", "kind": "llm_extract", "model": "nova-lite", "images": False, "text_from": "ocr"},
    ])


def textract_nova_tiled_hybrid() -> PipelineExtractor:
    """Extract fields with Nova Lite from approved Textract layout/tables/forms plus 2x2 tiled page images."""
    return llm_extractor("nova-lite", strategy="textract-tiled-hybrid", name="textract-nova-tiled-hybrid")


FIXTURE_STAMP = "dualpath-fixture:"


def _stamped_packet(path: Path) -> str | None:
    """Packet id stamped into a demo-upload PDF's Subject metadata by `workflow.demo_upload`."""
    if path.suffix.lower() != ".pdf" or not path.is_file():
        return None
    with pymupdf.open(path) as pdf:
        subject = pdf.metadata.get("subject") or ""
    return subject.removeprefix(FIXTURE_STAMP) if subject.startswith(FIXTURE_STAMP) else None


def _file_digest(path: Path) -> str:
    # Match Document.sha256 for both PDF files and directories of page images.
    files = ([p for p in sorted(path.iterdir()) if p.suffix.lower() in IMAGE_SUFFIXES]
             if path.is_dir() else [path])
    digest = hashlib.sha256()
    for file in files:
        digest.update(file.read_bytes())
    return digest.hexdigest()


def _fixture_pages(record: DocumentRecord, page_map: dict[int, int], full_variant: bool) -> DocumentRecord:
    if not full_variant:
        def visible(item: BaseModel) -> bool:
            return any(r.page in page_map for r in _readings(item))

        record.fields = {key: r for key, r in record.fields.items() if visible(r)}
        record.terms = [term for term in record.terms if visible(term)]
        for term in record.terms:
            term.courses = [row for row in term.courses if visible(row)]
        record.tests = [test for test in record.tests if visible(test)]
        for reading in _readings(record):
            if reading.page is not None and reading.page not in page_map:
                reading.value = reading.page = reading.evidence = None
                reading.status = "blank"
                reading.alternatives = []
                reading.needs_review = False
    return _renumber(record, page_map)


class FixtureExtractor:
    """Replay observable truth for a logical document in the local dev dataset."""

    name = "fixture"

    def __init__(self, dataset_dir: str | Path = ROOT / "data/synthetic/v1"):
        self.dataset_dir = Path(dataset_dir)

    def extract(self, source: Document, pages: list[int], label: str, spec: RecordSpec) -> ExtractionResult:
        notes = {"fixture": True}
        try:
            _validate_pages(source, pages)
            manifest = json.loads((self.dataset_dir / "dataset.json").read_text())
            variant_ids = {item["variant_id"]: item for item in manifest["variants"] if item["split"] == "dev"}
            kind, entry = self._find_source(source, manifest)
            if kind == "packets":
                folder = self.dataset_dir / kind / entry["packet_id"]
                provenance = json.loads((folder / "meta.json").read_text())["pages"]
                selected = [p for p in provenance if p["packet_page"] in pages]
                variant_ids_in_selection = {p["variant_id"] for p in selected}
                if len(selected) != len(pages) or len(variant_ids_in_selection) != 1:
                    raise ValueError("Fixture packet pages must belong to one logical document")
                variant = variant_ids[next(iter(variant_ids_in_selection))]
                page_map = {p["doc_page"]: p["packet_page"] for p in selected}
            else:
                variant = entry
                page_map = {n: n for n in pages}
            truth = self.dataset_dir / "variants" / variant["variant_id"] / "ground_truth.json"
            record = DocumentRecord.model_validate_json(truth.read_text())
            record = _fixture_pages(record, page_map, len(page_map) == variant["n_pages"])
        except (OSError, KeyError, ValueError) as exc:
            notes["error"] = f"{type(exc).__name__}: {exc}"
            record = DocumentRecord()
        return ExtractionResult(method=self.name, record=record, notes=notes)

    def _find_source(self, source: Document, manifest: dict) -> tuple[str, dict]:
        candidates = []
        source_path = source.path.resolve()
        for kind, id_key in (("packets", "packet_id"), ("variants", "variant_id")):
            for entry in manifest[kind]:
                directory = self.dataset_dir / kind / entry[id_key]
                path = directory / entry.get("path", "pages")
                if path.resolve() == source_path:
                    if entry["split"] != "dev":
                        raise ValueError("Fixture extraction is limited to the dev split")
                    return kind, entry
                if entry["split"] == "dev" and entry["n_pages"] == len(source.pages):
                    candidates.append((kind, entry, path))

        stamped = _stamped_packet(source.path)
        if stamped:
            entry = next((e for e in manifest["packets"] if e["packet_id"] == stamped), None)
            if entry is None or entry["split"] != "dev" or entry["n_pages"] != len(source.pages):
                raise ValueError("Stamped fixture packet is unknown, not dev, or has a different page count")
            return "packets", entry

        digest = source.sha256
        for kind, entry, path in candidates:
            if path.exists() and _file_digest(path) == digest:
                return kind, entry
        raise ValueError("Source not found in the synthetic dev dataset")


_FACTORIES = {
    "fixture": FixtureExtractor,
    "tesseract-text": tesseract_text,
    "tesseract-labelled": tesseract_labelled,
    "native-labelled": native_labelled,
    "nova-lite-images": nova_lite_images,
    "nova-lite-tiled": nova_lite_tiled,
    "sonnet-4.6-tiled": sonnet_tiled,
    "textract-nova-hybrid": textract_nova_hybrid,
    "textract-nova-tiled-hybrid": textract_nova_tiled_hybrid,
}


def get_extractor(name: str) -> Extractor:
    return _FACTORIES[name]()


def list_extractors() -> list[str]:
    return list(_FACTORIES)
