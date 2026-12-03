"""Turns metrics.json and fields.jsonl into report.md plus Pareto charts."""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib
import yaml

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from . import runtime  # noqa: E402

SEVERITY = ["redacted_hallucination", "hallucination", "extra_row", "unknown_path", "wrong_value",
            "missing_row", "missing_value", "false_missing", "wrong_status", "absent_status"]


def pareto(points: dict[str, tuple[float | None, float | None]]) -> list[str]:
    """Names not dominated by another point. y is maximized, x minimized; ties stay; points with a
    missing coordinate are excluded. Input order is kept."""
    valid = {k: v for k, v in points.items() if v[0] is not None and v[1] is not None}
    def dominates(q, p):
        return q[0] >= p[0] and q[1] <= p[1] and (q[0] > p[0] or q[1] < p[1])
    return [k for k, p in valid.items() if not any(dominates(q, p) for o, q in valid.items() if o != k)]


def _pct(x):
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _usd(x):
    return "n/a" if x is None else f"${x:.6f}"


def _sec(ms):
    return "n/a" if ms is None else f"{ms / 1000:.1f} s"


def _num(x):
    return "n/a" if x is None else f"{x:,.1f}".rstrip("0").rstrip(".")


def _cell(v, limit=60):
    s = "" if v is None else str(v).replace("|", "\\|").replace("\n", " ")
    return s if len(s) <= limit else s[:limit - 1] + "\u2026"


def _table(headers: list[str], rows: list[list]) -> str:
    if not rows:
        return "_none_\n"
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(lines) + "\n"


def _chart(path: Path, points: dict, xlabel: str, title: str, xscale=1.0, ranges: dict | None = None,
           log: bool = False, label_all: bool = True) -> list[str]:
    path.unlink(missing_ok=True)
    front = pareto(points)
    valid = {k: v for k, v in points.items() if v[0] is not None and v[1] is not None}
    if not valid:
        return front
    fig, ax = plt.subplots(figsize=(7, 4.5))
    for name, (acc, x) in valid.items():
        on = name in front
        ax.scatter(x * xscale, acc, s=70, zorder=3, color="#1f6f8b" if on else "none",
                   edgecolor="#1f6f8b", linewidth=1.5)
        lo, hi = (ranges or {}).get(name, (acc, acc))
        if hi > lo:
            ax.vlines(x * xscale, lo, hi, color="#1f6f8b", alpha=0.4, linewidth=2, zorder=1)
        if on or label_all:
            ax.annotate(name, (x * xscale, acc), textcoords="offset points", xytext=(6, 6), fontsize=8)
    line = sorted((valid[k][1] * xscale, valid[k][0]) for k in front)
    ax.step([p[0] for p in line], [p[1] for p in line], where="post", color="#1f6f8b", alpha=0.5, zorder=2)
    if log:
        ax.set_xscale("log")
    ax.set_xlabel(xlabel)
    ax.set_ylabel("Normalized accuracy")
    ax.set_title(title, fontsize=10)
    ax.set_ylim(-0.02, 1.05)
    ax.grid(alpha=0.25)
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)
    return front


def _failures(rows: list[dict], top_n: int) -> list[list]:
    groups: dict[tuple, dict] = {}
    for r in rows:
        bad = r["field_correct"] is False or (r["kind"] != "gt" and r["pred_raw"])
        if not bad:
            continue
        g = groups.setdefault((r["pipeline"], r["doc"], r["path"]), {**r, "wrong": 0})
        g["wrong"] += 1
    out = []
    for pipeline in dict.fromkeys(k[0] for k in groups):
        gs = [g for k, g in groups.items() if k[0] == pipeline]
        sev = lambda g: SEVERITY.index(g["error_class"]) if g["error_class"] in SEVERITY else len(SEVERITY)  # noqa: E731
        gs.sort(key=lambda g: (not g["critical"], sev(g), -g["wrong"], g["path"]))
        for g in gs[:top_n]:
            gt = g["gt_raw"] if g["gt_raw"] is not None else (f"({g['gt_status']})" if g["gt_status"] else "(none)")
            pred = g["pred_raw"] if g["pred_raw"] is not None else f"({g['pred_status']})"
            out.append([pipeline, g["doc"], f"`{_cell(g['path'], 70)}`", "yes" if g["critical"] else "",
                        g["error_class"], _cell(gt), _cell(pred), g["wrong"]])
    return out


