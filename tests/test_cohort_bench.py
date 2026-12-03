import json
import subprocess
import sys
from pathlib import Path


def test_local_cohort_benchmark(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/aws_cohort_bench.py"
    result = subprocess.run([
        sys.executable, str(script), "--local-only", "--students", "40", "--out", str(tmp_path),
    ], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr

    report = json.loads((tmp_path / "report.json").read_text())
    assert report["students"] == 40
    assert report["parity"] == {"compared": False, "differences": []}
    local = report["local"]
    checks = local["results"]
    assert len(set(checks["students"])) == 40
    assert len(checks["ambiguous_candidates"]) == 40
    assert any(len(candidates) == 2 for candidates in checks["ambiguous_candidates"].values())
    assert checks["identity_links"] == {}
    assert checks["pagination"] == {"total": 40, "page_sizes": [25, 15]}
    counts = checks["filter_counts"]
    assert counts["grade_11"] == counts["grade_12"] == 20
    assert counts["status_roster_only"] == counts["without_packet"] == counts["identity_clear"] == 40
    assert counts["with_packet"] == counts["identity_ambiguous"] == 0
    assert local["timings_ms"]["dashboard_all_pages"]["samples"] == 5
    assert "dashboard_all_pages" in (tmp_path / "report.md").read_text()


def test_dry_run_does_not_read_token(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/aws_cohort_bench.py"
    result = subprocess.run([
        sys.executable, str(script), "--dry-run", "--url", "https://example.org",
        "--token", str(tmp_path / "no-token.json"), "--out", str(tmp_path),
    ], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["dry_run"] is True
    assert report["parity"] == {"compared": False, "differences": []}
    assert "local" not in report and "cloud" not in report
