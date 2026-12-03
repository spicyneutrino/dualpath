"""Synthetic SIS Grade Script and ACT roster CSVs for the AWS demo cohort (fictional students from data/synthetic/v1).

The SIS file carries school IDs but no birth dates; the ACT file carries names, birth dates and ACT IDs but no school
IDs, so the ACT import must go through counselor identity review. Output goes to an untracked directory.
Usage: uv run python scripts/aws_demo_data.py [--out data/synthetic/aws-demo] [--students 30]
"""
import argparse
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
V1 = ROOT / "data/synthetic/v1"
# Students whose pages are cloud-approved for Nova Lite (pilot 1); always included.
APPROVED = ["S0073", "S0059", "S0086"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(V1.parent / "aws-demo"))
    ap.add_argument("--students", type=int, default=30)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    gpa = {r["student_id"]: r for r in csv.DictReader((V1 / "rosters/gpa_roster.csv").open())}
    act = {}
    for r in csv.DictReader((V1 / "rosters/act_roster.csv").open()):
        act[r["student_id"]] = r  # latest sitting wins
    ids = APPROVED + [s for s in sorted(gpa) if s not in APPROVED][: a.students - len(APPROVED)]
    students = {s: json.loads((V1 / "students" / f"{s}.json").read_text()) for s in ids}

    with (out / "sis_grade_script.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Bucket", "Student Name", "Student ID", "ADA Grade", "Chrono Grade", "Homeroom", "Script",
                    "Average", "Calc Date", "StudentID"])
        for n, s in enumerate(ids):
            st, g = students[s], gpa[s]
            w.writerow(["Weighted Cumulative GPA", f"{st['last']}, {st['first']}", st["student_number"],
                        g["grade_level"], g["grade_level"], f"HR-{n % 4 + 1}", "Weighted Cumulative GPA",
                        g["weighted_gpa"], "10/22/2026 8:56:53 AM", str(7000 + n)])

    with (out / "act_export.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ACT ID", "Last Name", "First Name", "Middle Initial", "Test Date", "DOB", "ACT composite score",
                    "ACT math score", "ACT science score", "ACT English score", "ACT reading score"])
        for n, s in enumerate(i for i in ids if i in act):
            st, r = students[s], act[s]
            w.writerow([f"ACT9{n:05d}", st["last"], st["first"], st.get("middle") or "", r["test_date"], st["dob"],
                        r["composite"], r["math"], r["science"] or "--", r["english"], r["reading"]])
    print(f"wrote {len(ids)} SIS rows and {sum(1 for i in ids if i in act)} ACT rows to {out}")


if __name__ == "__main__":
    main()
