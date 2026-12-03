"""One synthetic dev student through the whole local workflow. Synthetic data only; no network, no cloud.
--mode fixture (default): dev-only FixtureExtractor (ground truth), NOT a real extraction.
--mode real: Tesseract label parser, weak but real; prints a dev-only comparison with ground truth.
Usage: uv run python scripts/demo_e2e.py [packet_id] [--mode fixture|real] [--out DIR]"""
import argparse
import tempfile
from pathlib import Path

from dualpath import rules
from dualpath.documents import load
from dualpath.extractors.adapters import FixtureExtractor, get_extractor
from dualpath.roster import read_roster
from dualpath.schema import RecordSpec, flatten
from dualpath.workflow import build_service, demo_upload

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "data/synthetic/v1"

ap = argparse.ArgumentParser()
ap.add_argument("packet", nargs="?", default="S0009-mixed")
ap.add_argument("--out", default=None)
ap.add_argument("--mode", choices=("fixture", "real"), default="fixture",
                help="fixture: dev-only ground-truth replay (proves the workflow). real: Tesseract label parser (weak, honest)")
a = ap.parse_args()
out = Path(a.out or tempfile.mkdtemp(prefix="dualpath-demo-"))

spec = RecordSpec.load(ROOT / "schemas/synthetic_packet.yaml")
roster = [r for f in ("gpa_roster.csv", "act_roster.csv") for r in read_roster(DATASET / "rosters" / f).rows]
extractors = [FixtureExtractor(DATASET)] if a.mode == "fixture" else [get_extractor("tesseract-labelled")]
svc = build_service(out / "state", spec, extractors,
                    rules.load_ruleset(ROOT / "examples/rules/synthetic_rules.yaml"), roster, mode=a.mode)
print(f"== MODE: {a.mode.upper()} EXTRACTION" + (" (values are ground-truth replays, not a read)" if a.mode == "fixture" else " (machine-read, every value needs review)"))

print(f"== roster rows loaded: {len(roster)}")
upload_path = out / f"{a.packet}.pdf"
upload_path.write_bytes(demo_upload(DATASET, a.packet))
case = svc.create_case(f"{a.packet}.pdf", upload_path.read_bytes(), "counselor")
print(f"== uploaded case {case.id} status={case.status}")
case = svc.process_case(case.id, "counselor")
print(f"== processed status={case.status} roster_id={case.roster_id}")
for d in case.documents:
    print(f"   document {d.label:22s} pages={d.pages}")
print(f"   values={len(case.values)} issues={len(case.issues)}")
for i in case.issues:
    print(f"   issue [{i.severity}] {i.kind}: {i.message[:100]}")
for r in case.rules:
    print(f"   rule {r.rule_id:28s} {r.outcome:12s} {r.reason[:90]}")
if a.mode == "real":
    # Dev-only audit: compare machine readings with the dev packet's ground truth. Never used to fill values.
    truth = {}
    for d in case.documents:
        got = FixtureExtractor(DATASET).extract(load(upload_path), d.pages, d.label, spec)
        for key, v in flatten(got.record).items():
            if v.value is not None and v.status == "present":
                truth.setdefault(key, v.value)
    norm = lambda t: " ".join(str(t).lower().split())  # noqa: E731
    read = {k: v.raw for k, v in case.values.items() if v.state in ("present", "conflicting") and k in truth}
    right = sum(1 for k, v in read.items() if norm(v) == norm(truth[k]))
    print(f"== dev audit vs ground truth: {len(truth)} readable fields, extractor returned {len(read)}, "
          f"{right} match, {len(read) - right} differ, {len(truth) - len(read)} missing")
blocking = [(i, x) for i, x in enumerate(case.issues) if x.severity == "blocking" and not x.resolved]
try:
    svc.approve(case.id, "counselor", "demo")
except ValueError as e:
    print(f"== approve refused as expected: {e}")
if a.mode == "real":
    # No blind confirmation of machine readings: one correction by a person, the rest stays open and is overridden.
    case = svc.correct_value(case.id, "fields.student.date_of_birth", "02/26/2010", "counselor",
                             "demo counselor: chose the reading that matches the transcript page")
    case = svc.approve(case.id, "counselor", "demo override: remaining items are missing from the machine read", override=True)
else:
    for i, x in blocking:
        v = case.values.get(x.path or "")
        if v is not None and v.candidates:
            print(f"== counselor corrects {x.path}: candidates {[c.raw for c in v.candidates]} -> {v.raw!r}")
            case = svc.correct_value(case.id, x.path, v.raw, "counselor",
                                     f"demo counselor: confirmed against source page {x.evidence[0].page if x.evidence else '?'}")
        else:
            case = svc.resolve_issue(case.id, i, "counselor", "demo counselor: acknowledged, value absent from the packet")
if a.mode == "fixture":
    case = svc.approve(case.id, "counselor", "demo approval")
print(f"== approved status={case.status} open blocking={sum(1 for x in case.issues if x.severity=='blocking' and not x.resolved)}")
from dualpath.packet_pdf import build_packet_pdf, build_summary_pdf
summary = svc.review_summary(case.id)
source = svc.blobs.get(next(e.detail["blob_key"] for e in case.audit if e.kind == "upload"))
(out / "summary.pdf").write_bytes(build_summary_pdf(summary))
(out / "packet.pdf").write_bytes(build_packet_pdf(summary, source, f"{a.packet}.pdf"))
print(f"== audit events: {[e.kind for e in case.audit]}")
(out / "summary_before.json").write_text(svc.review_summary(case.id).model_dump_json(indent=1))
print(f"== output dir: {out}")
