"""Builds a reproducible synthetic dataset: canonical records -> documents (PDF) -> quality variants (page images,
observable ground truth) -> packets, rosters, benchmark configs and contact sheets. Everything is local.

Splits are made by student identity and template family BEFORE any augmentation, so no transformed copy of a
document can appear in two splits:
  dev            familiar templates          (tune prompts/parsers here)
  eval_familiar  familiar templates, unseen students
  eval_unseen    held-out templates where the family has one, unseen students
  paired         familiar templates, every document under several profiles (controlled quality comparison)
  stress         familiar templates, stress_test profile
  spare          roster-only students
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import random
import shutil
import subprocess
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf
import yaml
from PIL import Image, ImageDraw

from ..schema import DocumentRecord
from . import augment
from .records import Student, make_student
from .render import boxes_json
from .templates import discover, render

GENERATOR_VERSION = "1.0"
HOLDOUT = ("T4-mono-chrono", "T5-subject-grouped", "A3-numbered-grid", "C2-cte-landscape", "R2-act-score-history",
           "S2-teacher-letter")
MIX = {"digital": 0.15, "clean_scan": 0.25, "typical_scan": 0.35, "poor_scan": 0.1, "camera_capture": 0.15}
PAIRED_PROFILES = ("digital", "clean_scan", "typical_scan", "poor_scan", "camera_capture")
PACKET_PRIORITY = ("transcript", "app_academic", "app_cte", "act_report", "accuplacer_report", "supplemental")
SPEC = "schemas/synthetic_packet.yaml"
DOC_TYPE = {"transcript": "transcript", "app_academic": "application", "app_cte": "application",
            "act_report": "score_report", "accuplacer_report": "score_report", "supplemental": "supplemental"}


@dataclass
class Plan:
    seed: int = 2026
    students: int = 100
    dev: int = 30
    eval_familiar: int = 15
    eval_unseen: int = 15
    paired: int = 20
    stress: int = 10
    mixed_packet_p: float = 0.25
    paired_profiles: tuple = PAIRED_PROFILES
    holdout: tuple = HOLDOUT
    workers: int = 4
    contact_sheets: int = 6
    meta: dict = field(default_factory=dict)


def stable_seed(*parts) -> int:
    return int(hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()[:8], 16)


# ---------------------------------------------------------------- planning (pure, cheap)

def assign_splits(plan: Plan) -> dict[str, list[int]]:
    idx = list(range(plan.students))
    random.Random(stable_seed(plan.seed, "split")).shuffle(idx)
    out, i = {}, 0
    for name in ("dev", "eval_familiar", "eval_unseen", "paired", "stress"):
        n = getattr(plan, name)
        out[name] = sorted(idx[i:i + n])
        i += n
    if i > plan.students:
        raise ValueError(f"splits need {i} students, only {plan.students} generated")
    out["spare"] = sorted(idx[i:])
    return out


def packet_documents(s: Student, split: str, plan: Plan, rng: random.Random) -> list[str]:
    """Template ids for one student's packet, in packet order."""
    reg = discover()
    unseen = split == "eval_unseen"

    def choose(family: str) -> str:
        ids = sorted(t for t, (i, _) in reg.items() if i.family == family)
        pool = [t for t in ids if (t in plan.holdout) == unseen] or [t for t in ids if t not in plan.holdout]
        return rng.choice(pool)

    docs = [choose("app_cte" if s.application.program_type == "cte" else "app_academic"), choose("transcript")]
    if any(t.test == "ACT" for t in s.tests):
        docs.append(choose("act_report"))
    if any(t.test == "ACCUPLACER" for t in s.tests):
        docs.append(choose("accuplacer_report"))
    if s.recommendation and rng.random() < 0.7:
        docs.append(choose("supplemental"))
    return docs


