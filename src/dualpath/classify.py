"""Local page classification and development-set measurement."""

from __future__ import annotations

import argparse
import json
import os
import re
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import NamedTemporaryFile

import pytesseract
from PIL import Image, ImageOps

from . import runtime
from .documents import Page, load
from .domain import Evidence, Issue, PageClass, SourceDocument
from .extractors.tesseract import _parse_tsv, _run, _skew_angle

PAGE_LABELS = (
    "transcript", "application_academic", "application_cte", "act_report", "accuplacer_report",
    "recommendation", "supplemental", "unknown",
)
_REVIEW_CONFIDENCE = 0.80
_HIGH_CONFIDENCE = 0.90
_SIGNATURE_CONTINUATION = "Guardian and application approval fields"
_APPLICATION_LABELS = {"application_academic", "application_cte"}

# Independent cue groups count once even when a table repeats them.
_RULES = {
    "transcript": (
        (6, "Transcript heading", r"^(?:official |unofficial |high school |student |academic )*transcript\b"),
        (5, "Academic record heading", r"\b(?:academic record|cumulative record|scholastic record)\b"),
        (3, "Course, grade and credit columns", r"\b(?:course\b.{0,45}\b(?:final|grade|mark)\b.{0,30}\bcredits?|grade credits? course)\b"),
        (3, "Credit or quality-point totals", r"\b(?:quality points|credits? earned|earned credits?|"
         r"attempted credits?|(?:semester|term|year) totals?|credits? attempted)\b"),
        (2, "Transcript GPA summary", r"\b(?:(?:semester|term|weighted|unweighted|cumulative) gpa|gpa summary)\b"),
        (2, "Class rank or registrar", r"\b(?:class rank|registrar)\b"),
    ),
    "act_report": (
        (6, "ACT score or test heading", r"^(?:act(?: (?:student|individual))? (?:scores?|test results?)|"
         r"no act scores?)\b"),
        (3, "Composite score", r"\bcomposite\b"),
        (3, "ACT scale or rank", r"\b(?:scores? (?:on a scale )?1 36|score 1 36|scale (?:from )?1 (?:to )?36|"
         r"u s rank|national rank)\b"),
    ),
    "accuplacer_report": (
        (6, "ACCUPLACER heading", r"^(?:college board |next generation )*accu\s?placer\b"),
        (4, "Placement test results heading", r"\bplacement test\b.{0,28}\b(?:report|results|scores?)\b"),
        (3, "Placement test subject", r"\b(?:quantitative reasoning|advanced algebra|"
         r"arithmetic)\b"),
        (3, "Scaled score or 200 to 300 range", r"\b(?:scaled scores?|score scale 200 300|200 (?:to )?300)\b"),
        (3, "Scaled score in the 200s", r"\b(?:2[0-9]{2} scaled score|scaled score 2[0-9]{2})\b"),
    ),
    "recommendation": (
        (6, "Recommendation heading or rating", r"\b(?:letter of recommendation|teacher recommendation|"
         r"counsell?or recommendation|overall recommendation|recommendation (?:form|letter))\b"),
        (5, "Recommender's endorsement", r"\bi (?:heartily |strongly |highly )?recommend\b"),
        (3, "Recommendation rating grid", r"\b(?:recommend with reservations|highly recommend|"
         r"relationship to applicant)\b"),
    ),
    "supplemental": (
        (6, "Supporting document heading", r"^(?:supplement(?:al|ary) (?:form|document|statement)|"
         r"proof of (?:residen\w+|enrollment)|(?:enrollment|residency) verification|verification of (?:enrollment|residency))\b"),
        (5, "Enrollment verification letter", r"\b(?:this letter confirms|this is to certify)\b"
         r".{0,140}\b(?:is enrolled|attends)\b"),
    ),
    "application": (
        (5, "Enrollment application heading", r"\b(?:(?:dual [a-z]{4,14}|academic|college|student|"
         r"cte|career (?:and )?technical education) application|application for (?:dual|enrollment))\b"),
        (3, "Course or term request", r"\b(?:courses? request(?:s|ed)?|requested courses?|"
         r"term (?:requested|of enrollment)|crn)\b"),
        (2, "Student or guardian signature", r"\b(?:student|guardian) signature\b"),
        (2, "Counselor certification or sign-off", r"\b(?:counsell?or (?:certification|signature|"
         r"approval)|date signed)\b"),
        (2, "Applicant contact fields", r"\b(?:street address|mailing address|social security number)\b"),
    ),
}
_RULES = {
    label: [(points, reason, re.compile(pattern, re.MULTILINE)) for points, reason, pattern in rules]
    for label, rules in _RULES.items()
}


