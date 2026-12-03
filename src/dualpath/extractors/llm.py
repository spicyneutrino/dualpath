"""LLM pipeline steps on Amazon Bedrock: llm_extract, llm_reconcile, llm_verify, vote, escalate.

Bad model output never raises: a failed call yields an empty record (or no verdicts) plus notes
(schema_valid, json_valid, truncated, parse_errors) so the run is scored as a failure."""

from __future__ import annotations

import hashlib
import io
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from pydantic import ValidationError

from ..documents import Page
from .. import runtime
from ..pipeline import Context, PageText, StepResult, step
from ..runtime import CallRecord
from ..schema import DocumentRecord, Reading, RecordSpec, flatten
from . import bedrock as bk
from . import merge as mg

PROMPTS = Path(__file__).resolve().parents[1] / "prompts"
WORKERS = 3
STATUSES = ["present", "blank", "redacted", "illegible", "not_applicable"]
WRAPPER_KEYS = ("record", "extraction", "result", "data")


def _prompt(*names: str) -> tuple[dict[str, str], str]:
    raws = {n: (PROMPTS / f"{n}.md").read_text().strip() for n in names}
    return raws, hashlib.sha256("\n\n".join(raws.values()).encode()).hexdigest()


def _pmap(fn: Callable, items: list) -> list:
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(WORKERS, len(items))) as ex:
        return list(ex.map(fn, items))


# ---------------------------------------------------------------- JSON schemas for output_mode: tool

READING_SCHEMA = {"type": "object", "properties": {
    "value": {"type": "string"}, "status": {"type": "string", "enum": STATUSES}, "page": {"type": "integer"},
    "evidence": {"type": "string"}, "needs_review": {"type": "boolean"},
    "alternatives": {"type": "array", "items": {"type": "string"}}}, "required": ["status"]}


def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props}


def extract_schema(spec: RecordSpec, paths: list[str], terms: bool, tests: bool) -> dict:
    props: dict[str, Any] = {}
    if paths:
        props["fields"] = _obj({p: READING_SCHEMA for p in paths})
    if terms:
        row = _obj({"name": READING_SCHEMA, "marks": {"type": "object", "additionalProperties": READING_SCHEMA},
                    "final": READING_SCHEMA, "credit": READING_SCHEMA, "quality_points": READING_SCHEMA})
        term = _obj({**{c: READING_SCHEMA for c in ("label", "school_year", "grade_level", "credits_total",
                                                    "quality_points_total", "gpa")},
                     "courses": {"type": "array", "items": row}})
        props["terms"] = {"type": "array", "items": term}
    if tests:
        keys = [c.name for c in spec.test_scores]
        props["tests"] = {"type": "array", "items": _obj({
            "test": READING_SCHEMA, "date": READING_SCHEMA, "location": READING_SCHEMA,
            "scores": _obj({k: READING_SCHEMA for k in keys})})}
    return _obj(props)


def reconcile_schema(paths: list[str]) -> dict:
    return {**_obj({"resolved": _obj({p: READING_SCHEMA for p in paths})}), "required": ["resolved"]}


def verify_schema(paths: list[str]) -> dict:
    v = {**_obj({"verdict": {"type": "string", "enum": ["ok", "wrong", "unreadable"]},
                 "value": {"type": "string"}, "status": {"type": "string", "enum": STATUSES}}), "required": ["verdict"]}
    return {**_obj({"verdicts": {**_obj({p: v for p in paths}), "required": paths}}), "required": ["verdicts"]}


# ---------------------------------------------------------------- shared call plumbing

@dataclass
class Answer:
    obj: dict | None
    rec: CallRecord
    errors: list[str] = field(default_factory=list)
    json_valid: bool = True
    truncated: bool = False
    schema_valid: bool = True

    def note(self, **extra: Any) -> dict:
        r = self.rec
        return {**extra, "json_valid": self.json_valid, "schema_valid": self.schema_valid,
                "truncated": self.truncated, "stop_reason": r.stop_reason, "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens, "reasoning_tokens": r.reasoning_tokens,
                "latency_ms": round(r.latency_ms), "cache_hit": r.cache_hit, "cost_usd": r.cost_usd,
                "est_cost_usd": round(r.est_cost_usd, 6), "errors": self.errors}