def plan_jobs(plan: Plan) -> tuple[dict, list[dict], list[dict]]:
    """Returns splits, document jobs (render once each) and packet specs (lists of document variants)."""
    splits = assign_splits(plan)
    docs, packets = [], []
    for split in ("dev", "eval_familiar", "eval_unseen", "paired", "stress"):
        for si in splits[split]:
            s = make_student(si, plan.seed)
            rng = random.Random(stable_seed(plan.seed, "packet", s.student_id))
            tids = packet_documents(s, split, plan, rng)
            if split == "paired":
                profile_sets = [[p] * len(tids) for p in plan.paired_profiles]
            elif split == "stress":
                profile_sets = [["stress_test"] * len(tids)]
            elif rng.random() < plan.mixed_packet_p:
                profile_sets = [[rng.choices(list(MIX), list(MIX.values()))[0] for _ in tids]]
            else:
                profile_sets = [[rng.choices(list(MIX), list(MIX.values()))[0]] * len(tids)]
            doc_ids = []
            for k, tid in enumerate(tids):
                doc_id = f"{s.student_id}-{k + 1}-{tid.split('-')[0]}"
                docs.append({"doc_id": doc_id, "student": si, "template": tid, "split": split,
                             "layout": "unseen" if tid in plan.holdout else "familiar",
                             "render_seed": stable_seed(plan.seed, "render", doc_id),
                             "profiles": sorted({ps[k] for ps in profile_sets})})
                doc_ids.append(doc_id)
            for ps in profile_sets:
                mixed = len(set(ps)) > 1
                pid = f"{s.student_id}-{'mixed' if mixed else ps[0]}"
                packets.append({"packet_id": pid, "student": s.student_id, "split": split,
                                "profile": "mixed" if mixed else ps[0],
                                "variants": [f"{d}.{p}" for d, p in zip(doc_ids, ps)]})
    return splits, docs, packets


# ---------------------------------------------------------------- rendering + augmentation (worker processes)

def _render_doc(job: dict, plan_seed: int, out: str) -> dict:
    out_dir = Path(out)
    s = make_student(job["student"], plan_seed)
    doc = render(job["template"], s, job["render_seed"])
    pdf_bytes = doc.finish()
    ddir = out_dir / "documents" / job["doc_id"]
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "source.pdf").write_bytes(pdf_bytes)
    (ddir / "source_truth.json").write_text(doc.gt.record.model_dump_json(indent=1))
    (ddir / "boxes.json").write_text(json.dumps(boxes_json(doc.gt)))
    info = discover()[job["template"]][0]
    annotations = doc.gt.annotations + derive_annotations(doc.gt, s)
    meta = {**job, "student_id": s.student_id, "template_version": info.version, "family": info.family,
            "page_size": info.page_size, "landscape": info.landscape, "generator_version": GENERATOR_VERSION,
            "format": "pdf (vector text; handwriting and signatures as images or paths)",
            "pages": len(doc.pages), "annotations": annotations}
    (ddir / "meta.json").write_text(json.dumps(meta, indent=1))
    variants = [_variant(job, p, pdf_bytes, doc.gt, out_dir) for p in job["profiles"]]
    return {"doc": meta, "variants": variants}


def derive_annotations(gt, s: Student) -> list[dict]:
    """Explicit labels for deliberately missing, redacted, masked, conflicting and in-progress values."""
    from .render import _get
    out, seen = [], {tuple(a["locator"]) for a in gt.annotations}
    in_progress_years = {t.school_year for t in s.terms if t.in_progress}
    for b in gt.boxes:
        loc = b.locator
        r = _get(gt.record, loc)
        if r is None or loc in seen:
            continue
        kind = None
        if r.status == "redacted":
            kind, note = "redacted", "value blacked out on the document"
        elif loc[0] == "field" and r.status == "blank" and loc[1] in s.scenario.blank:
            kind, note = "intentionally_blank", "scenario leaves this field empty"
        elif loc[0] == "field" and loc[1] in s.scenario.conflicts and r.value == s.scenario.conflicts[loc[1]]:
            kind, note = "conflict", f"differs from the canonical record on purpose"
        elif loc == ("field", "student.ssn") and r.status == "present":
            kind, note = "masked", "only the last four digits are shown"
        elif loc[0] == "course" and loc[3] == "final" and r.status == "blank" and \
                gt.record.terms[loc[1]].school_year.value in in_progress_years:
            kind, note = "in_progress", "current-term course, no final mark yet"
        if kind:
            out.append({"kind": kind, "locator": list(loc), "note": note})
            seen.add(loc)
    return out


