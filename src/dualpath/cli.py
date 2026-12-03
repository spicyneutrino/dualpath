import argparse


def main() -> None:
    ap = argparse.ArgumentParser(prog="dualpath")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run benchmark pipelines from a config")
    r.add_argument("config")
    r.add_argument("--only", nargs="*", help="pipeline names to run")
    r.add_argument("--bypass-cache", action="store_true")
    r.add_argument("--repeats", type=int)
    e = sub.add_parser("evaluate", help="score runs against ground truth and write metrics")
    e.add_argument("config")
    rp = sub.add_parser("report", help="tables, charts, Pareto frontiers from metrics")
    rp.add_argument("config")
    sub.add_parser("combined", help="one Pareto chart across rounds").add_argument("selection")
    spend = sub.add_parser("spend", help="print ledger spend")
    spend.add_argument("--cloud", action="store_true",
                       help="sum the DynamoDB ledger named by DUALPATH_LEDGER=dynamodb:<table> and add local spend")
    mc = sub.add_parser("model-check", help="are the blocked Claude 5.5 / GPT-6 Luna models accessible yet? (read-only first)")
    mc.add_argument("--no-probe", action="store_true", help="read-only checks only, no live inference")
    mc.add_argument("--models", nargs="+", help="aliases (default: the four blocked models)")
    sv = sub.add_parser("serve", help="local review app (needs the api extra: uv run --extra api dualpath serve)")
    sv.add_argument("--data-dir", default="data/app", help="cases, blobs (untracked; synthetic data only for now)")
    sv.add_argument("--mode", required=True, choices=("fixture", "real"), help="fixture replay or machine extraction")
    sv.add_argument("--extractor", action="append", help="registry name (defaults: fixture or tesseract-labelled)")
    sv.add_argument("--rules", default="examples/rules/synthetic_rules.yaml", help="ruleset file")
    sv.add_argument("--courses-root", help="course configuration directory (defaults to institutions/ if present)")
    sv.add_argument("--workspace", action="store_true", help="open the compiled counselor workspace at /")
    sv.add_argument("--roster", action="append", default=[], help="roster csv/xlsx/numbers, repeatable")
    sv.add_argument("--cloud-approval", action="append", default=[],
                    help="explicit cloud-approved.json manifest for approved pages, repeatable")
    sv.add_argument("--spec", default="schemas/synthetic_packet.yaml")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    sy = sub.add_parser("synth", help="synthetic dataset generation (local only)")
    ssub = sy.add_subparsers(dest="synth_cmd", required=True)
    g = ssub.add_parser("generate", help="records -> documents -> quality variants -> packets, rosters, configs")
    g.add_argument("--out", required=True, help="new directory, e.g. data/synthetic/v1")
    g.add_argument("--seed", type=int, default=2026)
    for name, default in (("students", 100), ("dev", 30), ("eval-familiar", 15), ("eval-unseen", 15),
                          ("paired", 20), ("stress", 10), ("workers", 4), ("contact-sheets", 6)):
        g.add_argument(f"--{name}", type=int, default=default)
    g.add_argument("--mixed-packet-p", type=float, default=0.25)
    g.add_argument("--paired-profiles", nargs="+", default=None)
    sh = ssub.add_parser("sheet", help="contact sheet: page 1 of documents under each profile")
    sh.add_argument("dataset")
    sh.add_argument("--docs", nargs="+", required=True)
    sh.add_argument("--profiles", nargs="+", required=True)
    sh.add_argument("--dest", required=True)
    a = ap.parse_args()
    if a.cmd == "run":
        from .pipeline import run_benchmark
        run_benchmark(a.config, a.only, a.bypass_cache, a.repeats)
    elif a.cmd == "evaluate":
        from .evaluate import evaluate_benchmark
        evaluate_benchmark(a.config)
    elif a.cmd == "combined":
        from .report import write_combined
        print(write_combined(a.selection))
    elif a.cmd == "report":
        from .report import write_report
        write_report(a.config)
    elif a.cmd == "synth" and a.synth_cmd == "generate":
        import json
        from .synth.dataset import PAIRED_PROFILES, Plan, generate
        plan = Plan(seed=a.seed, students=a.students, dev=a.dev, eval_familiar=a.eval_familiar,
                    eval_unseen=a.eval_unseen, paired=a.paired, stress=a.stress, workers=a.workers,
                    contact_sheets=a.contact_sheets, mixed_packet_p=a.mixed_packet_p,
                    paired_profiles=tuple(a.paired_profiles or PAIRED_PROFILES))
        print(json.dumps(generate(a.out, plan)["counts"], indent=1))
    elif a.cmd == "synth" and a.synth_cmd == "sheet":
        from pathlib import Path
        from .synth.dataset import contact_sheet
        contact_sheet(Path(a.dataset), a.docs, a.profiles, Path(a.dest))
    elif a.cmd == "serve":
        if a.host not in ("127.0.0.1", "::1", "localhost"):
            sv.error("--host must be a loopback address (127.0.0.1, ::1, or localhost)")
        from pathlib import Path

        import uvicorn
        from . import rules
        from .api import create_app
        from .courses import load_course_configs
        from .extractors.adapters import get_extractor
        from .roster import read_roster
        from .schema import RecordSpec
        from .workflow import build_service
        names = a.extractor or (["fixture"] if a.mode == "fixture" else ["tesseract-labelled"])
        try:
            extractors = [get_extractor(name) for name in names]
        except KeyError as exc:
            sv.error(f"Unknown extractor {exc.args[0]!r}")
        roster = [r for path in a.roster for r in read_roster(path).rows]
        try:
            courses_root = a.courses_root or (Path("institutions") if Path("institutions").is_dir() else None)
            course_configs = load_course_configs(courses_root) if courses_root is not None else None
            service = build_service(a.data_dir, RecordSpec.load(a.spec), extractors,
                                    rules.load_ruleset(a.rules), roster, mode=a.mode,
                                    approval_manifests=a.cloud_approval)
            app = create_app(service, roster, course_configs=course_configs, workspace_home=a.workspace)
        except ValueError as exc:
            sv.error(str(exc))
        print(f"mode={a.mode} extractors={names} rules={a.rules} roster_rows={len(roster)} "
              "INSECURE development authentication (X-Actor header), local only", flush=True)
        uvicorn.run(app, host=a.host, port=a.port)
    elif a.cmd == "model-check":
        from . import modelcheck
        models = tuple(a.models or modelcheck.TARGETS)
        if not set(models) <= set(modelcheck.TARGETS):
            mc.error(f"--models must be among {modelcheck.TARGETS}")
        print(modelcheck.render(modelcheck.run_check(modelcheck.make_clients(), models, probe=not a.no_probe)))
    elif a.cmd == "spend":
        from .runtime import BUDGET_USD, cloud_ledger, spent_usd
        if a.cloud:
            try:
                ledger = cloud_ledger()
            except ValueError as exc:
                spend.error(str(exc))
            if ledger is None:
                spend.error("--cloud requires DUALPATH_LEDGER=dynamodb:<table-name>")
            cloud = float(ledger.spent_usd())
            local_spend = spent_usd()
            print(f"Cloud ${cloud:.4f} + local ${local_spend:.4f} = ${cloud + local_spend:.4f} combined")
        else:
            print(f"${spent_usd():.4f} of ${BUDGET_USD:.2f}")
