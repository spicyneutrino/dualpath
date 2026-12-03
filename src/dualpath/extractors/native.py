"""Text-layer extractors for born-digital PDFs. Image-only pages yield empty text."""

from __future__ import annotations

from pathlib import Path

import pdfplumber
import pymupdf

from ..pipeline import Context, PageText, StepResult, step


def _pdf_path(ctx: Context, cfg: dict) -> Path | None:
    path = Path(cfg.get("pdf") or ctx.document.path)
    return path if path.suffix.lower() == ".pdf" and path.is_file() else None


def _result(ctx: Context, pages: list[PageText]) -> StepResult:
    layer = {p.page: p.structured["text_layer"] for p in pages}
    return StepResult(pages, notes={"text_layer": layer})


def _no_pdf(ctx: Context) -> StepResult:
    pages = [PageText(p.number, "", {"text_layer": False, "words": []}) for p in ctx.document.pages]
    return _result(ctx, pages)


def _page_text(number: int, text: str, words: list[dict]) -> PageText:
    has = bool(text.strip())
    return PageText(number, text if has else "", {"text_layer": has, "words": words if has else []})


@step("pymupdf")
def pymupdf_step(ctx: Context, cfg: dict) -> StepResult:
    path = _pdf_path(ctx, cfg)
    if path is None:
        return _no_pdf(ctx)
    pages = []
    with pymupdf.open(path) as pdf:
        for i, pg in enumerate(pdf, start=1):
            words = [{"text": w[4], "box": [round(v, 2) for v in w[:4]]} for w in pg.get_text("words", sort=True)]
            pages.append(_page_text(i, pg.get_text("text", sort=True), words))
    return _result(ctx, pages)


@step("pdfplumber")
def pdfplumber_step(ctx: Context, cfg: dict) -> StepResult:
    path = _pdf_path(ctx, cfg)
    if path is None:
        return _no_pdf(ctx)
    pages = []
    with pdfplumber.open(path) as pdf:
        for i, pg in enumerate(pdf.pages, start=1):
            words = [{"text": w["text"], "box": [round(float(w[k]), 2) for k in ("x0", "top", "x1", "bottom")]}
                     for w in pg.extract_words()]
            pages.append(_page_text(i, pg.extract_text(layout=True) or "", words))
    return _result(ctx, pages)