def _classify(number: int, text: str) -> PageClass:
    text = re.sub(r"[^a-z0-9\n]+", " ", text.lower())
    text = re.sub(r"^ +| +$", "", text, flags=re.MULTILINE)
    flat = " ".join(text.split())
    scores = {}
    for label, rules in _RULES.items():
        matches = [
            (points, reason) for points, reason, pattern in rules
            if pattern.search(text if pattern.pattern.startswith("^") else flat)
        ]
        scores[label] = (sum(points for points, _ in matches), [reason for _, reason in matches])

    score, signals = scores["act_report"]
    subjects = sum(bool(re.search(pattern, flat)) for pattern in
                   (r"\benglish\b", r"\bmath(?:ematics)?\b", r"\breading\b", r"\bscience\b"))
    if subjects >= 3 and "Composite score" in signals:
        scores["act_report"] = (score + 4, [*signals, "ACT section names with a composite"])
    elif subjects >= 3 and re.search(r"^(?:student )?score report\b", text, re.MULTILINE) and (
        "ACT scale or rank" in signals or re.search(r"\btest date\b", flat)
    ):
        scores["act_report"] = (max(score, 5), [*signals, "Score report with ACT section names"])
    elif score and subjects and re.search(r"\b(?:score (?:report|history)|test (?:scores|results))\b", flat):
        scores["act_report"] = (score + 2, [*signals, "Test report with a subject name"])

    score, signals = scores["accuplacer_report"]
    if "Placement test subject" in signals and re.search(r"\bscore report\b", flat):
        scores["accuplacer_report"] = (score + 2, [*signals, "Score report with a placement subject"])

    score, signals = scores.pop("application")
    cte = re.search(r"\b(?:cte (?:application|program|coordinator|pathway)|"
                    r"career (?:and )?technical education application)\b", flat)
    career_type = re.search(r"\bcareer (?:and )?technical education\b", flat)
    career_fields = re.search(r"\b(?:career interest|program of study|program selection|technical pathway)\b", flat)
    career_approval = re.search(r"\bcareer interest\b", flat) and re.search(r"\bcoordinator\b", flat)
    mixed_options = re.search(r"\bacademic\b.{0,18}\bcareer (?:and )?technical education\b", flat)
    if score >= 3 and (cte or career_approval or (career_type and career_fields and not mixed_options)):
        if cte:
            reason = "CTE application, program or coordinator"
        elif career_approval:
            reason = "Career interest and coordinator approval"
        else:
            reason = "Career and technical education with program fields"
        scores["application_cte"] = (score + 4, [*signals, reason])
    else:
        approvals = sum((
            "Student or guardian signature" in signals,
            "Counselor certification or sign-off" in signals,
            bool(re.search(r"\b(?:this application|applicant certification|"
                           r"certify (?:that )?the information (?:in|on) (?:this|thes) application "
                           r"(?:is|ts) complete and correct)\b", flat)),
        ))
        continuation = (
            approvals >= 2 and re.search(r"\b(?:parent guardian|guardian information|guardian relationship)\b", flat)
            and "Enrollment application heading" not in signals
            and "Course or term request" not in signals
        )
        if continuation:
            score = max(score, 4)
            signals = [*signals, _SIGNATURE_CONTINUATION]
        elif "Enrollment application heading" not in signals and "Course or term request" not in signals:
            score = min(score, 3)
        scores["application_academic"] = (score, signals)

    label, (score, signals) = max(scores.items(), key=lambda item: item[1][0])
    runner, second = max((value[0], name) for name, value in scores.items() if name != label)
    margin = score - runner
    if score < 4 or margin < 2:
        if score < 4:
            reason = "Too little document-specific text" if flat else "No readable text"
        else:
            reason = f"Competing cues for {label.replace('_', ' ')} and {second.replace('_', ' ')}"
        return PageClass(page=number, label="unknown", confidence=0.0, signals=[reason, *signals])
    confidence = min(0.98, 0.42 + 0.055 * score + 0.022 * min(margin, 4))
    if _SIGNATURE_CONTINUATION in signals:
        confidence = min(confidence, 0.74)
    elif "Score report with ACT section names" in signals:
        confidence = min(confidence, 0.79)
    elif label == "application_academic" and career_type and not mixed_options:
        confidence = min(confidence, 0.79)
        signals = [*signals, "Career and technical education is listed without a dedicated program cue"]
    return PageClass(page=number, label=label, confidence=round(confidence, 2), signals=signals)


