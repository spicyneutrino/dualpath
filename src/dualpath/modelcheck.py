"""Repeatable access check for the approved but blocked models (Claude 5.5 x3, GPT-6 Luna).

`dualpath model-check` runs read-only checks first (availability and entitlement, system inference profile, IAM
simulation with the permissions boundary, Bedrock token quotas). Only a model with no visible blocker gets one live
Converse call: synthetic text, tiny output cap, cache bypassed so a cached answer can never claim current access.
A model whose last live call was denied is not called again until its read-only signature changes.
Every check appends one line per model to `<results>/model_access_log.jsonl`. Nothing here changes AWS state.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from botocore.exceptions import ClientError

from . import runtime
from .extractors import bedrock as bk

TARGETS = ("claude-haiku-5.5", "claude-sonnet-5.5", "claude-opus-5.5", "gpt-6-luna")
QUOTA_FRAGMENTS = {  # lowercase fragments of the Service Quotas names for each model
    "claude-haiku-5.5": "haiku 5.5", "claude-sonnet-5.5": "sonnet 5.5",
    "claude-opus-5.5": "opus 5.5", "gpt-6-luna": "gpt-6 luna",
}
REQUIRED_PROFILE = "dualpath"
RUN_COST_CAP_USD = 0.02  # estimated, all live calls in one check
PROBE_MAX_TOKENS = 64
PROBE_SYSTEM = "Reply with one short JSON object and nothing else."
PROBE_PROMPT = 'Normalize this invented sentence to JSON with keys name and gpa: "Pat Examplar, GPA three point seven".'
LOG_NAME = "model_access_log.jsonl"


@dataclass
class Clients:
    bedrock: Any  # control plane
    iam: Any
    quotas: Any  # service-quotas
    sts: Any
    region: str
    converse: Callable[..., tuple[dict, Any]] = bk.converse  # replaced in tests


def make_clients() -> Clients:
    import boto3
    profile = os.environ.get("AWS_PROFILE")
    if profile != REQUIRED_PROFILE:
        raise SystemExit(f"AWS_PROFILE must be {REQUIRED_PROFILE!r} (got {profile!r}); only the project profile is allowed")
    region = os.environ.get("AWS_REGION") or "us-east-1"
    s = boto3.Session(profile_name=profile, region_name=region)
    return Clients(s.client("bedrock"), s.client("iam"), s.client("service-quotas"), s.client("sts"), region)


def _err(e: ClientError) -> str:
    err = e.response.get("Error", {})
    return f"{err.get('Code', 'ClientError')}: {err.get('Message', '')}"


def _role_arn(c: Clients) -> tuple[str, str]:
    ident = c.sts.get_caller_identity()
    account = ident["Account"]
    arn = ident["Arn"]
    if ":assumed-role/" in arn:
        role_name = arn.split(":assumed-role/")[1].split("/")[0]
        return c.iam.get_role(RoleName=role_name)["Role"]["Arn"], account
    return arn, account


def iam_decisions(c: Clients, role_arn: str, account: str, m: bk.Model) -> dict[str, str]:
    """Simulated decision for bedrock:InvokeModel on the system profile and on the base foundation model."""
    base = m.pricing_key
    arns = {"profile": f"arn:aws:bedrock:{c.region}:{account}:inference-profile/{m.model_id}",
            "foundation_model": f"arn:aws:bedrock:{c.region}::foundation-model/{base}"}
    out = {}
    for label, arn in arns.items():
        r = c.iam.simulate_principal_policy(PolicySourceArn=role_arn, ActionNames=["bedrock:InvokeModel"],
                                            ResourceArns=[arn])
        out[label] = r["EvaluationResults"][0]["EvalDecision"]
    return out


def _all_bedrock_quotas(c: Clients) -> list[dict]:
    found = []
    pages = c.quotas.get_paginator("list_service_quotas").paginate(ServiceCode="bedrock")
    for page in pages:
        for q in page["Quotas"]:
            found.append({"code": q["QuotaCode"], "name": q["QuotaName"], "value": q["Value"]})
    return found


def filter_token_quotas(quotas: list[dict], fragment: str) -> list[dict]:
    return [q for q in quotas if fragment in q["name"].lower() and "token" in q["name"].lower()
            and "bedrock-mantle" not in q["name"].lower()]


def token_quotas(c: Clients, fragment: str) -> list[dict]:
    return filter_token_quotas(_all_bedrock_quotas(c), fragment)


def read_only_checks(c: Clients, alias: str, role_arn: str, account: str, all_quotas: dict[str, list[dict]]) -> dict:
    m = bk.MODELS[alias]
    res: dict[str, Any] = {"profile_id": m.model_id, "base_id": m.pricing_key, "errors": []}
    try:
        av = c.bedrock.get_foundation_model_availability(modelId=m.pricing_key)
        res["availability"] = {k: av.get(k) for k in ("agreementAvailability", "authorizationStatus",
                                                       "entitlementAvailability", "regionAvailability")}
        for k, v in list(res["availability"].items()):  # the API nests status under a "status" key in places
            if isinstance(v, dict):
                res["availability"][k] = v.get("status") or v.get("availability") or json.dumps(v, sort_keys=True)
    except ClientError as e:
        res["errors"].append(f"availability: {_err(e)}")
    try:
        profiles = {p["inferenceProfileId"] for p in c.bedrock.list_inference_profiles(typeEquals="SYSTEM_DEFINED",
                                                                                         maxResults=1000)["inferenceProfileSummaries"]}
        res["profile_listed"] = m.model_id in profiles
    except ClientError as e:
        res["errors"].append(f"profiles: {_err(e)}")
    try:
        res["iam"] = iam_decisions(c, role_arn, account, m)
    except ClientError as e:
        res["errors"].append(f"iam: {_err(e)}")
    res["quotas"] = all_quotas.get(alias, [])
    return res


def blockers(r: dict) -> list[str]:
    out = [f"check failed: {e}" for e in r["errors"]]
    av = r.get("availability")
    if av is not None:
        for key, want in (("agreementAvailability", "AVAILABLE"), ("authorizationStatus", "AUTHORIZED"),
                          ("entitlementAvailability", "AVAILABLE")):
            if av.get(key) != want:
                out.append(f"{key}={av.get(key)}")
    if r.get("profile_listed") is False:
        out.append("system inference profile not listed")
    for label, d in (r.get("iam") or {}).items():
        if d != "allowed":
            out.append(f"IAM {label}: {d}")
    if not r["quotas"]:
        out.append("no token quota found (name match failed)")
    for q in r["quotas"]:
        if q["value"] <= 0:
            out.append(f"quota {q['code']} = {q['value']:g} ({q['name']})")
    return out


def signature(r: dict) -> str:
    keep = {k: r.get(k) for k in ("availability", "profile_listed", "iam", "quotas", "errors")}
    return hashlib.sha256(json.dumps(keep, sort_keys=True).encode()).hexdigest()[:16]


def read_log(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []


def classify_error(e: ClientError) -> str:
    code = e.response.get("Error", {}).get("Code", "")
    if code in ("AccessDeniedException", "UnrecognizedClientException", "ExpiredTokenException"):
        return "denied"
    if code in ("ValidationException",):
        return "request_rejected"  # reachable, but the adapter's request shape needs work
    if code in ("ThrottlingException", "ServiceQuotaExceededException", "TooManyRequestsException"):
        return "throttled"
    return "error"


def live_probe(c: Clients, alias: str, stamp: str) -> dict:
    m = bk.MODELS[alias]
    req = bk.build_request(m, PROBE_SYSTEM, [{"text": PROBE_PROMPT}], max_tokens=PROBE_MAX_TOKENS, temperature=0)
    est = bk.estimate_cost(m, bk.request_chars(req), [], PROBE_MAX_TOKENS)
    out: dict[str, Any] = {"attempted": True, "est_cost_usd": round(est, 6)}
    try:
        digest, rec = c.converse(f"model_access_check_{stamp}", m, req, est_cost_usd=est, bypass_cache=True,
                                 params={"max_tokens": PROBE_MAX_TOKENS}, prompt_sha=hashlib.sha256(PROBE_PROMPT.encode()).hexdigest())
    except ClientError as e:
        return {**out, "status": classify_error(e), "error": _err(e), "cost_usd": 0.0}
    except Exception as e:  # budget or local failure: no call was billed
        return {**out, "status": "error", "error": f"{type(e).__name__}: {e}", "cost_usd": 0.0}
    obj, perr = bk.parse_json_object(digest["text"])
    return {**out, "status": "accessible", "error": None, "cost_usd": rec.cost_usd, "input_tokens": rec.input_tokens,
            "output_tokens": rec.output_tokens, "stop_reason": digest["stop_reason"], "json_valid": perr is None,
            "latency_ms": round(rec.latency_ms)}


def run_check(c: Clients, models: tuple[str, ...] = TARGETS, probe: bool = True, log_path: Path | None = None) -> list[dict]:
    log_path = log_path or runtime.RESULTS_DIR / LOG_NAME
    history = read_log(log_path)
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%d")
    role_arn, account = _role_arn(c)
    all_quotas: dict[str, Any] = {}
    try:
        raw_quotas = _all_bedrock_quotas(c)
        for alias in models:
            all_quotas[alias] = filter_token_quotas(raw_quotas, QUOTA_FRAGMENTS[alias])
    except ClientError as e:
        err = _err(e)
        for alias in models:
            all_quotas[alias] = []
            all_quotas.setdefault("_errors", {})[alias] = err
    rows, spent_est = [], 0.0
    for alias in models:
        r = read_only_checks(c, alias, role_arn, account, all_quotas)
        if alias in all_quotas.get("_errors", {}):
            r["errors"].append(f"quotas: {all_quotas['_errors'][alias]}")
        b, sig = blockers(r), signature(r)
        prior = [h for h in history if h["model"] == alias]
        prev_live = next((h["live"] for h in reversed(prior) if h["live"].get("attempted")), None)
        prev_status = prior[-1]["status"] if prior else None
        live: dict[str, Any] = {"attempted": False}
        if b:
            status = "blocked_read_only"
        elif not probe:
            status = "candidate_not_probed"
        elif prev_live and prev_live["status"] == "denied" and any(h["signature"] == sig for h in prior):
            status = "candidate_probe_withheld"  # same read-only picture as a call that was already denied
            live = {"attempted": False, "note": "last live call denied and read-only checks are unchanged"}
        else:
            m = bk.MODELS[alias]
            est = bk.estimate_cost(m, len(PROBE_SYSTEM) + len(PROBE_PROMPT), [], PROBE_MAX_TOKENS)
            if spent_est + est > RUN_COST_CAP_USD:
                status, live = "candidate_probe_withheld", {"attempted": False, "note": "per-check cost cap"}
            else:
                live = live_probe(c, alias, stamp)
                spent_est += live["est_cost_usd"]
                status = live["status"]
        row = {"checked_at": now.isoformat(timespec="seconds"), "model": alias, "profile_id": r["profile_id"],
               "base_id": r["base_id"], "status": status, "previous_status": prev_status, "blockers": b,
               "read_only": {k: r.get(k) for k in ("availability", "profile_listed", "iam", "quotas", "errors")},
               "signature": sig, "live": live}
        rows.append(row)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    return rows


def render(rows: list[dict]) -> str:
    lines = [f"Model access check {rows[0]['checked_at']} (UTC)", ""]
    for r in rows:
        live = r["live"]
        cost = f" cost ${live['cost_usd']:.6f}" if live.get("attempted") else ""
        lines.append(f"- {r['model']} [{r['profile_id']}]: {r['status'].upper()}{cost}"
                     + (f" (was {r['previous_status']})" if r["previous_status"] and r["previous_status"] != r["status"] else ""))
        for b in r["blockers"]:
            lines.append(f"    blocker: {b}")
        if live.get("error"):
            lines.append(f"    live error: {live['error']}")
        if live.get("note"):
            lines.append(f"    note: {live['note']}")
    up = [r for r in rows if r["status"] == "accessible"]
    lines.append("")
    if up:
        names = ", ".join(r["model"] for r in up)
        lines.append(f"NEWLY ACCESSIBLE: {names}. Proposed next step (not started): one paired run against nova-lite on the "
                     "12 pilot documents, using the same configs and scoring, after a cost estimate and your approval.")
    else:
        lines.append("No blocked model is accessible. Nothing further to run.")
    return "\n".join(lines)