@dataclass
class Opts:
    model: bk.Model
    max_tokens: int
    temperature: float | None
    top_p: float | None
    reasoning: str | None
    output_mode: str
    images: Any  # True | False | "pdf"
    max_side: int
    rotate: dict[int, int]
    crop: dict[int, list[float]]  # page -> [x0, y0, x1, y1] as fractions of the rotated page
    tiles: dict[int, list[int]]  # page -> [cols, rows]: send overlapping tiles instead of the whole page

    @classmethod
    def of(cls, cfg: dict, default_max_tokens: int) -> Opts:
        m = bk.resolve_model(cfg["model"])
        mode = cfg.get("output_mode", "json")
        if mode not in ("json", "tool"):
            raise ValueError(f"output_mode must be json or tool, got {mode!r}")
        images = cfg.get("images", True)
        if images == "pdf" and m.family != "nova":
            raise ValueError("images: pdf (Converse document block) is only enabled for the Nova family")
        bk.check_reasoning(cfg.get("reasoning"))
        return cls(m, int(cfg.get("max_tokens", min(default_max_tokens, m.max_output))), cfg.get("temperature", 0.0),
                   cfg.get("top_p"), cfg.get("reasoning"), mode, images,
                   min(int(cfg.get("max_side", 2000)), bk.MAX_IMAGE_PX),
                   {int(k): int(v) for k, v in (cfg.get("rotate") or {}).items()},
                   {int(k): [float(x) for x in v] for k, v in (cfg.get("crop") or {}).items()},
                   {int(k): [int(x) for x in v] for k, v in (cfg.get("tiles") or {}).items()})


TILE_OVERLAP = 0.1


def _boxes(o: Opts, n: int) -> list[list[float] | None]:
    if n in o.tiles:
        cols, rows = o.tiles[n]
        half = TILE_OVERLAP / 2
        return [[max(0.0, c / cols - half), max(0.0, r / rows - half),
                 min(1.0, (c + 1) / cols + half), min(1.0, (r + 1) / rows + half)]
                for r in range(rows) for c in range(cols)]
    return [o.crop.get(n)]


def _jpeg(page: Page, o: Opts, box: list[float] | None) -> bytes:
    rot = o.rotate.get(page.number, 0)
    if not box:
        return page.jpeg(max_side=o.max_side, rotate=rot)
    im = page.image().convert("L")
    if rot:
        im = im.rotate(rot, expand=True)
    w, h = im.size
    im = im.crop((round(box[0] * w), round(box[1] * h), round(box[2] * w), round(box[3] * h)))
    im.thumbnail((o.max_side, o.max_side))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def _evidence(ctx: Context, o: Opts, pages: list[int], texts: dict[str, dict[int, str]]) -> tuple[list[dict], list[bytes]]:
    """Content blocks for the pages: JPEG images (cloud-gate checked first) and/or text from earlier steps."""
    blocks: list[dict] = []
    jpegs: list[bytes] = []
    if o.images:
        sel = [ctx.document.page(n) for n in pages]
        ctx.document.assert_cloud_ok(*sel, service="bedrock")
        parts = [(p.number, i, len(bs), _jpeg(p, o, b)) for p in sel for bs in [_boxes(o, p.number)]
                 for i, b in enumerate(bs, 1)]
        jpegs = [j for *_, j in parts]
        if o.images == "pdf":
            blocks += [{"text": f"The attached document holds pages {', '.join(map(str, pages))} in order."},
                       bk.pdf_block(jpegs)]
        else:
            for n, i, k, j in parts:
                label = f"Page {n}" if k == 1 else f"Page {n}, tile {i} of {k} (tiles overlap; report each item once)"
                blocks += [{"text": label}, bk.image_block(j)]
    for label, pm in texts.items():
        for n in pages:
            if n in pm:
                blocks.append({"text": f"Text of page {n} from {label}:\n{pm[n]}"})
    return blocks, jpegs