def _ocr_candidate(image: Image.Image, psm: int) -> tuple[float, str]:
    text, tsv = _run(image, psm)
    words, mean = _parse_tsv(tsv)
    readable = sum(word["conf"] >= 65 and re.search(r"[a-zA-Z]{2}", word["text"]) is not None for word in words)
    return (mean or 0) + 2 * min(readable, 15), text


def _ocr_text(page: Page, *, retry: bool = False) -> str:
    root = Path(os.environ["DUALPATH_CACHE"]) if os.environ.get("DUALPATH_CACHE") else Path(".cache")
    cache_dir = root / ("classify-ocr-retry-v1" if retry else "classify-ocr-v1")
    cache_path = cache_dir / f"{page.sha256}.txt"
    try:
        return cache_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        pass

    image = page.image().convert("L")
    image.thumbnail((2600, 2600), Image.Resampling.LANCZOS)
    if retry:
        best_quality, text = 0.0, ""
    else:
        best_quality, text = _ocr_candidate(image, 3)
    darkest, lightest = image.getextrema()
    if best_quality < 105 and darkest != lightest:
        improved = ImageOps.autocontrast(image, cutoff=1)
        scale = 1500 / max(improved.size)
        if scale > 1:
            improved = improved.resize(tuple(round(d * scale) for d in improved.size), Image.Resampling.LANCZOS)
        if retry:
            rotations = [0, 90, 270, 180]
        else:
            # OSD is unreliable on sparse pages.
            try:
                osd = pytesseract.image_to_osd(improved, config="--dpi 180", output_type=pytesseract.Output.DICT)
            except pytesseract.TesseractError:
                osd = {}
            if osd.get("orientation_conf", 0) >= 4:
                rotations = [(-osd["rotate"]) % 360]
            else:
                rotations = [0, 90, 270, 180] if best_quality < 80 else [0]
        for rotation in rotations:
            rotated = improved.rotate(rotation, expand=True, fillcolor=255)
            angle = _skew_angle(rotated, limit=6, step_deg=0.5)
            if angle:
                rotated = rotated.rotate(angle, expand=True, fillcolor=255, resample=Image.Resampling.BICUBIC)
            quality, candidate = _ocr_candidate(rotated, 6 if retry else 11)
            if quality > best_quality:
                best_quality, text = quality, candidate
            if not retry and best_quality >= 105:
                break

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache_path.parent, delete_on_close=False) as tmp:
        tmp.write(text)
        tmp.close()
        Path(tmp.name).replace(cache_path)
    return text


def classify_page(page: Page, ocr_text: str | None = None) -> PageClass:
    """Classify provided text or obtain it from the local OCR cache or Tesseract."""
    if ocr_text is not None:
        return _classify(page.number, ocr_text)
    result = _classify(page.number, _ocr_text(page))
    if result.signals[0] in ("No readable text", "Too little document-specific text"):
        recovered = _classify(page.number, _ocr_text(page, retry=True))
        if recovered.label != "unknown":
            return recovered.model_copy(update={
                "confidence": min(recovered.confidence, 0.79),
                "signals": [*recovered.signals, "Recovered with alternate OCR"],
            })
    return result


def classify_pages(pages: Sequence[Page]) -> list[PageClass]:
    return [classify_page(page) for page in pages]


def group_documents(classes: list[PageClass], filename: str, sha256: str) -> list[SourceDocument]:
    """Group neighboring pages, using prior application type on a signature continuation."""
    docs: list[SourceDocument] = []
    for page in classes:
        previous = docs[-1] if docs and docs[-1].pages[-1] + 1 == page.page else None
        if (previous and previous.label in _APPLICATION_LABELS
                and page.label == "application_academic" and _SIGNATURE_CONTINUATION in page.signals):
            page = page.model_copy(update={
                "label": previous.label,
                "signals": [*page.signals, "Continues the preceding application"],
            })
        if page.label != "unknown" and previous and previous.label == page.label:
            previous.pages.append(page.page)
            previous.page_classes.append(page)
        else:
            docs.append(SourceDocument(id=f"{sha256[:8]}-d{len(docs) + 1}", filename=filename, sha256=sha256,
                                       label=page.label, pages=[page.page], page_classes=[page]))
    return docs


