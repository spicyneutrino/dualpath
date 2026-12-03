"""Deterministic local comparison of the selective OCR retry in `classify_page`.

Most pages are non-heldout synthetic templates rendered locally with a fixed seed and degradation; one is a drawn
sparse page and one is blank. The real classifier and local Tesseract run on both paths: the normal OCR text (retry
disabled) and `classify_page` (which retries only after "No readable text" or "Too little document-specific text").
No AWS call, project document, private data, or evaluation holdout is used.
"""

from __future__ import annotations

import io
import shutil
import time

import pymupdf
import pytest
from PIL import Image, ImageDraw, ImageFilter, ImageFont

import dualpath.classify as classify
from dualpath.classify import _classify, _ocr_text, classify_page, group_documents, unknown_page_issues
from dualpath.documents import Page
from dualpath.synth import augment
from dualpath.synth.dataset import HOLDOUT
from dualpath.synth.records import make_student
from dualpath.synth.templates import render

pytestmark = pytest.mark.skipif(not shutil.which("tesseract"), reason="local Tesseract is unavailable")

TRIGGERS = ("No readable text", "Too little document-specific text")


def _render(template: str, *, seed: int, student: int, dpi: int, page: int = 0,
            color: str = "gray") -> Image.Image:
    assert template not in HOLDOUT, f"{template} is an evaluation holdout"
    doc = render(template, make_student(student, 2026), seed=seed)
    colorspace = pymupdf.csRGB if color == "rgb" else pymupdf.csGRAY
    with pymupdf.open(stream=doc.finish()) as pdf:
        pix = pdf[page].get_pixmap(dpi=dpi, colorspace=colorspace)
    return Image.open(io.BytesIO(pix.tobytes("png")))


