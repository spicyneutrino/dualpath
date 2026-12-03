"""Oracle runs: each document's own ground truth submitted as the prediction. Scoring them must give perfect
metrics; anything less is a ground-truth/evaluator mismatch, not a model error. Local, free."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from ..evaluate import evaluate_benchmark


def write_oracle_runs(config_path: str | Path, results_dir: str | Path, truth: str = "ground_truth") -> Path:
    """truth="ground_truth" submits each document's own GT; "source_truth" submits the unaugmented source record
    (for a variant), which must disagree exactly where fields were hidden."""
    cfg = yaml.safe_load(Path(config_path).read_text())
    out = Path(results_dir) / cfg["name"]
    for d in cfg["documents"]:
        gt_path = Path(d["ground_truth"])
        if truth == "source_truth":
            vdir = gt_path.parent
            gt_path = vdir.parents[1] / "documents" / json.loads((vdir / "meta.json").read_text())["doc_id"] / "source_truth.json"
        run = {"pipeline": f"oracle-{truth}", "document_id": d["id"], "document_sha256": "", "config": {},
               "started_at": "", "repeat": 0, "final_step": "oracle", "steps": {}, "calls": [],
               "record": json.loads(gt_path.read_text()), "error": None, "wall_ms": 0.0, "git_commit": "",
               "git_dirty": False}
        rdir = out / "runs" / d["id"]
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / f"oracle-{truth}__r0.json").write_text(json.dumps(run))
    return out


def oracle_metrics(config_path: str | Path, results_dir: str | Path, truth: str = "ground_truth") -> dict:
    write_oracle_runs(config_path, results_dir, truth)
    out = evaluate_benchmark(config_path, results_dir)
    return json.loads((out / "metrics.json").read_text())["pipelines"][f"oracle-{truth}"]