def _ask(ctx: Context, stage: str, o: Opts, system: str, sha: str, content: list[dict], jpegs: list[bytes],
         schema: dict, pages: list[int]) -> Answer:
    sizes = bk.check_images(o.model, jpegs)
    tool = schema if o.output_mode == "tool" else None
    req = bk.build_request(o.model, system, content, max_tokens=o.max_tokens, temperature=o.temperature,
                           top_p=o.top_p, reasoning=o.reasoning, tool=tool)
    est = bk.estimate_cost(o.model, bk.request_chars(req), sizes, o.max_tokens)
    params = {"alias": o.model.alias, "family": o.model.family, "verified": o.model.verified,
              "max_tokens": o.max_tokens, "temperature": o.temperature, "top_p": o.top_p,
              "reasoning": o.reasoning, "output_mode": o.output_mode, "images": o.images,
              "max_side": o.max_side, "rotate": o.rotate, "crop": o.crop, "tiles": o.tiles, "pages": pages}
    sha = hashlib.sha256(system.encode()).hexdigest()  # the rendered prompt, not the template files
    store = runtime.RESULTS_DIR / "prompts" / f"{sha}.txt"
    if not store.exists():
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(system)
    resp, rec = bk.converse(stage, o.model, req, est_cost_usd=est, bypass_cache=ctx.bypass_cache,
                            params=params, prompt_sha=sha)
    ans = Answer(None, rec, truncated=resp.get("stop_reason") == "max_tokens")
    ans.obj = resp.get("tool_input") if tool else None
    if ans.obj is None:
        ans.obj, err = bk.parse_json_object(resp.get("text", ""))
        if err:
            ans.errors.append(err + (" (output truncated at max_tokens)" if ans.truncated else ""))
    ans.json_valid = ans.obj is not None
    return ans


def _text_map(ctx: Context, step_id: str | None) -> dict[int, str]:
    if not step_id:
        return {}
    out = ctx.get(step_id).output
    if not (isinstance(out, list) and all(isinstance(p, PageText) for p in out)):
        raise ValueError(f"{step_id} is not a list[PageText]")
    return {p.page: _page_text(p) for p in out}


def _page_text(p: PageText) -> str:
    """Plain text plus any tables and key-value pairs the extractor found (Textract TABLES/FORMS)."""
    s = p.structured
    parts = [p.text] + [f"Table {i}:\n{t}" for i, t in enumerate(s.get("tables_md") or [], 1)]
    if s.get("kv"):
        parts.append("Key-value pairs:\n" + "\n".join(f"{x['key']}: {x['value']}" for x in s["kv"]))
    return "\n\n".join(parts)


def _agg(notes: list[dict], key: str = "batches") -> dict:
    return {"schema_valid": all(n["schema_valid"] for n in notes),
            "json_valid": all(n["json_valid"] for n in notes),
            "truncated": any(n["truncated"] for n in notes),
            "parse_errors": [f"{key[0]}{i}: {e}" for i, n in enumerate(notes) for e in n["errors"]],
            key: notes}


# ---------------------------------------------------------------- llm_extract

def _collapse_reading_list(items: list) -> Any:
    """When a model emits a list of candidate reading dicts for one field key, keep the first and preserve
    distinct competing values as `alternatives` with `needs_review=True`."""
    dicts = [x for x in items if isinstance(x, dict)]
    if not dicts:
        return items
    primary = dict(dicts[0])
    alts = list(primary.get("alternatives") or [])
    seen = [primary.get("value"), *alts]
    for extra in dicts[1:]:
        val = extra.get("value")
        if val is not None and val not in seen:
            alts.append(val)
            seen.append(val)
        for a in extra.get("alternatives") or []:
            if a not in seen:
                alts.append(a)
                seen.append(a)
    if alts:
        primary["alternatives"] = alts
        primary["needs_review"] = True
    return primary


def _unwrap(obj: dict) -> dict:
    for k in WRAPPER_KEYS:
        if len(obj) == 1 and isinstance(obj.get(k), dict):
            obj = obj[k]
            break
    if obj and not any(k in obj for k in ("fields", "terms", "tests")) and all("." in k for k in obj):
        obj = {"fields": obj}
    out = dict(obj)
    if isinstance(out.get("fields"), dict):
        fields = dict(out["fields"])
        for section in ("terms", "tests"):
            if section in fields and isinstance(fields[section], list) and section not in out:
                out[section] = fields.pop(section)
        for k, v in list(fields.items()):
            if isinstance(v, list):
                fields[k] = _collapse_reading_list(v)
            elif isinstance(v, (str, int, float)):
                fields[k] = {"value": v, "needs_review": True}
        out["fields"] = fields
    return out


