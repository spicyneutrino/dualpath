"""Local Tesseract OCR, layout-preserving, with optional rotation, scaling and preprocessing."""

from __future__ import annotations

import csv
import io
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytesseract
from PIL import Image

from ..documents import Page
from ..pipeline import Context, PageText, StepResult, step
from ..runtime import cached_call


def _otsu(arr: np.ndarray) -> int:
    hist = np.bincount(arr.ravel(), minlength=256).astype(float)
    total = hist.sum()
    sum_all = (np.arange(256) * hist).sum()
    w0 = np.cumsum(hist)
    s0 = np.cumsum(hist * np.arange(256))
    w1 = total - w0
    with np.errstate(divide="ignore", invalid="ignore"):
        var = w0 * w1 * (s0 / w0 - (sum_all - s0) / w1) ** 2
    return int(np.nanargmax(var))


def _binarize(im: Image.Image) -> Image.Image:
    arr = np.asarray(im.convert("L"))
    return Image.fromarray(((arr > _otsu(arr)) * 255).astype(np.uint8))


def _skew_angle(im: Image.Image, limit: float = 5.0, step_deg: float = 0.25) -> float:
    """Angle (ccw degrees) that maximizes row-projection variance on a downscaled ink mask."""
    small = im.convert("L")
    small.thumbnail((900, 900))
    ink = (np.asarray(small) < _otsu(np.asarray(small))).astype(np.uint8) * 255
    mask = Image.fromarray(ink)
    best, best_score = 0.0, -1.0
    for a in np.arange(-limit, limit + step_deg, step_deg):
        score = np.asarray(mask.rotate(a, resample=Image.BILINEAR)).sum(axis=1, dtype=float).var()
        if score > best_score:
            best, best_score = float(a), score
    return best


def _prepare(page: Page, cfg: dict) -> tuple[Image.Image, dict]:
    im = page.image().convert("L")
    applied: dict = {}
    deg = (cfg.get("rotate") or {})
    deg = deg.get(page.number, deg.get(str(page.number), 0))
    if not deg and cfg.get("auto_rotate"):
        try:
            osd = pytesseract.image_to_osd(im, config="--psm 0", output_type=pytesseract.Output.DICT)
            deg = -int(osd["rotate"]) % 360  # OSD reports clockwise correction
        except pytesseract.TesseractError:
            deg = 0
    if deg:
        im = im.rotate(deg, expand=True, fillcolor=255)
        applied["rotate_ccw"] = deg % 360
    mode = cfg.get("preprocess", "none")
    if mode == "deskew":
        angle = _skew_angle(im)
        if angle:
            im = im.rotate(angle, expand=True, fillcolor=255, resample=Image.BICUBIC)
        applied["deskew_ccw"] = angle
    elif mode == "binarize":
        im = _binarize(im)
    elif mode != "none":
        raise ValueError(f"unknown preprocess {mode!r}")
    scale = float(cfg.get("dpi_scale", 1.0))
    if scale != 1.0:
        im = im.resize((round(im.width * scale), round(im.height * scale)), Image.LANCZOS)
    applied["scale"] = scale
    return im, applied


def _parse_tsv(tsv: str) -> tuple[list[dict], float | None]:
    words = []
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        conf = float(row["conf"])
        if row["level"] == "5" and conf >= 0 and row["text"].strip():
            x, y, w, h = (int(row[k]) for k in ("left", "top", "width", "height"))
            words.append({"text": row["text"], "box": [x, y, x + w, y + h], "conf": conf})
    mean = round(sum(w["conf"] for w in words) / len(words), 2) if words else None
    return words, mean


def _run(im: Image.Image, psm: int) -> tuple[str, str]:
    """One tesseract process producing both layout text and word TSV."""
    with tempfile.TemporaryDirectory() as tmp:
        src, base = Path(tmp) / "in.png", Path(tmp) / "out"
        im.save(src)
        subprocess.run([pytesseract.pytesseract.tesseract_cmd, str(src), str(base), "--psm", str(psm),
                        "-c", "preserve_interword_spaces=1", "txt", "tsv"],
                       check=True, capture_output=True, text=True)
        return base.with_suffix(".txt").read_text(), base.with_suffix(".tsv").read_text()


def _ocr_page(page: Page, cfg: dict, version: str) -> tuple[dict, object]:
    psm = int(cfg.get("psm", 6))
    params = {k: cfg.get(k) for k in ("psm", "dpi_scale", "rotate", "auto_rotate", "preprocess")}
    request = {"page_sha": page.sha256, "params": params}

    def call() -> tuple[dict, dict]:
        im, applied = _prepare(page, cfg)
        txt, tsv = _run(im, psm)
        words, mean = _parse_tsv(tsv)
        return {"text": txt.rstrip(), "mean_conf": mean, "words": words, "applied": applied}, {"pages": 1}

    resp, rec = cached_call("tesseract", "local", f"tesseract-{version}", request, 0.0, call,
                            bypass_cache=bool(cfg.get("bypass_cache")), params={**params, "psm": psm})
    return resp, rec


@step("tesseract")
def tesseract_step(ctx: Context, cfg: dict) -> StepResult:
    version = str(pytesseract.get_tesseract_version())
    pages = list(ctx.document.pages)
    with ThreadPoolExecutor(max_workers=int(cfg.get("workers", 2))) as pool:
        results = list(pool.map(lambda p: _ocr_page(p, cfg, version), pages))
    out, calls = [], []
    for page, (resp, rec) in zip(pages, results):
        out.append(PageText(page.number, resp["text"],
                            {"mean_conf": resp["mean_conf"], "words": resp["words"], **resp["applied"]}))
        calls.append(rec)
    return StepResult(out, calls)
