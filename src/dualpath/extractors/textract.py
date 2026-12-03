"""Amazon Textract steps: per-page synchronous calls with raw Blocks cached for offline re-derivation."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import boto3
from botocore.config import Config

from ..documents import Page
from ..pipeline import Context, PageText, StepResult, step
from ..runtime import CallRecord, cached_call, textract_cost
from ..schema import DocumentRecord, FieldSpec, Reading

FEATURES = {"TABLES", "FORMS", "LAYOUT", "QUERIES", "SIGNATURES"}
MAX_QUERIES_PER_PAGE = 15  # synchronous AnalyzeDocument limit
MAX_WORKERS = 2
MAX_IMAGE_BYTES = 10 * 1024 * 1024


@lru_cache(maxsize=1)
def _client():
    cfg = Config(retries={"max_attempts": 2, "mode": "standard"}, read_timeout=60)
    return boto3.client("textract", region_name=os.environ.get("AWS_REGION", "us-east-1"), config=cfg)


def analyze_page(ctx: Context, page: Page, features: list[str], queries: list[dict], stage: str,
                 bypass_cache: bool = False) -> tuple[dict, CallRecord]:
    """One Textract call for one page. `queries` items are {"text": ..., "alias": ...}."""
    unknown = set(features) - FEATURES
    if unknown:
        raise ValueError(f"unknown Textract features {sorted(unknown)}")
    if "QUERIES" in features and not queries:
        raise ValueError("QUERIES feature needs at least one query")
    if len(queries) > MAX_QUERIES_PER_PAGE:
        raise ValueError(f"{len(queries)} queries exceed the {MAX_QUERIES_PER_PAGE}-per-page limit")
    if len(page.png) > MAX_IMAGE_BYTES:
        raise ValueError(f"page {page.number} is {len(page.png)} bytes; Textract sync limit is 10 MB")
    ctx.document.assert_cloud_ok(page, service="textract")
    features = sorted(features)
    request = {"png_sha": page.sha256, "features": features, "queries": queries}
    model = "AnalyzeDocument" if features else "DetectDocumentText"

    def call() -> tuple[dict, dict]:
        args = {"Document": {"Bytes": page.png}}
        if features:
            args["FeatureTypes"] = features
            if queries:
                args["QueriesConfig"] = {"Queries": [
                    {"Text": q["text"], **({"Alias": q["alias"]} if q.get("alias") else {})} for q in queries]}
            resp = _client().analyze_document(**args)
        else:
            resp = _client().detect_document_text(**args)
        usage = {"pages": 1, "cost_usd": textract_cost(1, features),
                 "retries": resp.get("ResponseMetadata", {}).get("RetryAttempts", 0)}
        return {"blocks": resp["Blocks"], "metadata": resp.get("DocumentMetadata", {})}, usage

    return cached_call(stage, "textract", model, request, textract_cost(1, features), call,
                       bypass_cache=bypass_cache, params={"features": features, "n_queries": len(queries)})


def _index(blocks: list[dict]) -> dict[str, dict]:
    return {b["Id"]: b for b in blocks}


def _related(block: dict, kind: str) -> list[str]:
    return [i for r in block.get("Relationships", []) if r["Type"] == kind for i in r["Ids"]]


def _words(block: dict, idx: dict[str, dict]) -> str:
    parts = []
    for cid in _related(block, "CHILD"):
        c = idx[cid]
        if c["BlockType"] == "WORD":
            parts.append(c["Text"])
        elif c["BlockType"] == "SELECTION_ELEMENT":
            parts.append("[x]" if c.get("SelectionStatus") == "SELECTED" else "[ ]")
    return " ".join(parts)


def _layout_text(block: dict, idx: dict[str, dict]) -> str:
    lines = []
    for cid in _related(block, "CHILD"):
        c = idx[cid]
        if c["BlockType"] == "LINE":
            lines.append(c["Text"])
        elif c["BlockType"].startswith("LAYOUT_"):
            lines.append(_layout_text(c, idx))
    return "\n".join(lines)


def _bbox(block: dict) -> list[float]:
    b = block["Geometry"]["BoundingBox"]
    return [round(b[k], 4) for k in ("Left", "Top", "Width", "Height")]


def parse_kv(blocks: list[dict], idx: dict[str, dict]) -> list[dict]:
    out = []
    for b in blocks:
        if b["BlockType"] != "KEY_VALUE_SET" or "KEY" not in b.get("EntityTypes", []):
            continue
        value_ids = _related(b, "VALUE")
        value = " ".join(_words(idx[v], idx) for v in value_ids).strip()
        conf = [b["Confidence"]] + [idx[v]["Confidence"] for v in value_ids]
        out.append({"key": _words(b, idx), "value": value, "confidence": round(min(conf), 2)})
    return out


def parse_tables(blocks: list[dict], idx: dict[str, dict]) -> list[str]:
    out = []
    for t in (b for b in blocks if b["BlockType"] == "TABLE"):
        cells = {}
        for cid in _related(t, "CHILD"):
            c = idx[cid]
            if c["BlockType"] == "CELL":
                cells[(c["RowIndex"], c["ColumnIndex"])] = _words(c, idx).replace("|", "\\|")
        if not cells:
            continue
        nrows, ncols = max(r for r, _ in cells), max(c for _, c in cells)
        rows = [[cells.get((r, c), "") for c in range(1, ncols + 1)] for r in range(1, nrows + 1)]
        lines = ["| " + " | ".join(row) + " |" for row in rows]
        lines.insert(1, "|" + " --- |" * ncols)
        out.append("\n".join(lines))
    return out


def parse_layout(blocks: list[dict], idx: dict[str, dict]) -> list[dict]:
    layout = [b for b in blocks if b["BlockType"].startswith("LAYOUT_")]
    nested = {c for b in layout for c in _related(b, "CHILD")}
    return [{"type": b["BlockType"].removeprefix("LAYOUT_"), "text": _layout_text(b, idx), "bbox": _bbox(b)}
            for b in layout if b["Id"] not in nested]


def parse_queries(blocks: list[dict], idx: dict[str, dict]) -> dict[str, dict]:
    """alias (or query text) -> {"query", "text", "confidence", "alternatives"}; text is None when unanswered."""
    out = {}
    for b in blocks:
        if b["BlockType"] != "QUERY":
            continue
        q = b["Query"]
        answers = [idx[i] for i in _related(b, "ANSWER") if idx[i].get("Text", "").strip()]
        answers.sort(key=lambda a: -a.get("Confidence", 0))
        top = answers[0] if answers else None
        out[q.get("Alias") or q["Text"]] = {
            "query": q["Text"],
            "text": top["Text"] if top else None,
            "confidence": round(top.get("Confidence", 0), 2) if top else None,
            "alternatives": [a["Text"] for a in answers[1:]],
        }
    return out


def blocks_to_pagetext(number: int, blocks: list[dict], features: list[str]) -> PageText:
    idx = _index(blocks)
    lines = [b["Text"] for b in blocks if b["BlockType"] == "LINE"]
    layout = parse_layout(blocks, idx) if "LAYOUT" in features else []
    text = "\n".join(e["text"] for e in layout) if layout else "\n".join(lines)
    structured = {
        "kv": parse_kv(blocks, idx),
        "tables_md": parse_tables(blocks, idx),
        "layout": layout,
        "signatures": sum(b["BlockType"] == "SIGNATURE" for b in blocks),
        "queries": parse_queries(blocks, idx),
    }
    return PageText(number, text, structured)


def _pool(fn, items):
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        return list(pool.map(fn, items))


@step("textract")
def textract_step(ctx: Context, cfg: dict) -> StepResult:
    features = list(cfg.get("features") or [])
    queries = [q if isinstance(q, dict) else {"text": q} for q in cfg.get("queries") or []]
    pages = [ctx.document.page(n) for n in cfg.get("pages") or range(1, len(ctx.document.pages) + 1)]
    bypass = bool(cfg.get("bypass_cache"))
    results = _pool(lambda p: analyze_page(ctx, p, features, queries, "textract", bypass), pages)
    out = [blocks_to_pagetext(p.number, resp["blocks"], features) for p, (resp, _) in zip(pages, results)]
    return StepResult(out, [rec for _, rec in results])


def build_query(spec: FieldSpec) -> str:
    words = spec.path.replace(".", " ").replace("_", " ")
    q = f"Is the {words}? Answer yes or no." if spec.type == "bool" else f"What is the {words}?"
    return f"{q} ({spec.description})" if spec.description else q


def _select_fields(ctx: Context, cfg: dict) -> list[FieldSpec]:
    wanted = cfg.get("fields")
    return [f for f in ctx.spec.fields
            if not wanted or any(f.path == w or f.path.startswith(w) for w in wanted)]


def _pages_for(path: str, pages) -> list[int]:
    if isinstance(pages, dict):
        return sorted({n for k, ns in pages.items() if path == k or path.startswith(k) for n in ns})
    return list(pages)


def map_answers(specs: list[FieldSpec], query_text: dict[str, str],
                answers_by_page: dict[int, dict[str, dict]], threshold: float) -> dict[str, Reading]:
    """Per field, take the highest-confidence answer across pages; blank when none."""
    fields = {}
    for spec in specs:
        found = [(page, a[spec.path]) for page, a in sorted(answers_by_page.items())
                 if a.get(spec.path, {}).get("text")]
        q = query_text[spec.path]
        if not found:
            fields[spec.path] = Reading(status="blank", evidence=q)
            continue
        page, best = max(found, key=lambda pa: pa[1]["confidence"])
        others = [a["text"] for p, a in found if a is not best] + best["alternatives"]
        conf = best["confidence"]
        fields[spec.path] = Reading(value=best["text"], page=page, evidence=f"{q} (confidence {conf:.1f})",
                                    alternatives=others, needs_review=conf < threshold)
    return fields


@step("textract_queries")
def textract_queries_step(ctx: Context, cfg: dict) -> StepResult:
    specs = _select_fields(ctx, cfg)
    overrides = cfg.get("query_text") or {}
    query_text = {s.path: overrides.get(s.path) or build_query(s) for s in specs}
    batch_size = min(int(cfg.get("max_queries", MAX_QUERIES_PER_PAGE)), MAX_QUERIES_PER_PAGE)
    pages = cfg.get("pages") or range(1, len(ctx.document.pages) + 1)
    tasks = []  # (page number, [spec paths])
    for n in sorted({n for s in specs for n in _pages_for(s.path, pages)}):
        paths = [s.path for s in specs if n in _pages_for(s.path, pages)]
        tasks += [(n, paths[i:i + batch_size]) for i in range(0, len(paths), batch_size)]
    bypass = bool(cfg.get("bypass_cache"))

    def run(task: tuple[int, list[str]]):
        n, paths = task
        qs = [{"text": query_text[p], "alias": p} for p in paths]
        return analyze_page(ctx, ctx.document.page(n), ["QUERIES"], qs, "textract_queries", bypass)

    results = _pool(run, tasks)
    answers: dict[int, dict[str, dict]] = {}
    for (n, _), (resp, _) in zip(tasks, results):
        answers.setdefault(n, {}).update(parse_queries(resp["blocks"], _index(resp["blocks"])))
    fields = map_answers(specs, query_text, answers, float(cfg.get("threshold", 50)))
    return StepResult(DocumentRecord(fields=fields), [rec for _, rec in results])