def _stringify(o: Any) -> Any:
    """Models emit numbers and booleans for `value`; Reading wants text."""
    if isinstance(o, dict):
        return {k: _text(v) if k == "value" else [_text(a) for a in v] if k == "alternatives" and isinstance(v, list)
                else _stringify(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_stringify(v) for v in o]
    return o


def _text(v: Any) -> Any:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v) if isinstance(v, (int, float)) else v


_TEMPLATE_VALUE = re.compile(r"yyyy[-/]yyyy|mm[-/]dd[-/]yyyy|yyyy[-/]mm[-/]dd|<column header[^>]*>", re.I)


def _is_template(value: str | None) -> bool:
    return bool(value and _TEMPLATE_VALUE.fullmatch(value.strip()))


def _readings(rec: DocumentRecord) -> Iterator[Reading]:
    yield from rec.fields.values()
    for term in rec.terms:
        yield term.label
        yield term.school_year
        yield term.grade_level
        yield term.credits_total
        yield term.quality_points_total
        yield term.gpa
        for row in term.courses:
            yield row.name
            yield from row.marks.values()
            yield row.final
            yield row.credit
            yield row.quality_points
    for test in rec.tests:
        yield test.test
        yield test.date
        yield test.location
        yield from test.scores.values()


def parse_record(obj: dict | None, allowed: set[str] | None) -> tuple[DocumentRecord, list[str], list[str]]:
    """(record, errors, dropped paths). Invalid JSON or schema gives an empty record."""
    if obj is None:
        return DocumentRecord(), [], []
    body = {k: _stringify(v) for k, v in _unwrap(obj).items() if v is not None}
    for key in ("terms", "tests"):
        # Models sometimes answer an empty section with {} or a single block as one object.
        if isinstance(body.get(key), dict):
            body[key] = [body[key]] if body[key] else []
    pathless = 0
    if isinstance(body.get("fields"), list):
        # Models sometimes list readings instead of keying them by path. Keep the ones that name a path; the rest
        # cannot be placed, so drop them (noted) instead of rejecting the tests or terms on the same page.
        items = body["fields"]
        keyed = {i["path"]: {k: v for k, v in i.items() if k != "path"}
                 for i in items if isinstance(i, dict) and isinstance(i.get("path"), str)}
        if keyed or not items or body.get("terms") or body.get("tests"):
            pathless = len(items) - len(keyed)
            body["fields"] = keyed
        # else: nothing placeable at all; leave the list so validation fails visibly instead of returning nothing
    try:
        rec = DocumentRecord.model_validate(body)
    except ValidationError as e:
        first = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:3])
        return DocumentRecord(), [f"schema: {len(e.errors())} errors, e.g. {first}"], []
    for t in rec.tests:
        t.scores = {k.strip().lower(): v for k, v in t.scores.items()}
    for r in _readings(rec):
        if _is_template(r.value):
            r.status, r.value, r.needs_review = "blank", None, True
        r.alternatives = [a for a in r.alternatives if not _is_template(a)]
        if r.status in ("redacted", "not_applicable"):
            r.value = None
    for t in rec.terms:
        for row in t.courses:
            row.marks = {h: m for h, m in row.marks.items() if m.status != "blank" or m.needs_review}
    dropped = []
    if allowed is not None:
        dropped = [k for k in rec.fields if f"fields.{k}" not in allowed and k not in allowed]
        for k in dropped:
            del rec.fields[k]
    if pathless:
        dropped.append(f"fields[{pathless} reading{'s' if pathless > 1 else ''} without a path]")
    return rec, [], dropped


def fill_page(rec: DocumentRecord, page: int) -> None:
    for r in _readings(rec):
        if r.page is None and (r.status != "blank" or r.evidence):
            r.page = page