def write_report(config_path: str | Path, results_dir: str | Path | None = None, top_n: int = 10) -> Path:
    cfg = yaml.safe_load(Path(config_path).read_text())
    out_dir = Path(results_dir or runtime.RESULTS_DIR) / cfg["name"]
    m = json.loads((out_dir / "metrics.json").read_text())
    fields = [json.loads(line) for line in (out_dir / "fields.jsonl").read_text().splitlines() if line]
    n = m["n_documents"]
    measured = f"measured on {n} document(s)"
    pipes = m["pipelines"]
    fe = {k: v for k, v in pipes.items() if v["field_extractor"]}
    docs = ", ".join(m["documents"])
    md = [f"# Benchmark report: {m['config']}", "",
          f"Measured on {n} document(s): {docs}. Values pool every run and repeat of a pipeline "
          "(micro-average); definitions are in METRICS.md. `n/a` means the denominator was 0 or the metric does "
          "not apply.", ""]
    if n < 5:
        md += [f"With {n} document(s) these numbers describe this sample only and do not support general "
               "claims about the pipelines.", ""]

    def section(title, headers, rows):
        md.extend([f"## {title} ({measured})", "", _table(headers, rows)])

    def label(name):
        return name if pipes[name]["field_extractor"] else f"{name} (not a field extractor)"

    def frows(fn, view="all"):
        return [[name, *fn(p[view], p)] for name, p in fe.items()]

    section("Main comparison, all GT fields",
            ["Pipeline", "Runs", "Normalized acc", "Exact acc", "Status acc", "Doc success", "Consistency",
             "Schema valid", "Unresolved"],
            frows(lambda v, p: [p["n_runs"], _pct(v["normalized_accuracy"]), _pct(v["exact_accuracy"]),
                                _pct(v["status_accuracy"]), _pct(v["document_success_rate"]),
                                _pct(p["consistency"]["consistency_rate"]), _pct(p["schema_valid_rate"]),
                                _pct(v["unresolved_rate"])]))
    section("Main comparison, excluding GT fields marked needs_review",
            ["Pipeline", "Normalized acc", "Exact acc", "Status acc", "Critical acc", "Doc success"],
            frows(lambda v, p: [_pct(v["normalized_accuracy"]), _pct(v["exact_accuracy"]),
                                _pct(v["status_accuracy"]), _pct(v["critical_accuracy"]),
                                _pct(v["document_success_rate"])], "excluding_needs_review"))
    section("Critical fields",
            ["Pipeline", "Critical acc", "Doc success", "Test-score acc", "Provenance acc"],
            frows(lambda v, p: [_pct(v["critical_accuracy"]), _pct(v["document_success_rate"]),
                                _pct(v["test_score_accuracy"]), _pct(v["provenance_accuracy"])]))
    section("Table extraction",
            ["Pipeline", "Course-row recall", "Course-row precision", "Row association", "Core row association", "Cell acc"],
            frows(lambda v, p: [_pct(v["course_row_recall"]), _pct(v["course_row_precision"]),
                                _pct(v["row_association_accuracy"]), _pct(v["row_core_association_accuracy"]), _pct(v["cell_accuracy"])]))
    section("Hallucination and missing fields",
            ["Pipeline", "Hallucinations", "Rate", "Redacted-field hallucinations", "Redacted rate",
             "Missing precision", "Missing recall"],
            frows(lambda v, p: [v["hallucination_count"], _pct(v["hallucination_rate"]),
                                v["redacted_hallucination_count"], _pct(v["redacted_hallucination_rate"]),
                                _pct(v["missing_precision"]), _pct(v["missing_recall"])]))
    section("Cost per document",
            ["Pipeline", "New-call cost", "Cost incl. cache", "API calls", "Retries", "Cost/page",
             "Cost/correct field", "Cost/correct doc", "Tokens in / out / reasoning"],
            [[label(k), _usd(p["cost"]["mean_new_cost_usd"]), _usd(p["cost"]["mean_cost_incl_cache_usd"]),
              _num(p["cost"]["mean_api_calls"]), p["cost"]["total_retries"], _usd(p["cost"]["cost_per_page_usd"]),
              _usd(p["cost"]["cost_per_correct_field_usd"]), _usd(p["cost"]["cost_per_correct_document_usd"]),
              " / ".join(_num(p["cost"][f"mean_{t}_tokens"]) for t in ("input", "output", "reasoning"))]
             for k, p in pipes.items()])
    section("Latency",
            ["Pipeline", "Wall clock", "Summed call time (new calls)", "Summed call time incl. cache hits",
             "Per step (ms, new calls)"],
            [[label(k), _sec(p["latency"].get("mean_wall_ms")), _sec(p["latency"]["mean_ms"]),
              _sec(p["latency"]["mean_incl_cache_ms"]),
              ", ".join(f"{s}: {_num(v)}" for s, v in p["latency"]["per_step_mean_ms"].items())]
             for k, p in pipes.items()])
    md += ["Summed call time adds call latencies; calls run in parallel, so it overstates wall clock. "
           "Wall clock is n/a for runs recorded before it was logged.", ""]

    for name, keys in (m.get("by_tag") or {}).items():
        rows = []
        for key, vals in keys.items():
            for val, g in vals.items():
                a = g["all"] or {}
                rows.append([key, val, g["n_documents"], g["n_runs"],
                             _pct(g["ocr"]["ocr_value_recall"]) if g["ocr"] else _pct(a.get("normalized_accuracy")),
                             _pct(a.get("critical_accuracy")), _pct(a.get("missing_recall")),
                             _pct(a.get("hallucination_rate"))])
        section(f"By tag: {label(name)}", ["Tag", "Value", "Docs", "Runs",
                                           "Norm acc (OCR value recall for text-only)", "Critical acc",
                                           "Missing recall", "Hallucination rate"], rows)

    ocr = {k: p for k, p in pipes.items() if p["ocr"]}
    if ocr:
        section("Text-only extractors (not field extractors)",
                ["Pipeline", "OCR value recall", "Per page", "Schema valid"],
                [[f"{k} (not a field extractor)", _pct(p["ocr"]["ocr_value_recall"]),
                  ", ".join(f"p{pg}: {_pct(v['recall'])}" for pg, v in p["ocr"]["per_page"].items()),
                  _pct(p["schema_valid_rate"])] for k, p in ocr.items()])
    rec = {k: p["reconcile"] for k, p in fe.items() if p["reconcile"]}
    if rec:
        rows = []
        for k, r in rec.items():
            if not r["available"]:
                rows.append([k, ", ".join(r["inputs"]), "n/a", "n/a", r["reason"]])
                continue
            per = "; ".join(f"{s}: fixed {v['errors_fixed']}, introduced {v['errors_introduced']}"
                            for s, v in r["per_input"].items())
            rows.append([k, ", ".join(r["inputs"]), r["disagreements"], r["resolved_correct"], per])
        section("Steps that consume other records",
                ["Pipeline", "Inputs", "Disagreements", "Resolved correctly", "Per input"], rows)

    charts = [("accuracy_vs_cost", "Cost per document, incl. cache-hit calls (USD)", "cost per doc",
               lambda p: p["cost"]["mean_cost_incl_cache_usd"], 1.0, _usd),
              ("accuracy_vs_latency", "Summed call time per document, incl. cache-hit calls (s)", "summed call time",
               lambda p: p["latency"]["mean_incl_cache_ms"], 1 / 1000, _sec),
              ("accuracy_vs_unresolved", "Unresolved rate (needs_review or alternatives)", "unresolved rate",
               lambda p: p["all"]["unresolved_rate"], 1.0, _pct)]
    md += [f"## Charts and Pareto frontiers ({measured})", "",
           "Accuracy is maximized, the x metric minimized. Filled points are on the frontier. Vertical bars span "
           "the per-run accuracy range across repeats; frontier membership is decided on means, so overlapping bars "
           "mean the ordering is not established. Text-only extractors have no accuracy and are not plotted.", ""]
    for fname, xlabel, short, getx, scale, fmt in charts:
        pts = {k: (p["all"]["normalized_accuracy"], getx(p)) for k, p in fe.items()}
        ranges = {k: (ra["min"], ra["max"]) for k, p in fe.items()
                  if (ra := (p.get("consistency") or {}).get("run_accuracy"))}
        front = _chart(out_dir / f"{fname}.png", pts, xlabel,
                       f"Normalized accuracy vs {short} ({measured})", scale, ranges)
        md += [f"### Normalized accuracy vs {short}", ""]
        if (out_dir / f"{fname}.png").exists():
            md += [f"![{fname}]({fname}.png)", ""]
        md += [f"Frontier ({measured}):", ""]
        md += [f"- {k}: accuracy {_pct(pts[k][0])}, {short} {fmt(pts[k][1])}" for k in front] or ["- none"]
        md.append("")
    md += [f"## Top field errors ({measured})", "",
           f"Up to {top_n} per pipeline: critical fields first, then by severity. `Runs wrong` counts runs "
           "(repeats included) in which the path was wrong.", "",
           _table(["Pipeline", "Doc", "Path", "Critical", "Error class", "GT", "Pred", "Runs wrong"],
                  _failures([r for r in fields if r["pipeline"] in fe], top_n))]
    path = out_dir / "report.md"
    path.write_text("\n".join(md))
    return path


