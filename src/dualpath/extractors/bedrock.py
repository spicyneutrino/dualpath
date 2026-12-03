"""Bedrock Converse plumbing: model aliases, per-family request adapters, cost estimate, throttle retries,
and tolerant JSON extraction. Claude 4.x is verified live; Claude 5.5 and GPT-6 Luna paths are written from
docs/aws-capabilities.md only (still denied for this account)."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from PIL import Image

from ..runtime import CallRecord, bedrock_cost, cached_call

MAX_RETRIES = 2
THROTTLE_CODES = {"ThrottlingException", "TooManyRequestsException"}
MAX_IMAGES = 20  # Converse Message doc, all models
MAX_IMAGE_BYTES = 3_750_000
MAX_IMAGE_PX = 8000
MAX_PAYLOAD_BYTES = 25_000_000  # Nova v1 total payload
REASONING = {None, "low", "medium", "high", "xhigh", "max"}


@dataclass(frozen=True)
class Model:
    alias: str
    model_id: str  # base model id or inference-profile id passed to Converse
    pricing_key: str  # key in benchmarks/pricing.yaml
    family: str  # nova | anthropic | openai
    verified: bool  # invoked successfully from this account
    max_output: int
    px_per_token: int  # image tokens ~= w*h / px_per_token (Nova: from the v1 image doc table; others: brief default)


MODELS = {
    m.alias: m
    for m in [
        Model("nova-lite", "amazon.nova-lite-v1:0", "amazon.nova-lite-v1:0", "nova", True, 10_000, 500),
        Model("nova-lite-us", "us.amazon.nova-lite-v1:0", "amazon.nova-lite-v1:0", "nova", True, 10_000, 500),
        Model("claude-haiku-5.5", "us.anthropic.claude-haiku-5-5", "anthropic.claude-haiku-5-5", "anthropic", False, 128_000, 750),
        Model("claude-sonnet-5.5", "us.anthropic.claude-sonnet-5-5", "anthropic.claude-sonnet-5-5", "anthropic", False, 128_000, 750),
        Model("claude-opus-5.5", "us.anthropic.claude-opus-5-5", "anthropic.claude-opus-5-5", "anthropic", False, 128_000, 750),
        Model("gpt-6-luna", "us.openai.gpt-6-luna", "openai.gpt-6-luna", "openai", False, 128_000, 750),
        # Claude 4.x: allowed by the Hub boundary since 2026-11-24 (v12), verified by one Converse call each that day.
        # us. profile only: no in-region on-demand in us-east-1.
        Model("claude-haiku-4.5", "us.anthropic.claude-haiku-4-5-20251001-v1:0", "anthropic.claude-haiku-4-5-20251001-v1:0", "anthropic", True, 64_000, 750),
        Model("claude-sonnet-4.5", "us.anthropic.claude-sonnet-4-5-20250929-v1:0", "anthropic.claude-sonnet-4-5-20250929-v1:0", "anthropic", True, 64_000, 750),
        Model("claude-opus-4.5", "us.anthropic.claude-opus-4-5-20251101-v1:0", "anthropic.claude-opus-4-5-20251101-v1:0", "anthropic", True, 64_000, 750),
        Model("claude-sonnet-4.6", "us.anthropic.claude-sonnet-4-6", "anthropic.claude-sonnet-4-6", "anthropic", True, 64_000, 750),
        Model("claude-opus-4.6", "us.anthropic.claude-opus-4-6-v1", "anthropic.claude-opus-4-6-v1", "anthropic", True, 128_000, 750),
    ]
}
_FAMILY_BY_VENDOR = {"amazon": "nova", "anthropic": "anthropic", "openai": "openai"}


def resolve_model(name: str) -> Model:
    """An alias from MODELS, or a raw model/profile id whose vendor prefix tells the family."""
    if name in MODELS:
        return MODELS[name]
    base = re.sub(r"^(us|global|eu|apac)\.", "", name)
    vendor = base.split(".", 1)[0]
    if "." in name and vendor in _FAMILY_BY_VENDOR:
        return Model(name, name, base, _FAMILY_BY_VENDOR[vendor], False, 10_000 if vendor == "amazon" else 128_000, 750)
    raise ValueError(f"unknown model {name!r}; aliases: {sorted(MODELS)}")


def check_reasoning(reasoning: str | None) -> None:
    if reasoning not in REASONING:
        raise ValueError(f"reasoning must be one of {sorted(r for r in REASONING if r)} or null, got {reasoning!r}")


def _anthropic_thinking(m: Model, reasoning: str | None) -> tuple[dict, bool]:
    """(additionalModelRequestFields, thinking_active). 4.x per the amazon-bedrock skill's model-migration reference;
    5.5 per docs/aws-capabilities.md (unverified: no access yet)."""
    if "-4-5" in m.model_id:
        if reasoning:  # 4.5 wants budget_tokens thinking and Sonnet/Haiku 4.5 reject effort; not needed yet
            raise ValueError("reasoning is not wired for Claude 4.5; use claude-sonnet-4.6 or claude-opus-4.6")
        return {}, False
    if "-4-6" in m.model_id:
        return ({"thinking": {"type": "adaptive"}, "output_config": {"effort": reasoning}}, True) if reasoning else ({}, False)
    if reasoning:
        return {"thinking": {"type": "adaptive"}, "output_config": {"effort": reasoning}}, True
    if "haiku" in m.model_id:
        return {"thinking": {"type": "disabled"}}, False
    if "sonnet" in m.model_id:
        return {"thinking": {"type": "between_tools"}}, True  # "disabled" is a 400 on Sonnet
    return {}, True  # Opus: thinking cannot be turned off


def build_request(m: Model, system: str, content: list[dict], *, max_tokens: int, temperature: float | None,
                  top_p: float | None = None, reasoning: str | None = None, tool: dict | None = None) -> dict:
    """Converse kwargs for one user turn. `tool` is a JSON schema; the model is forced to call it when allowed."""
    check_reasoning(reasoning)
    if max_tokens > m.max_output:
        raise ValueError(f"max_tokens {max_tokens} exceeds {m.alias} output limit {m.max_output}")
    inf: dict[str, Any] = {"maxTokens": max_tokens}
    extra: dict[str, Any] = {}
    forced = True
    if m.family == "nova":
        # Nova v1 has no reasoning control; `reasoning` is ignored for it.
        if temperature is not None:
            inf["temperature"] = temperature
        if top_p is not None:
            inf["topP"] = top_p
    elif m.family == "anthropic":
        extra, thinking = _anthropic_thinking(m, reasoning)
        if temperature is not None and not thinking:
            inf["temperature"] = temperature
        forced = not thinking  # forced tool_choice is not combined with thinking
    else:
        extra = {"reasoning": {"effort": reasoning or "none"}}  # [I] Converse form not documented
        if temperature is not None and not reasoning:
            inf["temperature"] = temperature
    req: dict[str, Any] = {"modelId": m.model_id, "system": [{"text": system}],
                           "messages": [{"role": "user", "content": content}], "inferenceConfig": inf}
    if extra:
        req["additionalModelRequestFields"] = extra
    if tool is not None:
        req["toolConfig"] = {
            "tools": [{"toolSpec": {"name": "record", "description": "Return the extraction result.",
                                    "inputSchema": {"json": tool}}}],
            "toolChoice": {"tool": {"name": "record"}} if forced else {"auto": {}},
        }
    return req


def image_block(jpeg: bytes) -> dict:
    return {"image": {"format": "jpeg", "source": {"bytes": jpeg}}}


def pdf_block(jpegs: list[bytes]) -> dict:
    """In-memory image-only PDF (grayscale JPEG pages) as a Converse document block."""
    ims = [Image.open(io.BytesIO(j)) for j in jpegs]
    buf = io.BytesIO()
    ims[0].save(buf, "PDF", save_all=True, append_images=ims[1:])
    return {"document": {"format": "pdf", "name": "pages", "source": {"bytes": buf.getvalue()}}}


def check_images(m: Model, jpegs: list[bytes]) -> list[tuple[int, int]]:
    """Enforce documented Converse image limits; returns (w, h) per image."""
    if len(jpegs) > MAX_IMAGES:
        raise ValueError(f"{len(jpegs)} images exceeds the {MAX_IMAGES}-image Converse limit")
    sizes = []
    for j in jpegs:
        if len(j) > MAX_IMAGE_BYTES:
            raise ValueError(f"image of {len(j)} bytes exceeds {MAX_IMAGE_BYTES}; lower max_side")
        w, h = Image.open(io.BytesIO(j)).size
        if max(w, h) > MAX_IMAGE_PX:
            raise ValueError(f"image {w}x{h} exceeds {MAX_IMAGE_PX}px per side; lower max_side")
        sizes.append((w, h))
    if m.family == "nova" and sum(len(j) for j in jpegs) > MAX_PAYLOAD_BYTES:
        raise ValueError("images exceed the 25 MB Nova payload limit")
    return sizes


def estimate_input_tokens(m: Model, chars: int, image_sizes: list[tuple[int, int]]) -> int:
    return math.ceil(chars / 3 + sum(w * h / m.px_per_token for w, h in image_sizes))


def estimate_cost(m: Model, chars: int, image_sizes: list[tuple[int, int]], max_tokens: int) -> float:
    """Upper bound: every output token the call may emit is billed (reasoning shares maxTokens)."""
    return bedrock_cost(m.pricing_key, estimate_input_tokens(m, chars, image_sizes), max_tokens)


def request_chars(req: dict) -> int:
    n = sum(len(s["text"]) for s in req["system"])
    for msg in req["messages"]:
        n += sum(len(b["text"]) for b in msg["content"] if "text" in b)
    return n + len(json.dumps(req.get("toolConfig", {})))


def cache_view(req: dict) -> dict:
    """JSON-safe copy of a request for the cache key: binary blocks become their digest."""
    def clean(o: Any) -> Any:
        if isinstance(o, bytes):
            return {"sha256": hashlib.sha256(o).hexdigest(), "bytes": len(o)}
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, list):
            return [clean(v) for v in o]
        return o
    return clean(req)


_client = None
_client_lock = threading.Lock()
_sleep = time.sleep


def get_client():
    global _client
    with _client_lock:
        if _client is None:
            region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
            # botocore retries off: only our own bounded throttle retry may re-send a paid call
            _client = boto3.client("bedrock-runtime", region_name=region,
                                   config=Config(retries={"total_max_attempts": 1}, read_timeout=300))
        return _client


def set_client(client) -> None:
    global _client
    _client = client


def _digest(resp: dict) -> dict:
    blocks = resp.get("output", {}).get("message", {}).get("content", [])
    text = "".join(b["text"] for b in blocks if "text" in b)
    tool = next((b["toolUse"]["input"] for b in blocks if "toolUse" in b), None)
    return {"text": text, "tool_input": tool, "stop_reason": resp.get("stopReason")}


def converse(stage: str, m: Model, req: dict, *, est_cost_usd: float, bypass_cache: bool,
             params: dict, prompt_sha: str) -> tuple[dict, CallRecord]:
    """One Converse call through cached_call. Returns ({text, tool_input, stop_reason}, CallRecord)."""

    def call() -> tuple[dict, dict]:
        retries = 0
        while True:
            try:
                resp = get_client().converse(**req)
                break
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") in THROTTLE_CODES and retries < MAX_RETRIES:
                    _sleep(2 ** retries)
                    retries += 1
                    continue
                raise
        u = resp.get("usage", {})
        inp, out = u.get("inputTokens", 0), u.get("outputTokens", 0)
        usage = {"input_tokens": inp, "output_tokens": out, "stop_reason": resp.get("stopReason"),
                 "retries": retries, "cost_usd": bedrock_cost(m.pricing_key, inp, out)}
        if "reasoningTokens" in u:
            usage["reasoning_tokens"] = u["reasoningTokens"]
        return _digest(resp), usage

    return cached_call(stage, "bedrock", m.model_id, cache_view(req), est_cost_usd, call,
                       bypass_cache=bypass_cache, params=params, prompt_sha=prompt_sha)


def parse_json_object(text: str) -> tuple[dict | None, str | None]:
    """First balanced JSON object in `text`, tolerating code fences, surrounding prose and trailing commas.
    Truncated or otherwise broken output is an error, not repaired."""
    start = text.find("{")
    if start < 0:
        return None, "no JSON object in output"
    depth, in_str, esc = 0, False, False
    end = -1
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end < 0:
        return None, "unterminated JSON object"
    body = text[start:end + 1]
    for candidate in (body, re.sub(r",\s*([}\]])", r"\1", body)):
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError as e:
            err = f"invalid JSON: {e.msg} at char {e.pos}"
            continue
        return (obj, None) if isinstance(obj, dict) else (None, "JSON value is not an object")
    return None, err