def _sections(spec: RecordSpec, scope: list[str] | None) -> tuple[list[str], str, str, bool, bool, list[str]]:
    """(template names, system prompt, sha, terms?, tests?, field paths) for what the pages may contain."""
    tokens = set(scope) if scope else None
    fields = [f for f in spec.fields if tokens is None or f.path.split(".")[0] in tokens]
    terms = tokens is None or "terms" in tokens
    tests = tokens is None or "tests" in tokens
    names = ["extract"] + (["extract_fields"] if fields else []) + (["extract_terms"] if terms else []) \
        + (["extract_tests"] if tests else [])
    raws, sha = _prompt(*names)
    lines = [f"- {f.path}" + (f" ({f.type})" if f.type != "text" else "") + (f": {f.description}" if f.description else "")
             for f in fields]
    score_keys = ", ".join(c.name + (f" ({c.description})" if c.description else "") for c in spec.test_scores)
    fill = {"{{FIELD_LIST}}": "\n".join(lines),
            "{{COURSE_COLUMNS}}": ", ".join(c.name for c in spec.course_columns),
            "{{SCORE_KEYS}}": score_keys}
    parts = []
    for n in names[1:]:
        text = raws[n]
        for k, v in fill.items():
            text = text.replace(k, v)
        parts.append(text)
    return names, raws["extract"].replace("{{SECTIONS}}", "\n\n".join(parts)), sha, terms, tests, [f.path for f in fields]


def _extract_group(ctx: Context, o: Opts, pages: list[int], scope: list[str] | None,
                   texts: dict[str, dict[int, str]]) -> tuple[DocumentRecord, dict, CallRecord]:
    _, system, sha, terms, tests, paths = _sections(ctx.spec, scope)
    blocks, jpegs = _evidence(ctx, o, pages, texts)
    blocks.append({"text": "Return the JSON object for the pages above."})
    ans = _ask(ctx, "llm_extract", o, system, sha, blocks, jpegs, extract_schema(ctx.spec, paths, terms, tests), pages)
    rec, errs, dropped = parse_record(ans.obj, set(paths))
    ans.errors += errs
    ans.schema_valid = ans.obj is not None and not errs
    if len(pages) == 1:
        fill_page(rec, pages[0])
    n_courses = sum(len(t.courses) for t in rec.terms)
    return rec, ans.note(pages=pages, dropped_paths=dropped, n_fields=len(rec.fields), n_terms=len(rec.terms),
                         n_courses=n_courses, n_tests=len(rec.tests)), ans.rec


@step("llm_extract")
def llm_extract(ctx: Context, cfg: dict) -> StepResult:
    o = Opts.of(cfg, 8000)
    all_pages = [p.number for p in ctx.document.pages]
    groups = [list(g) for g in cfg.get("page_groups") or [all_pages]]
    scopes = cfg.get("scope") or [None] * len(groups)
    if len(scopes) != len(groups):
        raise ValueError("scope must have one entry per page group")
    text = _text_map(ctx, cfg.get("text_from"))
    if not o.images and not text:
        raise ValueError("llm_extract needs images: true and/or text_from")
    texts = {cfg["text_from"]: text} if text else {}
    results = _pmap(lambda i: _extract_group(ctx, o, groups[i], scopes[i], texts), list(range(len(groups))))
    records = [r for r, _, _ in results]
    conflicts: list[str] = []
    out = records[0] if len(records) == 1 else mg.combine(records, mg.merge_chooser(conflicts))
    notes = {"model": o.model.model_id, "verified": o.model.verified, **_agg([n for _, n, _ in results], "groups"),
             "merge_conflicts": conflicts}
    return StepResult(out, [c for _, _, c in results], notes)


# ---------------------------------------------------------------- batching shared by reconcile, verify, escalate

def _pages_of(readings: list[Reading | None], default: list[int]) -> tuple[int, ...]:
    """Pages the readings point at, or all candidate pages when none is known."""
    seen = sorted({r.page for r in readings if r is not None and r.page in default})
    return tuple(seen) if seen else tuple(default)


def plan_batches(items: list[tuple[str, tuple[int, ...]]], size: int) -> list[tuple[list[int], list[str]]]:
    """Group paths by the pages they need, then split each group into calls of at most `size` paths."""
    groups: dict[tuple[int, ...], list[str]] = {}
    for path, pages in items:
        groups.setdefault(pages, []).append(path)
    return [(list(k), paths[i:i + size]) for k, paths in groups.items() for i in range(0, len(paths), size)]


def _show(r: Reading | None) -> str:
    if r is None:
        return "(absent)"
    return json.dumps(r.value) if r.status == "present" else f"({r.status})"


def _candidate_pages(cfg: dict, ctx: Context) -> list[int]:
    return [int(p) for p in cfg.get("pages") or [p.number for p in ctx.document.pages]]


# ---------------------------------------------------------------- llm_reconcile