def write_combined(selection_path: str | Path, results_dir: str | Path | None = None) -> Path:
    """One accuracy-vs-cost Pareto chart across rounds. Selection yaml: {name, rounds: {round: [pipeline, ...]}}."""
    sel = yaml.safe_load(Path(selection_path).read_text())
    base = Path(results_dir or runtime.RESULTS_DIR)
    pts, ranges = {}, {}
    for rnd, names in sel["rounds"].items():
        pipes = json.loads((base / rnd / "metrics.json").read_text())["pipelines"]
        for name in names:
            p = pipes[name]
            key = f"{rnd}/{name}"
            pts[key] = (p["all"]["normalized_accuracy"], p["cost"]["mean_cost_incl_cache_usd"])
            if ra := (p.get("consistency") or {}).get("run_accuracy"):
                ranges[key] = (ra["min"], ra["max"])
    out = base / f"{sel['name']}.png"
    front = _chart(out, pts, "Cost per document, incl. cache-hit calls (USD, log scale)",
                   "Normalized accuracy vs cost, all rounds (one document); labels on frontier only",
                   1.0, ranges, log=True, label_all=False)
    rows = [f"| {k} | {'yes' if k in front else ''} | {_pct(a)} | "
            f"{'-'.join(_pct(v) for v in ranges[k]) if k in ranges else ''} | {_usd(c)} |"
            for k, (a, c) in sorted(pts.items(), key=lambda kv: -kv[1][0])]
    out.with_suffix(".md").write_text(
        f"# {sel['name']}\n\n![chart]({out.name})\n\n| Round/pipeline | Frontier | Norm acc | Per-run range | Cost/doc |\n"
        "|---|---|---|---|---|\n" + "\n".join(rows) + "\n")
    return out