def _variant(job: dict, profile: str, pdf_bytes: bytes, gt, out_dir: Path) -> dict:
    vid = f"{job['doc_id']}.{profile}"
    vdir = out_dir / "variants" / vid
    vdir.mkdir(parents=True, exist_ok=True)
    prof = augment.load_profiles()[profile]
    pdf = pymupdf.open(stream=pdf_bytes)
    pages_meta, vis_all, rects_px = [], [None] * len(gt.boxes), [None] * len(gt.boxes)
    if profile == "digital":
        (vdir / "document.pdf").write_bytes(pdf_bytes)
        vis_all = [{"visible": 1.0, "cause": "none"}] * len(gt.boxes)
        pages_meta = [{"page": n, "profile": profile, "source": "pdf", "ops": []} for n in range(1, len(pdf) + 1)]
        path = "document.pdf"
    else:
        (vdir / "pages").mkdir(exist_ok=True)
        for n, page in enumerate(pdf, 1):
            seed = stable_seed(vid, n)
            dpi = augment.pick_dpi(prof, seed)
            cs = pymupdf.csRGB if prof.get("color") == "rgb" else pymupdf.csGRAY
            im = Image.open(io.BytesIO(page.get_pixmap(dpi=dpi, colorspace=cs).tobytes("png")))
            idx = [i for i, b in enumerate(gt.boxes) if b.page == n]
            k = dpi / 72
            fields = [augment.Field(tuple(v * k for v in gt.boxes[i].rect),
                                    "identity" if gt.boxes[i].locator[0] == "field" and
                                    gt.boxes[i].locator[1].startswith("student.") else "value") for i in idx]
            res = augment.augment_page(im, dpi, fields, prof, seed)
            res.image.save(vdir / "pages" / f"p{n:03d}.png", optimize=True)
            for j, i in enumerate(idx):
                vis_all[i], rects_px[i] = res.visibility[j], res.rects[j]
            pages_meta.append({"page": n, "profile": profile, "seed": seed, "render_dpi": dpi,
                               "effective_dpi": res.dpi, "size": list(res.image.size), "ops": res.ops,
                               "matrix": res.matrix})
        path = "pages"
    observable = gt.observable(vis_all)
    (vdir / "ground_truth.json").write_text(observable.model_dump_json(indent=1))
    hidden = sum(v["visible"] < 0.5 for v in vis_all)
    partial = sum(0.5 <= v["visible"] < 0.95 for v in vis_all)
    meta = {"variant_id": vid, "doc_id": job["doc_id"], "student": job["student"], "template": job["template"],
            "split": job["split"], "layout": job["layout"], "profile": profile, "path": path,
            "pages": pages_meta, "fields_hidden": hidden, "fields_partial": partial,
            "field_visibility": [{"locator": list(b.locator), "page": b.page, "rect_pt": list(b.rect),
                                  "rect_px": list(r) if r else None, **v}
                                 for b, v, r in zip(gt.boxes, vis_all, rects_px)]}
    (vdir / "meta.json").write_text(json.dumps(meta))
    dpis = [p["effective_dpi"] for p in pages_meta if "effective_dpi" in p]
    return {k: meta[k] for k in ("variant_id", "doc_id", "template", "split", "layout", "profile", "path",
                                 "fields_hidden", "fields_partial")} | {
        "n_pages": len(pages_meta), "ops": sorted({o["op"] for p in pages_meta for o in p["ops"]}),
        "dpi_bucket": "pdf" if not dpis else f"{int(min(dpis) // 50 * 50)}-{int(min(dpis) // 50 * 50 + 49)}"}


# ---------------------------------------------------------------- packets, rosters, configs, sheets

def build_packet(spec: dict, variants: dict[str, dict], docs: dict[str, dict], out_dir: Path) -> dict:
    """Concatenate document variants (in packet order) and merge their observable ground truth. A conflict keeps the
    highest-priority document's value (transcript first), lists the others as alternatives and flags needs_review."""
    pdir = out_dir / "packets" / spec["packet_id"]
    (pdir / "pages").mkdir(parents=True, exist_ok=True)
    page_no, provenance, records = 0, [], []
    for vid in spec["variants"]:
        v = variants[vid]
        vdir = out_dir / "variants" / vid
        imgs = []
        if v["path"] == "document.pdf":
            with pymupdf.open(vdir / "document.pdf") as pdf:
                imgs = [pg.get_pixmap(dpi=200).tobytes("png") for pg in pdf]
        else:
            imgs = sorted((vdir / "pages").glob("*.png"))  # hard-linked, not copied
        rec = DocumentRecord.model_validate_json((vdir / "ground_truth.json").read_text())
        _offset_pages(rec, page_no)
        records.append((PACKET_PRIORITY.index(docs[v["doc_id"]]["family"]), rec))
        for k, png in enumerate(imgs, 1):
            page_no += 1
            dest = pdir / "pages" / f"p{page_no:03d}.png"
            if isinstance(png, Path):
                try:
                    os.link(png, dest)
                except OSError:
                    shutil.copyfile(png, dest)
            else:
                dest.write_bytes(png)
            provenance.append({"packet_page": page_no, "variant_id": vid, "doc_page": k, "profile": v["profile"],
                               "template": v["template"]})
    records.sort(key=lambda x: x[0])
    merged, conflicts = merge_packet([r for _, r in records])
    (pdir / "ground_truth.json").write_text(merged.model_dump_json(indent=1))
    meta = {**spec, "pages": provenance, "merge_conflicts": conflicts, "n_pages": page_no,
            "note": "digital documents are rasterized at 200 dpi inside packets; the per-document digital variant keeps the PDF"}
    (pdir / "meta.json").write_text(json.dumps(meta, indent=1))
    return {k: meta[k] for k in ("packet_id", "student", "split", "profile", "n_pages")} | {"merge_conflicts": len(conflicts)}