@step("llm_reconcile")
def llm_reconcile(ctx: Context, cfg: dict) -> StepResult:
    o = Opts.of(cfg, 4096)
    records: list[DocumentRecord] = []
    labels: list[str] = []
    texts: dict[str, dict[int, str]] = {}
    for sid in cfg["records_from"]:
        out = ctx.get(sid).output
        if isinstance(out, DocumentRecord):
            records.append(out)
            labels.append(sid)
        elif isinstance(out, list) and all(isinstance(p, PageText) for p in out):
            texts[sid] = {p.page: p.text for p in out}
        else:
            raise ValueError(f"{sid}: records_from needs DocumentRecord or list[PageText]")
    if not records:
        raise ValueError("llm_reconcile needs at least one DocumentRecord in records_from")
    if not o.images and not texts:
        raise ValueError("llm_reconcile needs images: true and/or a list[PageText] in records_from")
    records = mg.canonicalize(records)
    disputed, cands = mg.disputed_paths(records)
    notes: dict[str, Any] = {"model": o.model.model_id, "verified": o.model.verified, "n_records": len(records),
                             "disputed_paths": disputed}
    resolved: dict[str, Reading] = {}
    calls: list[CallRecord] = []
    bnotes: list[dict] = []
    if disputed:
        agreed = "\n".join(f"- {p} = {json.dumps(v)}" for p, v in mg.agreed_values(records, disputed).items())
        raws, sha = _prompt("reconcile")
        pages_all = _candidate_pages(cfg, ctx)
        batches = plan_batches([(p, _pages_of(cands[p], pages_all)) for p in disputed],
                               int(cfg.get("max_paths_per_call", 25)))

        def run(batch: tuple[list[int], list[str]]) -> tuple[dict[str, Reading], Answer, dict]:
            pages, paths = batch
            blocks, jpegs = _evidence(ctx, o, pages, texts)
            lines = "\n".join(f"- {p}: " + " | ".join(f"{lbl}={_show(r)}" for lbl, r in zip(labels, cands[p]))
                              for p in paths)
            blocks.append({"text": f"Disputed items:\n{lines}\n\nAgreed values (context only, do not change):\n"
                                   f"{agreed or '(none)'}\n\nAnswer every disputed item."})
            ans = _ask(ctx, "llm_reconcile", o, raws["reconcile"], sha, blocks, jpegs, reconcile_schema(paths), pages)
            got: dict[str, Reading] = {}
            body = ans.obj.get("resolved", ans.obj) if ans.obj else {}
            if not isinstance(body, dict):
                ans.errors.append("schema: resolved is not an object")
                body = {}
            for p in paths:
                if p in body:
                    try:
                        got[p] = Reading.model_validate(_stringify(body[p]))
                    except ValidationError as e:
                        ans.errors.append(f"schema: {p}: {e.errors()[0]['msg']}")
            ans.schema_valid = ans.obj is not None and not any(e.startswith("schema") for e in ans.errors)
            return got, ans, ans.note(pages=pages, paths=len(paths))

        for got, ans, note in _pmap(run, batches):
            resolved.update(got)
            calls.append(ans.rec)
            bnotes.append(note)
        notes.update(_agg(bnotes))
    unresolved: list[str] = []
    out = mg.combine(records, mg.reconcile_chooser(resolved, disputed, unresolved))
    notes.update(resolved_paths=[p for p in disputed if p in resolved],
                 review_paths=[p for p in resolved if resolved[p].needs_review], unresolved_paths=unresolved)
    return StepResult(out, calls, notes)


# ---------------------------------------------------------------- llm_verify / escalate

def _paths_from(ctx: Context, step_id: str) -> set[str]:
    res = ctx.get(step_id)
    if isinstance(res.output, (set, frozenset, list, tuple)) and all(isinstance(p, str) for p in res.output):
        return set(res.output)
    for key in ("disputed_paths", "paths"):
        if key in res.notes:
            return set(res.notes[key])
    raise ValueError(f"{step_id}: paths_from needs a set of paths or notes.disputed_paths")


def _item_line(path: str, r: Reading, show_alts: bool) -> str:
    line = f"- {path} = {_show(r)}"
    if show_alts and r.alternatives:
        line += " ; other candidates: " + " | ".join(json.dumps(a) for a in r.alternatives)
    return line


