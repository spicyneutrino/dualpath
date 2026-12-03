"""Benchmark the fictional roster workflow against SQLite and an optional deployed app."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter, sleep
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from dualpath.synth.cohort import CohortStudent, cohort_csvs, cohort_students

ROOT = Path(__file__).resolve().parents[1]
PAGE_SIZE = 25
REPEATS = 5


def request(client, method, path, **kwargs):
    try:
        response = client.request(method, path, **kwargs)
    except httpx.RequestError as exc:
        raise RuntimeError(f"{method} {path} failed ({type(exc).__name__})") from None
    if not response.is_success:
        raise RuntimeError(f"{method} {path} returned HTTP {response.status_code}")
    return response


def dashboard_pages(client, path, filters):
    rows, sizes, seen, totals = [], [], set(), set()
    params = {"limit": PAGE_SIZE, **filters}
    while True:
        response = request(client, "GET", path, params=params)
        page = response.json()
        rows.extend(page)
        sizes.append(len(page))
        if "X-Total-Count" in response.headers:
            totals.add(int(response.headers["X-Total-Count"]))
        cursor = response.headers.get("X-Next-Cursor")
        if cursor is None:
            return rows, sizes, sorted(totals)
        if cursor in seen or len(page) != PAGE_SIZE:
            raise RuntimeError("Dashboard returned an invalid continuation")
        seen.add(cursor)
        params["cursor"] = cursor


def run_cohort(client, academic_year, students: tuple[CohortStudent, ...], csvs, *, remote=False):
    timings = {}
    differences = []

    def timed(label, operation, repeats=1):
        samples = []
        for _ in range(repeats):
            start = perf_counter()
            result = operation()
            samples.append((perf_counter() - start) * 1000)
        timings[label] = {
            "median": round(median(samples), 3), "min": round(min(samples), 3),
            "max": round(max(samples), 3), "samples": repeats,
        }
        return result

    settings = request(client, "GET", "/settings").json()
    cohort = timed("create_cohort", lambda: request(client, "POST", "/cohorts", json={
        "school_id": settings["school_id"] or "fictional-benchmark",
        "school_name": "Fictional Benchmark School", "academic_year": academic_year,
    }).json())
    path = f"/cohorts/{cohort['id']}"
    dashboard = f"{path}/students"

    def preview(kind, data):
        return timed(f"{kind}_preview", lambda: request(
            client, "POST", f"{path}/imports/preview", files={"file": (f"{kind}.csv", data, "text/csv")},
        ).json())

    def confirm(kind, staged, *, create_unmatched):
        return timed(f"{kind}_confirm", lambda: request(
            client, "POST", f"{path}/imports/{staged['preview_id']}/confirm",
            json={"create_unmatched": create_unmatched, "expected_sha256": staged["source_sha256"]},
        ).json())

    sis = confirm("sis", preview("sis", csvs[0]), create_unmatched=True)
    if sis["students_created"] != len(students):
        differences.append("SIS import did not create the expected student count")

    if remote:
        # Wait for the DynamoDB index to see the SIS writes before timing reads.
        for attempt in range(6):
            if len(dashboard_pages(client, dashboard, {})[0]) == len(students):
                break
            if attempt < 5:
                sleep(0.25 * 2**attempt)

    act = preview("act", csvs[1])
    if act["updated_students"]:
        # The two fixtures share names only. A preview proposing an automatic update is unsafe.
        raise RuntimeError("ACT preview proposed an automatic match without a shared identity field")
    receipt = confirm("act", act, create_unmatched=False)
    if (receipt["students_updated"], receipt["students_created"], receipt["ambiguous_count"]) != (0, 0, len(students)):
        differences.append("ACT confirmation did not leave every name-only row pending")
    candidates = {
        item["secondary_key"]: sorted(c["key"] for c in item["candidates"])
        for item in act["ambiguous_matches"]
    }
    ids_by_name = defaultdict(list)
    for student in students:
        ids_by_name[student.first_name, student.last_name].append(student.student_id)
    for student in students:
        key = f"act:{student.act_id.lower()}"
        if not set(ids_by_name[student.first_name, student.last_name]).issubset(candidates.get(key, [])):
            differences.append(f"ACT preview omitted a same-name candidate for {key}")

    first = timed("dashboard_first_page", lambda: request(
        client, "GET", dashboard, params={"limit": PAGE_SIZE},
    ).json(), REPEATS)
    rows, sizes, totals = timed("dashboard_all_pages", lambda: dashboard_pages(client, dashboard, {}), REPEATS)
    student_ids = sorted(row["student_id"] or row["roster_id"] for row in rows)
    expected_ids = sorted(student.student_id for student in students)
    expected_sizes = [min(PAGE_SIZE, len(students) - i) for i in range(0, len(students), PAGE_SIZE)]
    if student_ids != expected_ids or sizes != expected_sizes or totals not in ([], [len(students)]):
        differences.append("Dashboard pagination did not return the expected students and totals")
    if {row["student_id"] for row in first} != {row["student_id"] for row in rows[:PAGE_SIZE]}:
        differences.append("Dashboard first page disagreed with the paginated traversal")

    target = students[0]
    filters = {
        "status_roster_only": ({"status": "roster_only"}, lambda row: row["status"] == "roster_only"),
        "with_packet": ({"has_packet": "true"}, lambda row: row["has_packet"]),
        "without_packet": ({"has_packet": "false"}, lambda row: not row["has_packet"]),
        "grade_11": ({"grade_level": "11"}, lambda row: row["grade_level"] == "11"),
        "grade_12": ({"grade_level": "12"}, lambda row: row["grade_level"] == "12"),
        "identity_ambiguous": ({"ambiguous_identity": "true"}, lambda row: row["ambiguous_identity"]),
        "identity_clear": ({"ambiguous_identity": "false"}, lambda row: not row["ambiguous_identity"]),
        "search_student_id": ({"q": target.student_id}, lambda row: row["student_id"] == target.student_id),
        "search_last_name": ({"q": target.last_name}, lambda row: row["student_id"] in
                             ids_by_name[target.first_name, target.last_name]),
    }
    filtered = {}
    for label, (params, expected) in filters.items():
        found, _, filter_totals = timed(label, lambda: dashboard_pages(client, dashboard, params), REPEATS)
        filtered[label] = sorted(row["student_id"] or row["roster_id"] for row in found)
        if filtered[label] != sorted(row["student_id"] or row["roster_id"] for row in rows if expected(row)):
            differences.append(f"Dashboard returned unexpected rows for {label}")
        if filter_totals not in ([], [len(found)]):
            differences.append(f"Dashboard advertised an unexpected total for {label}")

    # ACT IDs in every summary reveal roster links, including automatic updates that do not store an explicit link.
    links = {row["student_id"]: row["act_id"] for row in rows if row["student_id"] and row["act_id"]}
    case = next((row for row in rows if row["student_id"] == target.student_id), None)
    detail_links = []
    if case is None:
        differences.append("Case detail target was absent from the dashboard")
    else:
        detail = timed("case_detail", lambda: request(client, "GET", f"/cases/{case['case_id']}").json(), REPEATS)
        detail_links = sorted([link["source_kind"], link["linked_key"]] for link in detail["identity_links"])
        if detail["roster_id"] != case["roster_id"] or detail["status"] != case["status"]:
            differences.append("Case detail did not match the dashboard row")
    if links or detail_links:
        differences.append("Name-only ACT matches unexpectedly persisted identity links")
    return {
        "timings_ms": timings, "validation_errors": differences,
        "results": {
            "students": student_ids, "ambiguous_candidates": candidates, "identity_links": links,
            "detail_identity_links": detail_links, "pagination": {"total": len(rows), "page_sizes": sizes},
            "filtered_students": filtered, "filter_counts": {label: len(ids) for label, ids in filtered.items()},
        },
    }


def run_local(academic_year, students, csvs):
    from fastapi.testclient import TestClient

    from dualpath.api import create_app
    from dualpath.cohorts import SqliteCohortStore, SqliteImportPreviewStore
    from dualpath.extractors.adapters import FixtureExtractor
    from dualpath.schema import RecordSpec
    from dualpath.workflow import build_service

    with TemporaryDirectory(prefix="dualpath-cohort-bench-") as tmp:
        spec = RecordSpec.load(ROOT / "schemas/synthetic_packet.yaml")
        service = build_service(tmp, spec, [FixtureExtractor()], mode="fixture")
        db = Path(tmp) / "cohorts.db"
        with closing(service.store), closing(SqliteCohortStore(db)) as cohorts, \
                closing(SqliteImportPreviewStore(db)) as previews:
            app = create_app(service, auth_mode="local_dev", cohort_store=cohorts, preview_store=previews)
            with TestClient(app) as client:
                return run_cohort(client, academic_year, students, csvs)


def write_report(report, path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    local = report.get("local", {}).get("timings_ms", {})
    cloud = report.get("cloud", {}).get("timings_ms", {})
    lines = [
        f"# Fictional cohort benchmark ({report['students']} students)", "",
        "| Operation | SQLite median (ms) | AWS median (ms) |",
        "| --- | ---: | ---: |",
        *(f"| {label} | {local.get(label, {}).get('median', '—')} | {cloud.get(label, {}).get('median', '—')} |"
          for label in dict.fromkeys([*local, *cloud])),
    ]
    lines.extend(["", *report["parity"]["differences"]])
    (path / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="HTTPS base URL of the deployed app")
    parser.add_argument("--token", type=Path, help="JSON file containing an id_token")
    parser.add_argument("--students", type=int, default=300)
    parser.add_argument("--out", type=Path, required=True, help="Directory for report.json and report.md")
    parser.add_argument("--local-only", action="store_true", help="Run only the in-process SQLite benchmark")
    parser.add_argument("--dry-run", action="store_true", help="Generate inputs and reports without API requests")
    args = parser.parse_args()
    if args.students < 1:
        parser.error("--students must be positive")
    token = None
    if not args.local_only and not args.dry_run:
        if not args.url or not args.token:
            parser.error("--url and --token are required for a cloud run")
        url = urlsplit(args.url)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
            parser.error("--url must be an HTTPS base URL")
        try:
            token = json.loads(args.token.read_text(encoding="utf-8"))["id_token"]
            if not isinstance(token, str) or not token.strip() or any(c.isspace() for c in token):
                raise ValueError
        except (KeyError, OSError, ValueError, TypeError):
            parser.error("--token must contain a nonempty id_token")
    students = cohort_students(args.students)
    csvs = cohort_csvs(students)
    year = date.today().year
    academic_year = f"{year}-{year + 1} benchmark {uuid4().hex[:12]}"
    report = {
        "students": args.students, "academic_year": academic_year, "dry_run": args.dry_run,
        "csv_bytes": {"sis": len(csvs[0]), "act": len(csvs[1])},
        "parity": {"compared": False, "differences": []},
    }
    differences = report["parity"]["differences"]
    if not args.dry_run:
        try:
            report["local"] = run_local(academic_year, students, csvs)
            differences.extend(f"SQLite: {error}" for error in report["local"]["validation_errors"])
            if token is not None:
                with httpx.Client(base_url=args.url, headers={"Authorization": f"Bearer {token}"}, timeout=90) as client:
                    report["cloud"] = run_cohort(client, academic_year, students, csvs, remote=True)
                differences.extend(f"AWS: {error}" for error in report["cloud"]["validation_errors"])
                report["parity"]["compared"] = True
                for label, local_result in report["local"]["results"].items():
                    if local_result != report["cloud"]["results"][label]:
                        differences.append(f"SQLite and AWS differ for {label}")
        except RuntimeError as exc:
            differences.append(str(exc))
    write_report(report, args.out)
    if differences:
        print("\n".join(differences), file=sys.stderr)
    else:
        print(f"Wrote {args.out / 'report.json'} and {args.out / 'report.md'}")
    return int(bool(differences))


if __name__ == "__main__":
    raise SystemExit(main())