def merge_packet(records: list[DocumentRecord]) -> tuple[DocumentRecord, list[str]]:
    """records in priority order. Per field: the first present reading wins (else the first redacted/illegible,
    else blank); differing present values from other documents become alternatives and set needs_review.
    Terms and tests are concatenated (only one document per packet carries each)."""
    out, conflicts = DocumentRecord(), []
    for path in dict.fromkeys(k for r in records for k in r.fields):
        rs = [r.fields[path] for r in records if path in r.fields]
        rank = {"present": 0, "redacted": 1, "illegible": 1, "not_applicable": 2, "blank": 3}
        best = min(rs, key=lambda r: rank[r.status]).model_copy(deep=True)
        others = {r.value for r in rs if r.status == "present" and r.value and
                  " ".join(r.value.split()).casefold() != " ".join((best.value or "").split()).casefold()}
        if best.status == "present" and others:
            best.alternatives = sorted(others)
            best.needs_review = True
            conflicts.append(path)
        out.fields[path] = best
    for r in records:
        out.terms += [t.model_copy(deep=True) for t in r.terms]
        seen = {(t.test.value, t.date.value) for t in out.tests}
        out.tests += [t.model_copy(deep=True) for t in r.tests if (t.test.value, t.date.value) not in seen]
    return out, conflicts


def _readings(obj):
    from ..schema import Reading
    if isinstance(obj, Reading):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _readings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _readings(v)
    elif hasattr(obj, "__dict__"):
        for v in vars(obj).values():
            yield from _readings(v)


def _offset_pages(rec: DocumentRecord, off: int) -> None:
    for r in _readings(rec):
        if r.page:
            r.page += off


