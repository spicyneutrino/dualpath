"""Scores benchmark runs against ground truth. See METRICS (written next to metrics.json) for definitions."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

import yaml

from . import runtime
from pydantic import ValidationError

from .normalize import collapse, comparison_key, normalize
from .schema import DocumentRecord, Reading, RecordSpec, TermBlock, TestRecord, flatten, norm_key

MISSING_STATUSES = {"blank", "redacted", "not_applicable", "illegible"}
HALLUCINATION_GT = {"blank", "redacted", "not_applicable"}
FUZZY_THRESHOLD = 0.8
VIEWS = ("all", "excluding_needs_review")
LATENCY_NOTE = ("Latency sums call latencies; calls within a step may have run in parallel, "
                "so end-to-end wall-clock can be lower.")

METRICS_MD = """# Metrics

Everything is measured on the documents listed in metrics.json and pooled over documents and repeats
(micro-average: counts are summed, then divided). A ratio whose denominator is 0 is `null`, never 0 or 1.
Each field metric is reported twice: `all` GT fields, and `excluding_needs_review` (GT fields whose reading
has needs_review are dropped from every GT-based numerator and denominator; extra predicted rows stay).

## Alignment (before comparing)
- Terms match one-to-one by start year, parsed from school_year, else label ("25/26", "2025-2026", or a
  4-digit year inside the label). Compact years such as 2425 require consecutive two-digit years.
  Unparseable school_year values fall back to label. Same-year candidates are paired best-first by
  season agreement, grade agreement, matching course count, then label similarity. Recognized subject
  headings are excluded from strict term pairing.
- Courses match within a matched term by name (casefold, alphanumerics only), difflib ratio >= 0.8, greedy
  best-first, one-to-one. Remaining courses use the same matcher across groups when at least one
  group has no parseable year or has a recognized subject heading (such as Mathematics or English
  Language Arts), even when a year has been supplied for that subject heading. Rows with an empty name never match. Recovered courses contribute
  to ordinary course and cell metrics and carry `term_grouping_mismatch`. Term headers stay unmatched.
  `strict_course_row_recall` and `strict_cell_accuracy` exclude recovered matches from the numerator.
  `term_match_recall` and `term_match_precision` use matched terms over GT and predicted terms, respectively.
- Counts include `layout_mismatch_courses` (recovered GT courses), `structural_missing_values` (present unmatched
  GT header fields from groups with recovered courses), and `structural_extra_values` (present values in
  unmatched predicted headers from groups with recovered courses or in unmatched predicted course rows
  whose name matches any GT course by the same threshold). These extra values are excluded from
  `unsupported_hallucination_count`, which equals `hallucination_count`. Unknown paths still count as
  unsupported. Recovered courses are judged normally, including values on blank or redacted fields.
- Tests match one-to-one by normalized test name plus date month (MM/YYYY).
- Predicted rows or terms left unmatched are extra rows. GT rows left unmatched have every field missing.
- A predicted `fields` key or mark/score column the GT does not have is an unknown path.
- A path the prediction does not contain at all has status `absent`. Absent is not blank: it never counts as a
  correct status, and it counts as "predicted missing" for missing-field precision/recall. A failed run is
  scored as an empty record.

## Per-field correctness
- exact: raw values equal after whitespace collapse (GT status present and predicted present).
- normalized: `normalize()` of both values by the spec type is equal (unparseable values compare as
  casefolded text).
- status correct: predicted status equals GT status.
- field correct: normalized when GT is present, else status correct.
- critical: the spec marks the field or column critical.

## Metrics
| name | definition | denominator |
|---|---|---|
| exact_accuracy | exact | GT fields with status present |
| normalized_accuracy | normalized | GT fields with status present |
| status_accuracy | status correct | all GT fields |
| critical_accuracy | normalized | GT present critical fields |
| document_success_rate | runs where every GT critical field is field-correct | runs with >= 1 GT critical field |
| missing_precision | tp / (tp + fp) | positive class = GT status in blank, redacted, not_applicable, illegible; predicted positive = predicted status not present, no value, or absent |
| missing_recall | tp / (tp + fn) | same |
| hallucination_count | predicted present values where GT is redacted, blank or not_applicable, plus unsupported present values in extra rows and unknown paths | count |
| hallucination_rate | hallucination_count / predicted present values | all predicted present values, extras included |
| redacted_hallucination_count / _rate | present values where GT is redacted (always fabricated) / GT redacted fields | GT redacted fields |
| course_row_recall | matched GT course rows | all GT course rows (rows of unmatched GT terms included) |
| course_row_precision | matched predicted course rows | all predicted course rows |
| row_core_association_accuracy | rows matched with name, final, credit and quality points normalize-equal (per-period marks ignored) | GT course rows |
| row_association_accuracy | rows matched with name, final, credit, quality points and every mark normalize-equal, no unknown mark columns with a value | GT course rows |
| cell_accuracy | normalized | GT present cells under terms[...] (term and course cells) |
| test_score_accuracy | normalized | GT present tests[...].scores.* |
| provenance_accuracy | predicted page == GT page | GT present fields where both have a page |
| unresolved_rate | predicted fields with needs_review or alternatives | all predicted fields (extras included) |
| schema_valid_rate | run has no error and a record or text output, and no step note reports invalid output | runs |