def _verify_flow(ctx: Context, cfg: dict, stage: str, record: DocumentRecord, targets: list[str],
                 escalate: bool) -> StepResult:
    o = Opts.of(cfg, 2048)
    text = _text_map(ctx, cfg.get("text_from"))
    if not o.images and not text:
        raise ValueError(f"{stage} needs images: true and/or text_from")
    texts = {cfg["text_from"]: text} if text else {}
    out = record.model_copy(deep=True)
    flat = flatten(out)
    targets = [p for p in targets if p in flat]
    notes: dict[str, Any] = {"model": o.model.model_id, "verified": o.model.verified, "checked": len(targets)}
    verdicts: dict[str, mg.Verdict] = {}
    calls: list[CallRecord] = []
    bnotes: list[dict] = []
    if targets:
        raws, sha = _prompt("verify", *(["verify_candidates"] if escalate else []))
        system = "\n\n".join(raws.values())
        pages_all = _candidate_pages(cfg, ctx)
        batches = plan_batches([(p, _pages_of([flat[p]], pages_all)) for p in targets],
                               int(cfg.get("max_paths_per_call", 50)))

        def run(batch: tuple[list[int], list[str]]) -> tuple[dict[str, mg.Verdict], Answer, dict]:
            pages, paths = batch
            blocks, jpegs = _evidence(ctx, o, pages, texts)
            lines = "\n".join(_item_line(p, flat[p], escalate) for p in paths)
            blocks.append({"text": f"Items to check:\n{lines}\n\nReturn a verdict for every item."})
            ans = _ask(ctx, stage, o, system, sha, blocks, jpegs, verify_schema(paths), pages)
            got: dict[str, mg.Verdict] = {}
            body = ans.obj.get("verdicts", ans.obj) if ans.obj else {}
            if not isinstance(body, dict):
                ans.errors.append("schema: verdicts is not an object")
                body = {}
            for p in paths:
                if p in body:
                    v = mg.parse_verdict(body[p])
                    if v is None:
                        ans.errors.append(f"schema: bad verdict for {p}")
                    else:
                        got[p] = v
            ans.schema_valid = ans.obj is not None and not any(e.startswith("schema") for e in ans.errors)
            return got, ans, ans.note(pages=pages, paths=len(paths))

        for got, ans, note in _pmap(run, batches):
            verdicts.update(got)
            calls.append(ans.rec)
            bnotes.append(note)
        notes.update(_agg(bnotes))
    done = mg.apply_verdicts(out, verdicts, clear_review=escalate)
    notes.update(ok=done["ok"], wrong=done["wrong"], unreadable=done["unreadable"],
                 missing=[p for p in targets if p not in verdicts])
    return StepResult(out, calls, notes)


@step("llm_verify")
def llm_verify(ctx: Context, cfg: dict) -> StepResult:
    record = ctx.get(cfg["record_from"]).output
    targets = mg.present_paths(record)
    if cfg.get("paths_from"):
        wanted = _paths_from(ctx, cfg["paths_from"])
        targets = [p for p in targets if p in wanted]
    return _verify_flow(ctx, cfg, "llm_verify", record, targets, escalate=False)


@step("escalate")
def escalate(ctx: Context, cfg: dict) -> StepResult:
    record = ctx.get(cfg["record_from"]).output
    return _verify_flow(ctx, cfg, "escalate", record, mg.review_paths(record), escalate=True)


# ---------------------------------------------------------------- vote (no model)

@step("vote")
def vote(ctx: Context, cfg: dict) -> StepResult:
    records = [ctx.get(s).output for s in cfg["records_from"]]
    if len(records) < 2 or not all(isinstance(r, DocumentRecord) for r in records):
        raise ValueError("vote needs at least two DocumentRecord outputs in records_from")
    out, notes = mg.vote(records, keep_first=cfg.get("keep") == "first")
    return StepResult(out, [], notes)


@step("merge")
def merge(ctx: Context, cfg: dict) -> StepResult:
    """Union of section-scoped records: present beats blank; conflicting values keep the first and are flagged."""
    records = [ctx.get(s).output for s in cfg["records_from"]]
    if len(records) < 2 or not all(isinstance(r, DocumentRecord) for r in records):
        raise ValueError("merge needs at least two DocumentRecord outputs in records_from")
    conflicts: list[str] = []
    return StepResult(mg.combine(mg.canonicalize(records), mg.merge_chooser(conflicts)), [], {"merge_conflicts": conflicts})
