"""Config-driven pipelines. A pipeline is an ordered list of steps; each step reads earlier step outputs
from the context by id and returns its own output plus the calls it made."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from .documents import Document, load
from .runtime import RESULTS_DIR, ROOT, CallRecord
from .schema import DocumentRecord, RecordSpec


@dataclass
class PageText:
    """Text from one page as produced by a text/OCR extractor. `text` is layout-preserving plain text;
    `structured` holds extractor-specific extras (key-value pairs, tables as markdown, query answers)."""

    page: int
    text: str
    structured: dict = field(default_factory=dict)


@dataclass
class StepResult:
    output: Any  # list[PageText] | DocumentRecord | dict
    calls: list[CallRecord] = field(default_factory=list)
    notes: dict = field(default_factory=dict)


@dataclass
class Context:
    document: Document
    spec: RecordSpec
    bypass_cache: bool = False
    outputs: dict[str, StepResult] = field(default_factory=dict)

    def get(self, step_id: str) -> StepResult:
        return self.outputs[step_id]


Step = Callable[[Context, dict], StepResult]
STEPS: dict[str, Step] = {}

# Modules that register step kinds via @step. Each owns its own file.
STEP_MODULES = [
    "dualpath.extractors.native",
    "dualpath.extractors.tesseract",
    "dualpath.extractors.labelled",
    "dualpath.extractors.textract",
    "dualpath.extractors.llm",
    "dualpath.normalize",
]


def step(kind: str) -> Callable[[Step], Step]:
    def register(fn: Step) -> Step:
        STEPS[kind] = fn
        return fn

    return register


def _load_steps() -> None:
    for mod in STEP_MODULES:
        try:
            importlib.import_module(mod)
        except ModuleNotFoundError as e:
            if e.name != mod:
                raise


@dataclass
class PipelineRun:
    pipeline: str
    document_id: str
    document_sha256: str
    config: dict
    started_at: str
    repeat: int
    final_step: str
    steps: dict[str, dict]
    calls: list[dict]
    record: dict | None
    error: str | None = None
    wall_ms: float = 0.0
    git_commit: str = ""
    git_dirty: bool = True


def run_pipeline(doc: Document, spec: RecordSpec, pipeline: dict, bypass_cache: bool = False,
                 repeat: int = 0, shared: dict[str, StepResult] | None = None) -> PipelineRun:
    """`shared` lets pipelines in one benchmark reuse identical upstream steps (keyed by step config)."""
    _load_steps()
    ctx = Context(document=doc, spec=spec, bypass_cache=bypass_cache)
    started = datetime.now(timezone.utc).isoformat()
    t0 = time.perf_counter()
    calls: list[CallRecord] = []
    steps_meta: dict[str, dict] = {}
    error = None
    for cfg in pipeline["steps"]:
        sid, kind = cfg["id"], cfg["kind"]
        share_key = json.dumps({k: v for k, v in cfg.items() if k != "id"}, sort_keys=True)
        try:
            if shared is not None and not bypass_cache and share_key in shared and not _depends(cfg):
                res = shared[share_key]
            else:
                res = STEPS[kind](ctx, cfg)
                if shared is not None and not _depends(cfg):
                    shared[share_key] = res
        except Exception as e:  # recorded, not hidden: the run is scored as failed
            error = f"step {sid} ({kind}): {type(e).__name__}: {e}"
            break
        ctx.outputs[sid] = res
        calls += res.calls
        if isinstance(res.output, DocumentRecord):
            res.notes = {**res.notes, "record": res.output.model_dump()}
        elif isinstance(res.output, list) and all(isinstance(x, PageText) for x in res.output):
            res.notes = {**res.notes, "text_pages": [{"page": x.page, "text": x.text} for x in res.output]}
        steps_meta[sid] = {"kind": kind, "notes": res.notes,
                           "latency_ms": sum(c.latency_ms for c in res.calls if not c.cache_hit),
                           "cost_usd": sum(c.cost_usd for c in res.calls if not c.cache_hit)}
    final = pipeline.get("output", pipeline["steps"][-1]["id"])
    out = ctx.outputs.get(final)
    record = out.output.model_dump() if out and isinstance(out.output, DocumentRecord) else None
    return PipelineRun(pipeline=pipeline["name"], document_id=doc.id, document_sha256=doc.sha256,
                       config=pipeline, started_at=started, repeat=repeat, final_step=final,
                       steps=steps_meta, calls=[asdict(c) for c in calls], record=record, error=error,
                       wall_ms=(time.perf_counter() - t0) * 1000, **_git_state())


def _git_state() -> dict:
    # Deployed images have no git binary or .git directory; the build bakes the commit into DUALPATH_GIT_COMMIT.
    baked = os.environ.get("DUALPATH_GIT_COMMIT")
    if baked:
        return {"git_commit": baked, "git_dirty": False}
    run = lambda *a: subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True).stdout.strip()  # noqa: E731
    try:
        return {"git_commit": run("rev-parse", "HEAD"), "git_dirty": bool(run("status", "--porcelain", "--untracked-files=no"))}
    except OSError:
        return {"git_commit": "", "git_dirty": True}


def _depends(cfg: dict) -> bool:
    return any(k.endswith("_from") for k in cfg)


def run_benchmark(config_path: str | Path, only: list[str] | None = None, bypass_cache: bool = False,
                  repeats: int | None = None) -> Path:
    cfg = yaml.safe_load(Path(config_path).read_text())
    spec = RecordSpec.load(cfg["spec"])
    out_dir = RESULTS_DIR / cfg["name"]
    out_dir.mkdir(parents=True, exist_ok=True)
    for d in cfg["documents"]:
        doc = load(d["path"], d["id"])
        shared: dict[str, StepResult] = {}
        for p in cfg["pipelines"]:
            if only and p["name"] not in only:
                continue
            n = repeats or p.get("repeats", 1)
            for r in range(n):
                run = run_pipeline(doc, spec, p, bypass_cache=bypass_cache or r > 0, repeat=r,
                                   shared=None if r > 0 else shared)
                path = out_dir / "runs" / doc.id / f"{p['name']}__r{r}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(asdict(run), indent=1, default=str))
                status = run.error or "ok"
                cost = sum(c["cost_usd"] for c in run.calls if not c["cache_hit"])
                print(f"{doc.id} {p['name']} r{r}: {status} new_cost=${cost:.4f}")
    return out_dir