def write_rosters(students: list[Student], out_dir: Path) -> list[str]:
    rdir = out_dir / "rosters"
    rdir.mkdir(parents=True, exist_ok=True)
    gpa = [{"synthetic": "yes", "student_id": s.student_id, "student_number": s.student_number, "last_name": s.last,
            "first_name": s.first, "high_school": s.school.name, "grade_level": s.grade_level,
            "graduation_year": s.grad_year, "unweighted_gpa": s.cumulative["unweighted_gpa"],
            "weighted_gpa": s.cumulative["weighted_gpa"], "credits_attempted": s.cumulative["credits_attempted"],
            "credits_earned": s.cumulative["credits_earned"], "class_rank": s.class_rank, "class_size": s.class_size}
           for s in students]
    keys = ("english", "math", "reading", "science", "composite", "writing")
    act = [{"synthetic": "yes", "student_id": s.student_id, "last_name": s.last, "first_name": s.first,
            "test_date": t.date, **{k: t.scores.get(k, "") for k in keys}, "composite_percentile": t.percentile,
            "composite_rule": t.composite_rule} for s in students for t in s.tests if t.test == "ACT"]
    acc = [{"synthetic": "yes", "student_id": s.student_id, "last_name": s.last, "first_name": s.first,
            "test_date": t.date, **{k: t.scores.get(k, "") for k in augment_keys()}}
           for s in students for t in s.tests if t.test == "ACCUPLACER"]
    written = []
    for name, rows in (("gpa_roster", gpa), ("act_roster", act), ("accuplacer_roster", acc)):
        with open(rdir / f"{name}.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        written.append(f"rosters/{name}.csv")
    try:
        from openpyxl import Workbook
        wb = Workbook()
        wb.remove(wb.active)
        for name, rows in (("GPA (SYNTHETIC)", gpa), ("ACT (SYNTHETIC)", act), ("ACCUPLACER (SYNTHETIC)", acc)):
            ws = wb.create_sheet(name)
            ws.append(list(rows[0]))
            for r in rows:
                ws.append(list(r.values()))
        wb.save(rdir / "rosters.xlsx")
        written.append("rosters/rosters.xlsx")
    except ImportError:
        pass
    return written


def augment_keys() -> tuple[str, ...]:
    return ("reading", "writing", "arithmetic", "qas", "aaf")


def write_configs(out_dir: Path, variants: list[dict], packets: list[dict]) -> list[str]:
    """Benchmark configs with per-document tags. Pipelines are left to the user; a free local OCR pipeline is
    included so the configs run without any cloud call."""
    cdir = out_dir / "configs"
    cdir.mkdir(exist_ok=True)
    from ..runtime import ROOT
    try:
        rel = out_dir.resolve().relative_to(ROOT)
    except ValueError:
        rel = out_dir.resolve()
    local = [{"name": "native-text", "steps": [{"id": "nat", "kind": "pymupdf"}]},
             {"name": "tesseract-psm3", "steps": [{"id": "ocr", "kind": "tesseract", "psm": 3}]}]
    sets = {
        "documents-dev": [v for v in variants if v["split"] == "dev"],
        "documents-eval": [v for v in variants if v["split"] in ("eval_familiar", "eval_unseen")],
        "documents-paired": [v for v in variants if v["split"] == "paired"],
        "documents-stress": [v for v in variants if v["split"] == "stress"],
    }
    written = []
    for name, vs in sets.items():
        cfg = {"name": f"{out_dir.name}-{name}", "spec": SPEC, "documents": [
            {"id": v["variant_id"], "path": str(rel / "variants" / v["variant_id"] / v["path"]),
             "ground_truth": str(rel / "variants" / v["variant_id"] / "ground_truth.json"),
             "tags": {k: v[k] for k in ("split", "layout", "profile", "template")} |
                     {"family": v["family"], "doc_type": DOC_TYPE[v["family"]], "ops": v["ops"] or ["none"],
                      "dpi_bucket": v["dpi_bucket"]}} for v in vs],
            "pipelines": local}
        (cdir / f"{name}.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
        written.append(f"configs/{name}.yaml")
    for split in ("dev", "eval", "paired", "stress"):
        ps = [p for p in packets if p["split"].startswith(split)]
        cfg = {"name": f"{out_dir.name}-packets-{split}", "spec": SPEC, "documents": [
            {"id": p["packet_id"], "path": str(rel / "packets" / p["packet_id"] / "pages"),
             "ground_truth": str(rel / "packets" / p["packet_id"] / "ground_truth.json"),
             "tags": {"split": p["split"], "profile": p["profile"]}} for p in ps], "pipelines": local}
        (cdir / f"packets-{split}.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
        written.append(f"configs/packets-{split}.yaml")
    return written


def contact_sheet(out_dir: Path, doc_ids: list[str], profiles: list[str], dest: Path, thumb: int = 520) -> None:
    """One row per document (page 1), one column per profile, labelled; red boxes mark fields hidden (<0.5)."""
    rows = []
    for d in doc_ids:
        cells = []
        for p in profiles:
            vdir = out_dir / "variants" / f"{d}.{p}"
            if not vdir.exists():
                continue
            if p == "digital":
                with pymupdf.open(vdir / "document.pdf") as pdf:
                    im = Image.open(io.BytesIO(pdf[0].get_pixmap(dpi=100).tobytes("png"))).convert("RGB")
                scale = 100 / 72
            else:
                im = Image.open(sorted((vdir / "pages").glob("*.png"))[0]).convert("RGB")
                scale = None
            meta = json.loads((vdir / "meta.json").read_text())
            dr = ImageDraw.Draw(im)
            for f in meta["field_visibility"]:
                if f["page"] == 1 and f["visible"] < 0.5:
                    r = f["rect_px"] if scale is None else [v * scale for v in f["rect_pt"]]
                    if r:
                        dr.rectangle(r, outline=(220, 0, 0), width=max(2, im.width // 300))
            im.thumbnail((thumb, int(thumb * 1.4)))
            c = Image.new("RGB", (thumb + 10, int(thumb * 1.4) + 34), "white")
            c.paste(im, (5, 30))
            ImageDraw.Draw(c).text((5, 6), f"{d}  [{p}]  hidden={meta['fields_hidden']} partial={meta['fields_partial']}",
                                   fill=(0, 0, 0))
            cells.append(c)
        if cells:
            rows.append(cells)
    if not rows:
        return
    w = max(len(r) for r in rows) * (thumb + 10)
    h = len(rows) * (int(thumb * 1.4) + 34)
    sheet = Image.new("RGB", (w, h), (200, 200, 200))
    for i, r in enumerate(rows):
        for j, c in enumerate(r):
            sheet.paste(c, (j * (thumb + 10), i * (int(thumb * 1.4) + 34)))
    dest.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(dest, optimize=True)


# ---------------------------------------------------------------- driver

def generate(out_dir: str | Path, plan: Plan) -> dict:
    out_dir = Path(out_dir)
    if (out_dir / "dataset.json").exists():
        raise FileExistsError(f"{out_dir} already holds a dataset; choose a new --out")
    out_dir.mkdir(parents=True, exist_ok=True)
    splits, doc_jobs, packet_specs = plan_jobs(plan)
    students = [make_student(i, plan.seed) for i in range(plan.students)]
    (out_dir / "students").mkdir(exist_ok=True)
    split_of = {i: name for name, ids in splits.items() for i in ids}
    for s in students:
        (out_dir / "students" / f"{s.student_id}.json").write_text(
            json.dumps({**s.to_dict(), "split": split_of[int(s.student_id[1:])]}, indent=1, default=str))
    with ProcessPoolExecutor(max_workers=plan.workers) as pool:
        results = list(pool.map(_render_doc, doc_jobs, [plan.seed] * len(doc_jobs), [str(out_dir)] * len(doc_jobs)))
    docs = {r["doc"]["doc_id"]: r["doc"] for r in results}
    variants = [v | {"family": docs[v["doc_id"]]["family"]} for r in results for v in r["variants"]]
    vmap = {v["variant_id"]: v for v in variants}
    packets = [build_packet(p, vmap, docs, out_dir) for p in packet_specs]
    rosters = write_rosters(students, out_dir)
    configs = write_configs(out_dir, variants, packets)
    sheets = []
    paired_docs = sorted({v["doc_id"] for v in variants if v["split"] == "paired"})
    rng = random.Random(stable_seed(plan.seed, "sheets"))
    by_student: dict[str, list[str]] = {}
    for d in paired_docs:
        by_student.setdefault(d.split("-")[0], []).append(d)
    for sid in sorted(rng.sample(sorted(by_student), min(plan.contact_sheets, len(by_student)))):
        dest = out_dir / "contact_sheets" / f"paired-{sid}.png"
        contact_sheet(out_dir, by_student[sid], list(plan.paired_profiles), dest)
        sheets.append(str(dest.relative_to(out_dir)))
    stress_docs = sorted({v["doc_id"] for v in variants if v["split"] == "stress"})[:6]
    if stress_docs:
        contact_sheet(out_dir, stress_docs, ["stress_test"], out_dir / "contact_sheets" / "stress.png")
        sheets.append("contact_sheets/stress.png")
    manifest = {
        "synthetic": True, "notice": "All records are fictional. No document here is an official record.",
        "generator_version": GENERATOR_VERSION, "git": _git(), "plan": {**plan.__dict__, "meta": plan.meta},
        "spec": SPEC, "splits": {k: [f"S{i:04d}" for i in v] for k, v in splits.items()},
        "templates": {t: {"family": i.family, "version": i.version, "title": i.title, "page_size": i.page_size,
                          "landscape": i.landscape, "held_out": t in plan.holdout}
                      for t, (i, _) in sorted(discover().items())},
        "counts": {"students": len(students), "documents": len(docs), "variants": len(variants),
                   "packets": len(packets), "pages": sum(v["n_pages"] for v in variants),
                   "packet_pages": sum(p["n_pages"] for p in packets)},
        "documents": list(docs.values()), "variants": variants, "packets": packets,
        "rosters": rosters, "configs": configs, "contact_sheets": sheets,
    }
    (out_dir / "dataset.json").write_text(json.dumps(manifest, indent=1, default=str))
    return manifest


def _git() -> dict:
    run = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True,  # noqa: E731
                                    cwd=Path(__file__).resolve().parents[3]).stdout.strip()
    return {"commit": run("rev-parse", "HEAD"), "dirty": bool(run("status", "--porcelain", "--untracked-files=no"))}
