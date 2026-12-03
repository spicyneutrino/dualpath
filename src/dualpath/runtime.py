"""Shared run-time services: content-addressed cache, call records, and the shared spend ledger."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import yaml

def _find_root() -> Path:
    here = Path(__file__).resolve()
    for parent in (here.parents[2], here.parents[1], Path.cwd()):
        if (parent / "benchmarks" / "pricing.yaml").is_file():
            return parent
    return here.parents[2]


ROOT = _find_root()
CACHE_DIR = Path(os.environ.get("DUALPATH_CACHE", ROOT / ".cache"))
RESULTS_DIR = Path(os.environ.get("DUALPATH_RESULTS", ROOT / "benchmarks" / "results"))
LEDGER = RESULTS_DIR / "ledger.jsonl"
BUDGET_USD = float(os.environ.get("DUALPATH_BUDGET_USD", "10"))


def request_key(request: Any) -> str:
    return hashlib.sha256(json.dumps(request, sort_keys=True, default=str).encode()).hexdigest()


@dataclass
class CallRecord:
    stage: str
    provider: str  # bedrock | textract | local
    model: str
    request_sha: str
    params: dict = field(default_factory=dict)
    prompt_sha: str | None = None
    cache_hit: bool = False
    started_at: str = ""
    latency_ms: float = 0.0
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    pages: int | None = None
    est_cost_usd: float = 0.0
    cost_usd: float = 0.0  # computed from reported usage; 0 for cache hits
    retries: int = 0
    stop_reason: str | None = None
    error: str | None = None


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class JobSpend:
    case_id: str | None = None
    call_count: int = 0
    cost_usd: float = 0.0


_job_spend: ContextVar[JobSpend | None] = ContextVar("job_spend", default=None)


@contextmanager
def track_job_spend():
    spend = JobSpend()
    token = _job_spend.set(spend)
    try:
        yield spend
    finally:
        _job_spend.reset(token)


@lru_cache(maxsize=1)
def _dynamodb_ledger(table: str):
    from .aws_store import DynamoDbSpendLedger

    return DynamoDbSpendLedger(table)


def cloud_ledger():
    setting = os.environ.get("DUALPATH_LEDGER", "")
    if not setting:
        return None
    backend, _, table = setting.partition(":")
    if backend != "dynamodb" or not table.strip():
        raise ValueError("Set DUALPATH_LEDGER=dynamodb:<table-name>")
    return _dynamodb_ledger(table.strip())


@contextmanager
def _locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def spent_usd() -> float:
    """Sum of actual cost, or the estimate for calls that never reported usage."""
    if not LEDGER.exists():
        return 0.0
    total = 0.0
    for line in LEDGER.read_text().splitlines():
        r = json.loads(line)
        total += r["cost_usd"] if r.get("cost_usd") else r.get("est_cost_usd", 0.0)
    return total


@lru_cache(maxsize=1)
def _pricing() -> dict:
    path = ROOT / "benchmarks" / "pricing.yaml"
    try:
        return yaml.safe_load(path.read_text())
    except FileNotFoundError as exc:
        raise BudgetExceeded(f"No verified AWS prices. Pricing file is missing: {path}") from exc


def bedrock_price(model_id: str) -> dict:
    base = model_id.split(".", 1)[1] if model_id.startswith(("us.", "global.", "eu.", "apac.")) else model_id
    p = _pricing()["bedrock"].get(base)
    if not p or p["input"] is None or p["output"] is None:
        raise BudgetExceeded(f"no verified price for {model_id}; add it to benchmarks/pricing.yaml first")
    return p


def bedrock_cost(model_id: str, input_tokens: int, output_tokens: int) -> float:
    p = bedrock_price(model_id)
    return (input_tokens * p["input"] + output_tokens * p["output"]) / 1e6


def textract_cost(pages: int, features: list[str] | None) -> float:
    # ponytail: additive per-feature sum; overestimates bundled combos (e.g. FORMS+QUERIES), which is the safe side
    pricing = _pricing()["textract"]
    if not features:
        return pages * pricing["DetectDocumentText"]
    return pages * sum(pricing[f] for f in features)


def cached_call(
    stage: str,
    provider: str,
    model: str,
    request: dict,
    est_cost_usd: float,
    call: Callable[[], tuple[Any, dict]],
    *,
    bypass_cache: bool = False,
    params: dict | None = None,
    prompt_sha: str | None = None,
) -> tuple[Any, CallRecord]:
    """Run `call` once per distinct request. `call` returns (response_json, usage) where usage may hold
    input_tokens, output_tokens, reasoning_tokens, pages, cost_usd, stop_reason, retries.
    The selected ledger reserves the estimate before a paid call."""
    key = request_key({"provider": provider, "model": model, "request": request})
    path = CACHE_DIR / provider / f"{key}.json"
    rec = CallRecord(stage=stage, provider=provider, model=model, request_sha=key,
                     params=params or {}, prompt_sha=prompt_sha,
                     started_at=datetime.now(timezone.utc).isoformat(), est_cost_usd=est_cost_usd)
    cloud = cloud_ledger()
    job = _job_spend.get()
    cloud_item = cloud.call_item(rec, job.case_id if job else None) if cloud else None
    if path.exists() and not bypass_cache:
        hit = json.loads(path.read_text())
        rec.cache_hit = True
        for k, v in hit["usage"].items():
            if k != "cost_usd" and hasattr(rec, k):
                setattr(rec, k, v)
        rec.latency_ms = hit["usage"].get("latency_ms", 0.0)
        if cloud:
            cloud.record_free(cloud_item, cache_hit=True)
        return hit["response"], rec

    if est_cost_usd > 0:
        if cloud:
            cloud.reserve(cloud_item, BUDGET_USD)
        else:
            with _locked(LEDGER):
                if spent_usd() + est_cost_usd > BUDGET_USD:
                    raise BudgetExceeded(f"{stage}: ${spent_usd():.4f} spent + ${est_cost_usd:.4f} > ${BUDGET_USD}")
                _append(rec)  # reservation at the estimate
    elif cloud:
        cloud.record_free(cloud_item, cache_hit=False)
    if job:
        job.call_count += 1
        job.cost_usd += est_cost_usd
    t0 = time.perf_counter()
    try:
        response, usage = call()
    except Exception as e:
        rec.error = f"{type(e).__name__}: {e}"
        rec.latency_ms = (time.perf_counter() - t0) * 1000
        if est_cost_usd > 0 and cloud is None:
            _settle(rec)
        raise
    rec.latency_ms = (time.perf_counter() - t0) * 1000
    for k, v in usage.items():
        if hasattr(rec, k):
            setattr(rec, k, v)
    actual_cost = usage.get("cost_usd")
    if est_cost_usd > 0:
        if cloud:
            if actual_cost is not None:
                cloud.settle(cloud_item, actual_cost)
        else:
            _settle(rec)
    if job and actual_cost is not None:
        job.cost_usd += actual_cost - est_cost_usd
    entry = json.dumps({"response": response, "usage": {**usage, "latency_ms": rec.latency_ms}})
    if not path.exists():  # bypass samples never replace the cached one, so later cache hits stay stable
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(entry)
    raw = RESULTS_DIR / "raw" / provider / f"{key}-{rec.started_at.replace(':', '')}.json"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_text(entry)
    return response, rec


def _append(rec: CallRecord) -> None:
    with open(LEDGER, "a") as f:
        f.write(json.dumps(asdict(rec)) + "\n")


def _settle(rec: CallRecord) -> None:
    """Replace the reservation line for this request with the final record."""
    with _locked(LEDGER):
        lines = LEDGER.read_text().splitlines()
        for i in range(len(lines) - 1, -1, -1):
            r = json.loads(lines[i])
            if r["request_sha"] == rec.request_sha and r["started_at"] == rec.started_at:
                lines[i] = json.dumps(asdict(rec))
                break
        LEDGER.write_text("\n".join(lines) + "\n")