Step-note conventions for validity: `schema_valid` / `json_valid` false, or a non-empty `validation_errors`,
`parse_errors` or `json_errors`, make a run invalid. In `excluding_needs_review`, course_row_precision is
unchanged and GT rows with a needs_review cell leave course_row_recall and row_association_accuracy.

## Reconcile / verify / vote / escalate
For the pipeline's final step, each input listed by its `*_from` keys is read from
`steps[<id>].notes.record`. Per GT field: `disagreements` are fields where the inputs' normalized readings
differ (one input: where the final differs from it); `resolved_correct` are disagreements where the final is
field-correct. Per input, `errors_fixed` = input wrong and final correct, `errors_introduced` = input correct
and final wrong. Null with a reason if input records are not stored.

## Consistency across repeats
`consistency_rate`: fraction of GT fields whose normalized prediction (status and canonical value) is identical
across all repeats of a document, pooled over documents with >= 2 repeats. `run_accuracy` is the mean, min and
max of per-run normalized accuracy over all runs.

## Text-only extractors (not field extractors)
A pipeline whose final output is page text has no record. Its field metrics are null. `ocr_value_recall` is the
fraction of GT present values whose raw string, whitespace removed, occurs in a page's extracted text (overall:
any page; per page: the page the GT reading names). Short values match by accident, so read it as an upper bound.
Text comes from `steps[<final>].notes.text_pages = [{"page": n, "text": "..."}]`.

## Cost and latency
- `new_cost_usd`: actual cost of calls that were not cache hits.
- `cost_incl_cache_usd`: new calls at actual cost plus cache-hit calls re-priced from their stored usage
  (bedrock tokens, textract pages), or their estimate when no price applies. Use this to compare pipelines.
- Steps shared between pipelines (no `*_from`) appear in every pipeline's run, so each pipeline is charged its
  full cost; summed over pipelines this exceeds the ledger.
- `api_calls` counts non-cache, non-local calls. Tokens and retries are over non-cache calls.
- `latency_ms`: sum of non-cache call latencies (per step in `per_step_mean_ms`).
  `latency_incl_cache_ms` also adds the stored original latency of cache-hit calls. Calls in one step may run in
  parallel, so these overstate wall-clock.
- `mean_wall_ms`: end-to-end pipeline wall clock per run (includes cache reads and local steps); null for runs
  recorded before wall time was logged.
- `cost_per_page_usd`: cost_incl_cache / document pages. `cost_per_correct_field_usd`: cost_incl_cache / fields
  normalized-correct. `cost_per_correct_document_usd`: cost_incl_cache / successful runs, null if none.