def _png(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def _sparse_page() -> Image.Image:
    image = Image.new("L", (600, 780), 255)
    draw = ImageDraw.Draw(image)
    for line, y in zip(("Page 2 of 3", "Student Name", "Date of Birth"), (60, 120, 180)):
        draw.text((40, y), line, font=ImageFont.load_default(size=32), fill=0)
    return image


def _faded_application() -> Image.Image:
    image = _render("A2-underline-dense", seed=2, student=3, dpi=90)
    return augment.augment_page(image, 90, [], {"color": "gray", "ops": [
        {"op": "faded_print", "fade": 0.5},
        {"op": "gaussian_blur", "sigma": 1.2},
    ]}, 1).image


def _camera_application_page() -> Image.Image:
    """Second page of the boxed application as a deterministic phone-camera capture."""
    profile = augment.load_profiles()["camera_capture"]
    dpi = augment.pick_dpi(profile, 202)
    image = _render("A1-boxed-two-page", seed=2, student=12, dpi=dpi, page=1, color=profile.get("color", "gray"))
    return augment.augment_page(image, dpi, [], profile, 202).image


def _rotated_transcript_strip() -> Image.Image:
    """Top strip of a transcript, rotated and blurred; the first pass reads text but no cue."""
    image = _render("T1-sis-year", seed=2, student=3, dpi=120)
    width, height = image.size
    crop = image.crop((0, 0, width, int(height * 0.30)))
    return crop.rotate(270, expand=True, fillcolor=255).filter(ImageFilter.GaussianBlur(1.0))


def _cases() -> dict[str, tuple[Page, str]]:
    return {
        "readable": (Page(1, _png(_render("T1-sis-year", seed=2, student=3, dpi=200))), "transcript"),
        "blank": (Page(1, _png(Image.new("L", (300, 500), 255))), "unknown"),
        "sparse": (Page(1, _png(_sparse_page())), "unknown"),
        "faded": (Page(1, _png(_faded_application())), "application_academic"),
        "camera": (Page(2, _png(_camera_application_page())), "application_academic"),
        "strip": (Page(1, _png(_rotated_transcript_strip())), "transcript"),
    }


@pytest.fixture
def ocr_calls(monkeypatch):
    calls: list[int] = []
    real_run = classify._run

    def counting_run(image: Image.Image, psm: int) -> tuple[str, str]:
        calls.append(psm)
        return real_run(image, psm)

    monkeypatch.setattr(classify, "_run", counting_run)
    return calls


def test_rendered_scan_retry_comparison(tmp_path, monkeypatch, ocr_calls):
    rows = []
    for name, (page, expected) in _cases().items():
        first_cache = tmp_path / name / "first"
        retry_cache = tmp_path / name / "retry"

        monkeypatch.setenv("DUALPATH_CACHE", str(first_cache))
        ocr_calls.clear()
        started = time.perf_counter()
        first_text = _ocr_text(page)
        first_runs = len(ocr_calls)
        first = _classify(page.number, first_text)
        first_ms = (time.perf_counter() - started) * 1000

        monkeypatch.setenv("DUALPATH_CACHE", str(retry_cache))
        ocr_calls.clear()
        started = time.perf_counter()
        final = classify_page(page)
        final_runs = len(ocr_calls)
        final_ms = (time.perf_counter() - started) * 1000

        triggered = first.signals[0] in TRIGGERS
        near_uniform = len(set(page.image().convert("L").getextrema())) == 1
        marker = "Recovered with alternate OCR" in final.signals
        rows.append(dict(
            name=name, expected=expected, first=first, final=final, triggered=triggered,
            retry_runs=final_runs - first_runs, first_ms=first_ms, final_ms=final_ms,
            marker=marker, near_uniform=near_uniform,
        ))

        assert (first_cache / "classify-ocr-v1" / f"{page.sha256}.txt").is_file()
        assert final_runs >= first_runs, f"{name}: final pass used fewer OCR calls than the first pass"
        if triggered:
            assert (retry_cache / "classify-ocr-retry-v1" / f"{page.sha256}.txt").is_file()
        else:
            assert not (retry_cache / "classify-ocr-retry-v1").exists()
            assert final == first

        ocr_calls.clear()
        assert classify_page(page) == final
        assert ocr_calls == [], f"{name}: cached classification ran OCR again"

    by_name = {row["name"]: row for row in rows}
    assert by_name["readable"]["first"].label == "transcript"
    assert not by_name["readable"]["triggered"]
    assert by_name["readable"]["retry_runs"] == 0

    assert by_name["blank"]["first"].signals[0] == "No readable text"
    assert by_name["blank"]["triggered"] and by_name["blank"]["near_uniform"]
    assert by_name["blank"]["retry_runs"] == 0
    assert by_name["blank"]["final"].label == "unknown"

    for name in ("sparse", "faded"):
        assert by_name[name]["first"].label == "unknown"
        assert by_name[name]["first"].signals[0] == "Too little document-specific text"
        assert by_name[name]["triggered"]
        assert not by_name[name]["near_uniform"]
        assert by_name[name]["retry_runs"] == 4
        assert by_name[name]["final"].label in ("unknown", by_name[name]["expected"])

    recoveries = [row for row in rows if row["marker"]]
    assert {"camera", "strip"} <= {row["name"] for row in recoveries}, "the fixed matrix must exercise a recovery"
    for row in recoveries:
        assert row["triggered"] and row["retry_runs"] == 4
        assert row["final"].label == row["expected"], f"{row['name']}: recovered a wrong label"
        assert row["final"].confidence <= classify._REVIEW_CONFIDENCE
        assert row["first"].label == "unknown"
        [doc] = group_documents([row["final"]], "invented.pdf", "a" * 64)
        assert any(issue.kind == "validation" and issue.severity == "warning"
                   for issue in unknown_page_issues([doc]))

    assert not [row for row in rows if row["final"].label not in ("unknown", row["expected"])]
    for row in rows:
        if row["triggered"] and not row["near_uniform"]:
            assert row["retry_runs"] == 4, f"{row['name']}: retry must try all four rotations"
        else:
            assert row["retry_runs"] == 0, f"{row['name']}: retry ran when it should not"
        if row["final"].label == "unknown":
            assert row["final"] == row["first"], f"{row['name']}: failed retry changed the unknown result"

    print(f"{'case':8} {'expected':22} {'first':22} {'final':22} {'retry':>5} "
          f"{'first ms':>9} {'final ms':>9}")
    for row in rows:
        print(f"{row['name']:8} {row['expected']:22} {row['first'].label:22} {row['final'].label:22} "
              f"{row['retry_runs']:5d} {row['first_ms']:9.0f} {row['final_ms']:9.0f}")