def unknown_page_issues(docs: list[SourceDocument]) -> list[Issue]:
    issues = []
    for doc in docs:
        by_page = {page.page: page for page in doc.page_classes}
        for number in doc.pages:
            page = by_page.get(number)
            evidence = [Evidence(document_id=doc.id, page=number, method="classifier")]
            if doc.label == "unknown" or (page and page.label == "unknown"):
                issues.append(Issue(kind="unknown_page", severity="warning",
                                    message=f"Page {number} could not be classified.", evidence=evidence))
            elif page and page.confidence < _REVIEW_CONFIDENCE:
                issues.append(Issue(kind="validation", severity="warning",
                                    message=f"Review the classification of page {number} as "
                                            f"{page.label.replace('_', ' ')} ({page.confidence:.0%} confidence).",
                                    evidence=evidence))
    return issues


def _measure(dataset_dir: Path) -> None:
    manifest = json.loads((dataset_dir / "dataset.json").read_text())
    if not manifest.get("synthetic"):
        raise ValueError("Classification measurement requires a synthetic dataset")
    cohorts = ("dev", "paired", "stress")
    variants = [v for v in manifest["variants"] if v["split"] in cohorts]
    dev_only = {doc["doc_id"] for doc in manifest["documents"] if doc["split"] in cohorts}
    if not variants or any(v["doc_id"] not in dev_only for v in variants):
        raise ValueError("The dataset must contain development variants of development documents")
    label_map = {"app_academic": "application_academic", "app_cte": "application_cte"}

    def score_variant(variant: dict) -> tuple[dict, list[PageClass]]:
        path = dataset_dir / "variants" / variant["variant_id"] / variant["path"]
        pages = load(path).pages
        if len(pages) != variant["n_pages"]:
            raise ValueError(f"{variant['variant_id']} page count differs from the manifest")
        return variant, classify_pages(pages)

    # Each bucket tallies pages, correct labels, unknowns and high-confidence wrong labels.
    totals: dict[tuple[str, str], Counter] = {}
    confusion: Counter = Counter()
    with ThreadPoolExecutor(max_workers=8) as pool:
        for variant, classes in pool.map(score_variant, variants):
            expected = label_map.get(variant["family"], variant["family"])
            template_title = manifest["templates"][variant["template"]]["title"]
            if expected == "supplemental" and "recommendation" in template_title.lower():
                expected = "recommendation"
            for page in classes:
                confusion[expected, page.label] += 1
                cohort, profile = variant["split"], variant["profile"]
                for key in ((cohort, profile), (cohort, "all"), ("all", profile), ("all", "all")):
                    bucket = totals.setdefault(key, Counter())
                    bucket["pages"] += 1
                    bucket["correct"] += page.label == expected
                    bucket["unknown"] += page.label == "unknown"
                    bucket["high_wrong"] += page.label not in (expected, "unknown") and (
                        page.confidence >= _HIGH_CONFIDENCE
                    )

    print("Development measurement (dev, paired and stress).")
    print(f"{'Set':8} {'Profile':16} {'Pages':>5} {'Correct':>7} {'Accuracy':>9} {'Unknown rate':>13} {'High wrong':>11}")
    for (cohort, profile), result in sorted(
        totals.items(), key=lambda item: ((cohorts + ("all",)).index(item[0][0]), item[0][1] == "all", item[0][1])
    ):
        n = result["pages"]
        print(f"{cohort:8} {profile:16} {n:5d} {result['correct']:7d} {result['correct'] / n:9.1%} "
              f"{result['unknown']:4d} ({result['unknown'] / n:5.1%}) {result['high_wrong']:11d}")
    all_pages = totals["all", "all"]
    n = all_pages["pages"]
    wrong = n - all_pages["correct"] - all_pages["unknown"]
    high_wrong = all_pages["high_wrong"]
    print(f"Wrong labels at confidence >= {_HIGH_CONFIDENCE:.0%}: {high_wrong}/{n} pages "
          f"({high_wrong / n:.1%}). {high_wrong} of {wrong} wrong non-unknown labels.")
    print("Confusion matrix (rows = expected, columns = predicted)")
    print(f"{'expected':22}" + "".join(f"{label:>22}" for label in PAGE_LABELS))
    for expected in PAGE_LABELS:
        print(f"{expected:22}" + "".join(f"{confusion[expected, label]:22d}" for label in PAGE_LABELS))


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure page classification on the development cohorts")
    parser.add_argument("dataset_dir", type=Path)
    parser.add_argument("--split", choices=("dev",), default="dev")
    args = parser.parse_args()
    _measure(args.dataset_dir)


if __name__ == "__main__":
    main()