- Per-run quantities are averaged over runs (one run is one document attempt).
"""


# ------------------------------------------------------------------------------------------ alignment

@dataclass
class Pair:
    path: str
    gt: Reading | None
    pred: Reading | None
    kind: str  # gt | unknown | extra
    row: str | None = None  # GT course-row prefix
    row_missing: bool = False
    term_grouping_mismatch: bool = False


@dataclass
class Aligned:
    pairs: list[Pair] = field(default_factory=list)
    gt_rows: list[str] = field(default_factory=list)
    matched_rows: int = 0
    pred_rows: int = 0
    matched_terms: int = 0
    gt_terms: int = 0
    pred_terms: int = 0


_SUBJECT_LABELS = {
    "english", "englishlanguagearts", "languagearts", "math", "mathematics", "science",
    "socialstudies", "worldlanguages", "foreignlanguages", "careertechnical",
    "careerandtechnical", "finearts", "healthpe", "healthandpe", "physicaleducation", "electives",
}
_TEST_RX = re.compile(r"^tests\[[^\]]*\]")


def _sub(flat: dict[str, Reading], prefix: str) -> dict[str, Reading]:
    return {k[len(prefix) + 1:]: v for k, v in flat.items() if k.startswith(prefix + ".")}


@dataclass
class _Row:
    prefix: str
    flat: dict[str, Reading]
    key: str


@dataclass
class _Term:
    prefix: str
    flat: dict[str, Reading]
    year: int | None
    rows: list[_Row]


def _terms(rec: DocumentRecord) -> list[_Term]:
    flat = flatten(DocumentRecord(terms=rec.terms))
    prefixes = [path.removesuffix(".label") for path in flat if path.endswith("].label")]
    out = []
    for t, prefix in zip(rec.terms, prefixes, strict=True):
        cells = _sub(flat, prefix)
        rows = [
            _Row(prefix + "." + rp, _sub(cells, rp), norm_key(name.value) if name.status == "present" else "")
            for path, name in cells.items()
            if path.startswith("courses[") and path.endswith("].name")
            for rp in [path.removesuffix(".name")]
        ]
        head = {path: reading for path, reading in cells.items() if not path.startswith("courses[")}
        year = None if norm_key(t.label.value) in _SUBJECT_LABELS else _start_year(t)
        out.append(_Term(prefix, head, year, rows))
    return out


def _start_year(t: TermBlock) -> int | None:
    for r in (t.school_year, t.label):
        if r.status != "present" or not r.value:
            continue
        if m := re.search(r"\b(?:19|20)\d{2}\b", r.value):
            return int(m.group())
        for m in re.finditer(r"\b(\d{2})(\s*[/-]\s*)?(\d{2})\b", r.value):
            yy, end = int(m[1]), int(m[3])
            if m[2] or end == (yy + 1) % 100:
                return 2000 + yy if yy < 70 else 1900 + yy
    return None


def _match_terms(gt: list[_Term], pred: list[_Term]) -> dict[int, int]:
    def label(term: _Term) -> str:
        return (term.flat["label"].value or "").casefold()

    def season(term: _Term) -> str | None:
        match = re.search(r"\b(fall|autumn|spring|summer|winter)\b", label(term))
        if match:
            return match[1].replace("autumn", "fall")
        return None

    candidates = []
    for i, g in enumerate(gt):
        for j, p in enumerate(pred):
            if g.year is None or g.year != p.year:
                continue
            gs, ps = season(g), season(p)
            season_score = (1 if gs == ps else -1) if gs and ps else 0
            gg, pg = (norm_key(t.flat["grade_level"].value) for t in (g, p))
            grade_score = (1 if gg == pg else -1) if gg and pg else 0
            overlap = len(_match_rows(g.rows, p.rows))
            similarity = SequenceMatcher(None, label(g), label(p)).ratio()
            candidates.append((-season_score, -grade_score, -overlap, -similarity, i, j))
    out, used = {}, set()
    for *_, i, j in sorted(candidates):
        if i not in out and j not in used:
            out[i] = j
            used.add(j)
    return out


def _match_rows(gt: list[_Row], pred: list[_Row], eligible=None) -> dict[int, int]:
    cands = []
    for i, g in enumerate(gt):
        for j, p in enumerate(pred):
            if g.key and p.key and (eligible is None or eligible(i, j)):
                ratio = SequenceMatcher(None, g.key, p.key).ratio()
                if ratio >= FUZZY_THRESHOLD:
                    cands.append((-ratio, i, j))
    out, used = {}, set()
    for _, i, j in sorted(cands):
        if i not in out and j not in used:
            out[i] = j
            used.add(j)
    return out


def _test_key(t: TestRecord) -> tuple[str, str | None] | None:
    name = norm_key(t.test.value) if t.test.status == "present" else ""
    month = normalize(t.date.value, "date") if t.date.status == "present" else None
    return (name, month[:7] if month else None) if name else None


def _tests(rec: DocumentRecord):
    out = []
    for t in rec.tests:
        flat = flatten(DocumentRecord(tests=[t]))
        prefix = _TEST_RX.match(next(iter(flat))).group()
        out.append((prefix, _sub(flat, prefix), _test_key(t)))
    return out


def _extra(al: Aligned, prefix: str, flat: dict[str, Reading], *, structural: bool = False) -> None:
    for suf, r in flat.items():
        al.pairs.append(Pair(f"extra::{prefix}.{suf}", None, r, "extra", term_grouping_mismatch=structural))


def _add(al: Aligned, prefix: str, gt: dict[str, Reading], pred: dict[str, Reading] | None,
         row: str | None = None, *, structural: bool = False) -> None:
    for suf, g in gt.items():
        al.pairs.append(Pair(f"{prefix}.{suf}", g, (pred or {}).get(suf), "gt", row, pred is None, structural))
    for suf, p in (pred or {}).items():
        if suf not in gt:
            al.pairs.append(Pair(f"{prefix}.{suf}", None, p, "unknown", row, term_grouping_mismatch=structural))


def align(gt: DocumentRecord, pred: DocumentRecord) -> Aligned:
    al = Aligned()
    _add(al, "fields", gt.fields, dict(pred.fields))
    gts, preds = _terms(gt), _terms(pred)
    tmatch = _match_terms(gts, preds)
    al.gt_terms, al.pred_terms, al.matched_terms = len(gts), len(preds), len(tmatch)
    al.pred_rows = sum(len(t.rows) for t in preds)
    strict = {}
    for i, j in tmatch.items():
        for ri, rj in _match_rows(gts[i].rows, preds[j].rows).items():
            strict[gts[i].rows[ri].prefix] = preds[j].rows[rj]
    used = {r.prefix for r in strict.values()}
    free_gt = [(t, r) for t in gts for r in t.rows if r.prefix not in strict]
    free_pred = [(t, r) for t in preds for r in t.rows if r.prefix not in used]
    recovered = _match_rows(
        [r for _, r in free_gt], [r for _, r in free_pred],
        lambda i, j: free_gt[i][0].year is None or free_pred[j][0].year is None,
    )
    cross = {free_gt[i][1].prefix: free_pred[j][1] for i, j in recovered.items()}
    regrouped_gt = {free_gt[i][0].prefix for i in recovered}
    regrouped_pred = {free_pred[j][0].prefix for j in recovered.values()}
    used.update(r.prefix for r in cross.values())
    for i, g in enumerate(gts):
        p = preds[tmatch[i]] if i in tmatch else None
        _add(al, g.prefix, g.flat, p.flat if p else None,
             structural=p is None and g.prefix in regrouped_gt)
        for grow in g.rows:
            al.gt_rows.append(grow.prefix)
            prow = strict.get(grow.prefix) or cross.get(grow.prefix)
            al.matched_rows += prow is not None
            _add(al, grow.prefix, grow.flat, prow.flat if prow else None, row=grow.prefix,
                 structural=grow.prefix in cross)
    gt_rows = [r for t in gts for r in t.rows]
    for j, p in enumerate(preds):
        if j not in tmatch.values():
            _extra(al, p.prefix, p.flat, structural=p.prefix in regrouped_pred)
        for prow in p.rows:
            if prow.prefix not in used:
                _extra(al, prow.prefix, prow.flat, structural=bool(_match_rows(gt_rows, [prow])))
    gtests, ptests = _tests(gt), _tests(pred)
    free = {j: t for j, t in enumerate(ptests)}
    for gp, gflat, gkey in gtests:
        j = next((j for j, t in free.items() if gkey and t[2] == gkey), None)
        match = free.pop(j) if j is not None else None
        _add(al, gp, gflat, match[1] if match else None)
    for pp, pflat, _ in free.values():
        _extra(al, pp, pflat)
    return al


# ------------------------------------------------------------------------------------------ per-field rows

def _has_value(r: Reading | None) -> bool:
    return r is not None and r.status == "present" and bool(r.value)


def _state(r: Reading | None, type: str):
    if r is None:
        return ("absent",)
    return (r.status, comparison_key(r.value, type) if _has_value(r) else None)


def judge(pair: Pair, spec: RecordSpec) -> dict:
    g, p = pair.gt, pair.pred
    row = {"path": pair.path, "kind": pair.kind, "row": pair.row,
           "term_grouping_mismatch": pair.term_grouping_mismatch,
           "gt_raw": g.value if g else None, "gt_status": g.status if g else None,
           "pred_raw": p.value if p else None, "pred_status": p.status if p else "absent",
           "exact_correct": None, "normalized_correct": None, "status_correct": None, "field_correct": None,
           "critical": False, "type": None, "gt_needs_review": bool(g and g.needs_review),
           "gt_page": g.page if g else None, "pred_page": p.page if p else None,
           "pred_unresolved": bool(p and (p.needs_review or p.alternatives)),
           "_has_value": _has_value(p), "_pred_exists": p is not None}
    if g is None:
        row["error_class"] = "extra_row" if pair.kind == "extra" else "unknown_path"
        return row
    typ = spec.type_of(pair.path)
    row.update(type=typ, critical=spec.is_critical(pair.path), _state=_state(p, typ))
    row["status_correct"] = p is not None and p.status == g.status
    if g.status == "present":
        accepted = [g.value, *g.alternatives]  # GT alternatives are equally acceptable readings
        row["exact_correct"] = _has_value(p) and collapse(p.value) in {collapse(a) for a in accepted}
        row["normalized_correct"] = _has_value(p) and comparison_key(p.value, typ) in {
            comparison_key(a, typ) for a in accepted}
        row["field_correct"] = row["normalized_correct"]
        if pair.row_missing:
            cls = "missing_row"
        elif p is None:
            cls = "missing_value"
        elif not _has_value(p):
            cls = "false_missing"
        else:
            cls = "correct" if row["exact_correct"] else "normalization_only" if row["normalized_correct"] else "wrong_value"
    else:
        row["field_correct"] = row["status_correct"]
        if p is None:
            cls = "missing_row" if pair.row_missing else "absent_status"
        elif _has_value(p):
            cls = {"redacted": "redacted_hallucination", "illegible": "wrong_status"}.get(g.status, "hallucination")
        else:
            cls = "correct" if p.status == g.status else "wrong_status"
    row["error_class"] = cls
    return row


# ------------------------------------------------------------------------------------------ counting

def _count(rows: list[dict], al: Aligned, view: str) -> Counter:
    c: Counter = Counter()
    keep = lambda r: view == "all" or not r["gt_needs_review"]  # noqa: E731
    for r in rows:
        if not keep(r):
            continue
        if r["kind"] != "gt":
            if r["kind"] == "extra" and r["term_grouping_mismatch"]:
                c["structural_extra_values"] += r["_has_value"]
            else:
                c["hall"] += r["_has_value"]
        if r["_pred_exists"]:
            c["pred_fields"] += 1
            c["unresolved"] += r["pred_unresolved"]
        c["pred_values"] += r["_has_value"]
        if r["kind"] != "gt":
            continue
        gs, present = r["gt_status"], r["gt_status"] == "present"
        c["all_den"] += 1
        c["status_num"] += r["status_correct"]
        c["gt_redacted"] += gs == "redacted"
        if gs in HALLUCINATION_GT and r["_has_value"]:
            c["hall"] += 1
            c["hall_redacted"] += gs == "redacted"
        if gs in MISSING_STATUSES:
            c["miss_tp" if not r["_has_value"] else "miss_fn"] += 1
        if present:
            c["present_den"] += 1
            c["exact_num"] += r["exact_correct"]
            c["norm_num"] += r["normalized_correct"]
            c["miss_fp"] += not r["_has_value"]
            c["wrong_values"] += r["error_class"] == "wrong_value"
            if not r["_has_value"]:
                key = "structural_missing_values" if r["term_grouping_mismatch"] else r["error_class"]
                c[key] += 1
            if r["critical"]:
                c["crit_den"] += 1
                c["crit_num"] += r["normalized_correct"]
            if r["path"].startswith("terms["):
                c["cell_den"] += 1
                c["cell_num"] += r["normalized_correct"]
                c["strict_cell_num"] += r["normalized_correct"] and not r["term_grouping_mismatch"]
            if ".scores." in r["path"] and r["path"].startswith("tests["):
                c["test_den"] += 1
                c["test_num"] += r["normalized_correct"]
            if r["gt_page"] is not None and r["pred_page"] is not None:
                c["prov_den"] += 1
                c["prov_num"] += r["gt_page"] == r["pred_page"]
        if r["critical"]:
            c["crit_all_den"] += 1
            c["crit_all_num"] += r["field_correct"]
    c["success_den"] = int(c["crit_all_den"] > 0)
    c["success_num"] = int(c["crit_all_den"] > 0 and c["crit_all_num"] == c["crit_all_den"])
    c["pred_rows"] = al.pred_rows
    c["pred_rows_matched"] = al.matched_rows
    cells: dict[str, list[dict]] = {}
    for r in rows:
        if r["kind"] == "gt" and r["row"]:
            cells.setdefault(r["row"], []).append(r)
    missing = {p.row for p in al.pairs if p.row and p.row_missing}
    unknown = {r["row"] for r in rows if r["kind"] == "unknown" and r["row"] and r["_has_value"]}
    c["gt_terms"], c["pred_terms"], c["matched_terms"] = al.gt_terms, al.pred_terms, al.matched_terms
    c["unsupported_hallucination_count"] = c["hall"]
    for prefix in al.gt_rows:
        rc = cells[prefix]
        if view != "all" and any(x["gt_needs_review"] for x in rc):
            continue
        matched = prefix not in missing
        c["row_den"] += 1
        c["layout_mismatch_courses"] += rc[0]["term_grouping_mismatch"]
        c["row_matched"] += matched
        c["row_correct"] += matched and prefix not in unknown and all(x["field_correct"] for x in rc)
        c["row_core_correct"] += matched and all(x["field_correct"] for x in rc if ".marks." not in x["path"])
    return c


def _ratio(n, d):
    return n / d if d else None


def _view_metrics(c: Counter) -> dict:
    r = _ratio
    return {
        "exact_accuracy": r(c["exact_num"], c["present_den"]),
        "normalized_accuracy": r(c["norm_num"], c["present_den"]),
        "status_accuracy": r(c["status_num"], c["all_den"]),
        "critical_accuracy": r(c["crit_num"], c["crit_den"]),
        "document_success_rate": r(c["success_num"], c["success_den"]),
        "missing_precision": r(c["miss_tp"], c["miss_tp"] + c["miss_fp"]),
        "missing_recall": r(c["miss_tp"], c["miss_tp"] + c["miss_fn"]),
        "hallucination_count": c["hall"],
        "hallucination_rate": r(c["hall"], c["pred_values"]),
        "redacted_hallucination_count": c["hall_redacted"],
        "redacted_hallucination_rate": r(c["hall_redacted"], c["gt_redacted"]),
        "course_row_recall": r(c["row_matched"], c["row_den"]),
        "course_row_precision": r(c["pred_rows_matched"], c["pred_rows"]),
        "row_association_accuracy": r(c["row_correct"], c["row_den"]),
        "row_core_association_accuracy": r(c["row_core_correct"], c["row_den"]),
        "strict_course_row_recall": r(c["row_matched"] - c["layout_mismatch_courses"], c["row_den"]),
        "strict_cell_accuracy": r(c["strict_cell_num"], c["cell_den"]),
        "term_match_recall": r(c["matched_terms"], c["gt_terms"]),
        "term_match_precision": r(c["matched_terms"], c["pred_terms"]),
        "cell_accuracy": r(c["cell_num"], c["cell_den"]),
        "test_score_accuracy": r(c["test_num"], c["test_den"]),
        "provenance_accuracy": r(c["prov_num"], c["prov_den"]),
        "unresolved_rate": r(c["unresolved"], c["pred_fields"]),
        "counts": dict(c),
    }


# ------------------------------------------------------------------------------------------ cost / validity

def _reprice(call: dict) -> float:
    try:
        if call["provider"] == "bedrock" and call.get("input_tokens") is not None \
                and call.get("output_tokens") is not None:
            return runtime.bedrock_cost(call["model"], call["input_tokens"], call["output_tokens"])
        if call["provider"] == "textract" and call.get("pages"):
            return runtime.textract_cost(call["pages"], (call.get("params") or {}).get("features"))
    except (runtime.BudgetExceeded, KeyError):
        pass
    return call.get("est_cost_usd") or 0.0


def _cost(run: dict, pages: int | None) -> dict:
    calls = run.get("calls", [])
    new = [c for c in calls if not c["cache_hit"]]
    hit = [c for c in calls if c["cache_hit"]]
    new_cost = sum(c.get("cost_usd") or 0.0 for c in new)
    tok = lambda k: sum(c.get(k) or 0 for c in new)  # noqa: E731
    return {
        "new_cost_usd": new_cost,
        "cost_incl_cache_usd": new_cost + sum(_reprice(c) for c in hit),
        "api_calls": sum(c["provider"] != "local" for c in new),
        "cached_calls": len(hit),
        "retries": tok("retries"),
        "input_tokens": tok("input_tokens"), "output_tokens": tok("output_tokens"),
        "reasoning_tokens": tok("reasoning_tokens"),
        "latency_ms": sum(c.get("latency_ms") or 0.0 for c in new),
        "latency_incl_cache_ms": sum(c.get("latency_ms") or 0.0 for c in calls),
        "step_latency_ms": {sid: s.get("latency_ms", 0.0) for sid, s in run.get("steps", {}).items()},
        "wall_ms": run.get("wall_ms"),
        "pages": pages,
    }


def _text_pages(run: dict) -> list[dict] | None:
    return ((run.get("steps", {}).get(run.get("final_step"), {}) or {}).get("notes") or {}).get("text_pages")


def _schema_valid(run: dict) -> bool:
    if run.get("error") or (run.get("record") is None and not _text_pages(run)):
        return False
    for s in run.get("steps", {}).values():
        n = s.get("notes") or {}
        if n.get("schema_valid") is False or n.get("json_valid") is False:
            return False
        if any(n.get(k) for k in ("validation_errors", "parse_errors", "json_errors")):
            return False
    return True


def _inputs(run: dict) -> tuple[list[str], dict[str, DocumentRecord]]:
    cfg = next((s for s in run.get("config", {}).get("steps", []) if s["id"] == run.get("final_step")), {})
    ids = []
    for k, v in cfg.items():
        if k.endswith("_from"):
            ids += v if isinstance(v, list) else [v]
    recs = {}
    for sid in ids:
        rec = ((run.get("steps", {}).get(sid, {}) or {}).get("notes") or {}).get("record")
        if rec:
            recs[sid] = DocumentRecord.model_validate(rec)
    return ids, recs


def _consensus(gt: DocumentRecord, final_rows: list[dict], ids: list[str], recs: dict, spec: RecordSpec):
    if not ids:
        return None
    ids = [i for i in ids if i in recs]  # text-only inputs (OCR) have no record to compare
    if not ids:
        return {"available": False, "inputs": ids, "reason": "no input step stored a record"}
    final = {r["path"]: r for r in final_rows if r["kind"] == "gt"}
    inp = {sid: {r["path"]: r for r in (judge(p, spec) for p in align(gt, rec).pairs) if r["kind"] == "gt"}
           for sid, rec in recs.items()}
    out = {"available": True, "inputs": ids, "disagreements": 0, "resolved_correct": 0,
           "per_input": {sid: {"errors_fixed": 0, "errors_introduced": 0} for sid in ids}}
    for path, f in final.items():
        states = [inp[sid][path]["_state"] for sid in ids]
        disagree = len(ids) > 1 and len(set(states)) > 1 or len(ids) == 1 and states[0] != f["_state"]
        out["disagreements"] += disagree
        out["resolved_correct"] += disagree and f["field_correct"]
        for sid in ids:
            ok = inp[sid][path]["field_correct"]
            out["per_input"][sid]["errors_fixed"] += (not ok) and f["field_correct"]
            out["per_input"][sid]["errors_introduced"] += ok and not f["field_correct"]
    return out


def _ocr(gt: DocumentRecord, pages: list[dict]) -> dict:
    ws = lambda s: re.sub(r"\s+", "", s or "")  # noqa: E731
    text = {p["page"]: ws(p["text"]) for p in pages}
    items = [(ws(r.value), r.page) for r in flatten(gt).values() if r.status == "present" and r.value]
    per_page: dict[int, list[int]] = {}
    for v, page in items:
        if page is not None:
            slot = per_page.setdefault(page, [0, 0])
            slot[0] += v in text.get(page, "")
            slot[1] += 1
    return {"found": sum(any(v in t for t in text.values()) for v, _ in items), "total": len(items),
            "per_page": per_page}


# ------------------------------------------------------------------------------------------ driver

@dataclass
class RunResult:
    doc: str
    pipeline: str
    repeat: int
    rows: list[dict]
    counts: dict[str, Counter]
    cost: dict
    valid: bool
    text_only: bool
    consensus: dict | None
    ocr: dict | None
    error: str | None


def _resolve(path: str | Path) -> Path:
    p = Path(path)
    return p if p.exists() else runtime.ROOT / p


def _doc_pages(d: dict, gt: DocumentRecord) -> int | None:
    if d.get("pages"):
        return int(d["pages"])
    p = _resolve(d["path"])
    if p.is_dir():
        return len(list(p.glob("*.png"))) or None
    if p.suffix == ".pdf" and p.exists():
        try:
            import pymupdf
            return len(pymupdf.open(p))
        except Exception:
            pass
    pages = [r.page for r in flatten(gt).values() if r.page]
    return max(pages) if pages else None


def score_run(run: dict, gt: DocumentRecord, spec: RecordSpec, pages: int | None) -> RunResult:
    text = _text_pages(run)
    text_only = run.get("record") is None and not run.get("error") and bool(text)
    try:
        pred = DocumentRecord.model_validate(run["record"]) if run.get("record") else DocumentRecord()
    except ValidationError:
        pred, run = DocumentRecord(), {**run, "error": run.get("error") or "record does not validate"}
    al = align(gt, pred)
    rows = [judge(p, spec) for p in al.pairs]
    ids, recs = _inputs(run)
    return RunResult(
        doc=run["document_id"], pipeline=run["pipeline"], repeat=run.get("repeat", 0), rows=rows,
        counts={v: _count(rows, al, v) for v in VIEWS}, cost=_cost(run, pages), valid=_schema_valid(run),
        text_only=text_only, consensus=None if text_only else _consensus(gt, rows, ids, recs, spec),
        ocr=_ocr(gt, text) if text_only else None, error=run.get("error"))


def _mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else None


def _pipeline_metrics(runs: list[RunResult]) -> dict:
    text_only = all(r.text_only for r in runs)
    views = {}
    for v in VIEWS:
        total: Counter = Counter()
        for r in runs:
            total.update(r.counts[v])
        views[v] = None if text_only else _view_metrics(total)
    n = len(runs)
    costs = [r.cost for r in runs]
    incl = sum(c["cost_incl_cache_usd"] for c in costs)
    pages = [c["pages"] for c in costs]
    correct_fields = sum(r.counts["all"]["norm_num"] for r in runs)
    correct_docs = sum(r.counts["all"]["success_num"] for r in runs)
    steps = {sid: _mean(c["step_latency_ms"].get(sid, 0.0) for c in costs)
             for sid in dict.fromkeys(s for c in costs for s in c["step_latency_ms"])}
    out = {
        "n_runs": n,
        "documents": sorted({r.doc for r in runs}),
        "repeats": max(r.repeat for r in runs) + 1,
        "field_extractor": not text_only,
        "label": "not a field extractor (text only)" if text_only else "field extractor",
        **views,
        "schema_valid_rate": _ratio(sum(r.valid for r in runs), n),
        "errors": sorted({r.error for r in runs if r.error}),
        "cost": {
            "mean_new_cost_usd": _mean(c["new_cost_usd"] for c in costs),
            "mean_cost_incl_cache_usd": incl / n,
            "total_new_cost_usd": sum(c["new_cost_usd"] for c in costs),
            "total_cost_incl_cache_usd": incl,
            "mean_api_calls": _mean(c["api_calls"] for c in costs),
            "mean_cached_calls": _mean(c["cached_calls"] for c in costs),
            "total_retries": sum(c["retries"] for c in costs),
            "mean_input_tokens": _mean(c["input_tokens"] for c in costs),
            "mean_output_tokens": _mean(c["output_tokens"] for c in costs),
            "mean_reasoning_tokens": _mean(c["reasoning_tokens"] for c in costs),
            "cost_per_page_usd": _ratio(incl, sum(pages)) if all(p for p in pages) else None,
            "cost_per_correct_field_usd": None if text_only else _ratio(incl, correct_fields),
            "cost_per_correct_document_usd": None if text_only else _ratio(incl, correct_docs),
        },
        "latency": {
            "mean_ms": _mean(c["latency_ms"] for c in costs),
            "mean_incl_cache_ms": _mean(c["latency_incl_cache_ms"] for c in costs),
            "per_step_mean_ms": steps,
            "mean_wall_ms": _mean(c["wall_ms"] for c in costs) if all(c["wall_ms"] for c in costs) else None,
            "note": LATENCY_NOTE,
        },
        "consistency": None if text_only else _consistency(runs),
        "reconcile": None if text_only else _pool_consensus(runs),
        "ocr": _pool_ocr(runs) if text_only else None,
    }
    return out


def _consistency(runs: list[RunResult]) -> dict:
    groups: dict[str, list[RunResult]] = {}
    for r in runs:
        groups.setdefault(r.doc, []).append(r)
    same = total = 0
    for g in groups.values():
        if len(g) < 2:
            continue
        paths = [{x["path"]: x["_state"] for x in r.rows if x["kind"] == "gt"} for r in g]
        for p in paths[0]:
            total += 1
            same += len({ps.get(p) for ps in paths}) == 1
    accs = [a for r in runs if (a := _ratio(r.counts["all"]["norm_num"], r.counts["all"]["present_den"])) is not None]
    return {"consistency_rate": _ratio(same, total), "consistent_fields": same, "compared_fields": total,
            "run_accuracy": {"mean": _mean(accs), "min": min(accs, default=None), "max": max(accs, default=None),
                             "n_runs": len(accs)}}


def _pool_consensus(runs: list[RunResult]) -> dict | None:
    cs = [r.consensus for r in runs if r.consensus]
    if not cs:
        return None
    if not all(c["available"] for c in cs):
        return next(c for c in cs if not c["available"])
    out = {"available": True, "inputs": cs[0]["inputs"], "disagreements": sum(c["disagreements"] for c in cs),
           "resolved_correct": sum(c["resolved_correct"] for c in cs), "per_input": {}}
    for sid in cs[0]["inputs"]:
        out["per_input"][sid] = {k: sum(c["per_input"][sid][k] for c in cs) for k in ("errors_fixed", "errors_introduced")}
    return out


def _pool_ocr(runs: list[RunResult]) -> dict:
    found = sum(r.ocr["found"] for r in runs)
    total = sum(r.ocr["total"] for r in runs)
    pages: dict[int, list[int]] = {}
    for r in runs:
        for p, (f, t) in r.ocr["per_page"].items():
            slot = pages.setdefault(p, [0, 0])
            slot[0] += f
            slot[1] += t
    return {"ocr_value_recall": _ratio(found, total), "found": found, "total": total,
            "per_page": {str(p): {"recall": _ratio(f, t), "found": f, "total": t} for p, (f, t) in sorted(pages.items())}}


def _jsonl_row(r: RunResult, row: dict) -> dict:
    out = {k: v for k, v in row.items() if not k.startswith("_")}
    return {"doc": r.doc, "pipeline": r.pipeline, "repeat": r.repeat, **out}


def _tag_groups(documents: list[dict], runs: list) -> dict[str, dict[str, list]]:
    """tag -> value -> runs whose document carries it (config `tags:`). A list-valued tag (e.g. augmentation ops)
    counts the document under each value, so those slices overlap and are observational, not controlled."""
    tags = {d["id"]: d.get("tags") or {} for d in documents}
    out: dict[str, dict[str, list]] = {}
    for key in sorted({k for t in tags.values() for k in t}):
        for r in runs:
            v = tags.get(r.doc, {}).get(key)
            for val in (v if isinstance(v, list) else [] if v is None else [v]):
                out.setdefault(key, {}).setdefault(str(val), []).append(r)
    return out


def _by_tag(documents: list[dict], by_pipeline: dict[str, list[RunResult]]) -> dict:
    """pipeline -> tag -> value -> metrics, for tags with more than one value."""
    out: dict = {}
    for name, rs in by_pipeline.items():
        for key, groups in _tag_groups(documents, rs).items():
            if len(groups) > 1:
                out.setdefault(name, {})[key] = {v: _pipeline_metrics(g) | {"n_documents": len({r.doc for r in g})}
                                                 for v, g in sorted(groups.items())}
    return out


def evaluate_benchmark(config_path: str | Path, results_dir: str | Path | None = None) -> Path:
    cfg = yaml.safe_load(Path(config_path).read_text())
    spec = RecordSpec.load(_resolve(cfg["spec"]))
    out_dir = Path(results_dir or runtime.RESULTS_DIR) / cfg["name"]
    results: list[RunResult] = []
    docs: dict[str, int | None] = {}
    for d in cfg["documents"]:
        files = sorted((out_dir / "runs" / d["id"]).glob("*__r*.json"))
        if not files:
            continue
        gt = DocumentRecord.model_validate_json(_resolve(d["ground_truth"]).read_text())
        docs[d["id"]] = pages = _doc_pages(d, gt)
        results += [score_run(json.loads(f.read_text()), gt, spec, pages) for f in files]
    by_pipeline: dict[str, list[RunResult]] = {}
    for r in results:
        by_pipeline.setdefault(r.pipeline, []).append(r)
    metrics = {
        "config": cfg["name"], "n_documents": len(docs), "documents": list(docs), "document_pages": docs,
        "pipelines_without_runs": [p["name"] for p in cfg["pipelines"] if p["name"] not in by_pipeline],
        "pipelines": {name: _pipeline_metrics(rs) for name, rs in by_pipeline.items()},
        "by_tag": _by_tag(cfg["documents"], by_pipeline),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "metrics.json").write_text(json.dumps(metrics, indent=1, allow_nan=False))
    (out_dir / "METRICS.md").write_text(METRICS_MD)
    with open(out_dir / "fields.jsonl", "w") as f:
        for r in results:
            for row in r.rows:
                f.write(json.dumps(_jsonl_row(r, row), default=str) + "\n")
    return out_dir
