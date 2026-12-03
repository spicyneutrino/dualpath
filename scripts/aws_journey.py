"""Drive one counselor journey against the deployed AWS dev app in a real browser (Playwright, headless chromium).

Synthetic data only. Credentials come from an untracked 0600 file written when the test users were provisioned
(default .cache/deploy/test-users.json); nothing secret is printed. Screenshots go to --shots.
Usage: uv run python scripts/aws_journey.py --url https://<api-id>.execute-api.us-east-1.amazonaws.com/
"""
import argparse
import json
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "data/synthetic/aws-demo"
ATTACH = ("Wren Whitlock", ROOT / "docs/pilot/rendered/v1-S0073-2-T3.digital/p001.png")
STANDALONE = ("Kendall Ingram", ROOT / "data/synthetic/v1/variants/S0059-1-C1.typical_scan/pages/p001.png")


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def wait_text(page, text: str, timeout: int = 60000) -> None:
    try:
        page.get_by_text(text).wait_for(timeout=timeout)
    except Exception:
        log(f"waiting for {text!r} failed; status={page.locator('#status').inner_text()!r} "
            f"error={page.locator('#error').inner_text()!r}")
        raise


def sign_in(page, url: str, email: str, password: str) -> None:
    page.goto(url)
    page.get_by_role("button", name="Sign in with Cognito").click()
    page.wait_for_url("**amazoncognito.com/**", timeout=30000)
    page.wait_for_load_state("networkidle")
    page.get_by_label("Email address").fill(email)
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in", exact=True).click()
    try:
        page.wait_for_url(url + "**", timeout=30000)
    except Exception:
        log("still on the sign-in page: " + page.locator("body").inner_text()[:300].replace("\n", " | "))
        raise
    page.locator("#auth-user").wait_for(state="visible", timeout=30000)
    page.wait_for_load_state("networkidle")
    log(f"signed in as {page.locator('#auth-user').inner_text()}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--creds", default=str(ROOT / ".cache/deploy/test-users.json"))
    ap.add_argument("--user", default="counselor-a@example.org")
    ap.add_argument("--shots", default=str(ROOT / ".cache/deploy/journey"))
    ap.add_argument("--year", default=time.strftime("demo-%Y%m%d-%H%M"))
    a = ap.parse_args()
    url = a.url.rstrip("/") + "/"
    creds = json.loads(Path(a.creds).read_text())[a.user]
    shots = Path(a.shots)
    shots.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1400, "height": 1000})
        page.on("console", lambda m: m.type == "error" and problems.append(m.text))
        shot = lambda name: page.screenshot(path=str(shots / f"{name}.png"), full_page=True)  # noqa: E731

        sign_in(page, url, a.user, creds["password"])
        shot("01-signed-in")

        page.locator("#new-cohort-details summary").click()
        school = page.locator("#cohort-school-id")
        assert school.input_value() == creds["school_id"] and not school.is_editable(), "school ID must come from the token"
        page.locator("#cohort-school-name").fill("Synthetic School A")
        page.locator("#cohort-year").fill(a.year)
        page.locator("#cohort-partner").fill("partner-fictional")
        page.get_by_role("button", name="Create cohort").click()
        try:
            page.get_by_text("Cohort ready: Synthetic School A").wait_for(timeout=30000)
        except Exception:
            shot("err-cohort")
            log(f"status={page.locator('#status').inner_text()!r} error={page.locator('#error').inner_text()!r} {problems}")
            raise
        log("cohort created")

        page.set_input_files("#roster-file", str(DEMO / "sis_grade_script.csv"))
        page.get_by_role("button", name="Preview roster import").click()
        page.get_by_text("Import preview: sis_grade_script.csv").wait_for(timeout=30000)
        page.get_by_role("button", name="Confirm import").click()
        wait_text(page, "Roster imported:")
        log(page.locator("#status").inner_text())

        page.set_input_files("#roster-file", str(DEMO / "act_export.csv"))
        page.get_by_role("button", name="Preview roster import").click()
        page.get_by_text("Import preview: act_export.csv").wait_for(timeout=60000)
        shot("02-act-preview")
        ambiguous = page.get_by_text("Ambiguous / name-only matches")
        if ambiguous.count():
            page.get_by_role("button", name="Select top candidate for all").click()
            log("ACT name-only matches reviewed and selected in batch")
        page.get_by_role("button", name="Confirm import").click()
        wait_text(page, "Roster imported:")
        log(page.locator("#status").inner_text())
        shot("03-dashboard")
        rows = page.locator("#case-list tbody tr").count()
        log(f"dashboard rows: {rows}")

        name, image = ATTACH
        page.locator("#student-search").fill(name.split()[-1])
        page.get_by_role("button", name=name).first.click()
        page.locator("#review-content input[type='file']").set_input_files(str(image))
        page.get_by_role("button", name="Attach and process").click()
        log("packet attached; waiting for asynchronous processing")
        deadline = time.time() + 300
        while time.time() < deadline:
            status = page.locator("#case-status").inner_text()
            if status.startswith(("Processed", "Failed", "In review", "Approved")):
                break
            refresh = page.get_by_role("button", name="Check processing status")
            if refresh.count() and refresh.is_enabled():
                refresh.click()
            page.wait_for_timeout(5000)
        log(f"case status: {page.locator('#case-status').inner_text()}")
        shot("04-review")
        body = page.locator("#review-content").inner_text()
        log(f"extracted values shown; nova method present: {'nova' in body.lower()}; roster provenance: "
            f"{'Method roster' in body}")
        expect(page.locator("#extraction-mode")).to_contain_text("REAL EXTRACTION")

        # Correct a value with an audit trail: the transcript's weighted GPA disagreed with the SIS roster.
        row = page.locator("#review-content .field", has=page.get_by_text("Weighted GPA", exact=True)).first
        before = row.locator(".field-value").inner_text()
        row.get_by_role("button", name="Correct").click()
        row.get_by_label("Corrected value").fill("2.4054")
        row.get_by_label("Reason").fill("journey: counselor checked the SIS Grade Script value")
        row.get_by_role("button", name="Save correction").click()
        page.get_by_text("Correction saved.").wait_for(timeout=30000)
        log(f"corrected weighted GPA {before} -> 2.4054")

        # Course participation is tracked separately from packet approval.
        page.get_by_text("Record course lifecycle status").click()
        page.get_by_label("Course ID / name").fill("ENG 1113 (fictional)")
        page.get_by_label("Lifecycle state").select_option("applied")
        page.get_by_label("Reason / evidence").fill("journey: application received")
        page.get_by_role("button", name="Record status").click()
        page.get_by_text("Course participation updated.").wait_for(timeout=30000)
        log("participation recorded: applied")

        rules = page.locator("#review-content").inner_text()
        log(f"rules labelled fictional: {'FICTIONAL' in rules.upper()}")
        approve = page.get_by_role("button", name="Approve", exact=True)
        if approve.is_enabled():
            approve.click()
            page.get_by_text("Case approved.").wait_for(timeout=30000)
        else:
            page.get_by_role("button", name="Override approval").click()
            page.get_by_label("Override note").fill("journey: synthetic packet, remaining items accepted")
            page.get_by_role("button", name="Confirm override").click()
            page.get_by_text("Case approved with an override.").wait_for(timeout=30000)
        log(f"case status: {page.locator('#case-status').inner_text()}")
        pdf = shots / "packet.pdf"
        for attempt in (1, 2):
            page.wait_for_load_state("networkidle")
            try:
                with page.expect_download(timeout=45000) as dl:
                    page.get_by_role("button", name="Packet PDF").click()
                dl.value.save_as(pdf)
                break
            except Exception:
                log(f"PDF download attempt {attempt} failed: error={page.locator('#error').inner_text()!r}")
                if attempt == 2:
                    raise
        log(f"packet PDF exported: {pdf.stat().st_size} bytes, starts {pdf.read_bytes()[:5]!r}")
        page.get_by_role("button", name="Audit trail").click()
        page.locator("#audit-events h3").first.wait_for()
        log("audit kinds: " + ", ".join(dict.fromkeys(page.locator("#audit-events h3").all_inner_texts())))
        page.keyboard.press("Escape")
        shot("05-approved")

        # A standalone packet uploaded into the cohort, then assigned to its roster student in the UI.
        cohort_id = page.locator("#cohort-select").input_value()
        page.get_by_role("button", name="‹ All cases").click()
        page.locator("#upload-cohort").fill(cohort_id)
        page.set_input_files("#packet-file", str(STANDALONE[1]))
        page.get_by_role("button", name="Upload and process").click()
        wait_text(page, "Processing in the background.")
        log("standalone packet uploaded; the case opened while the worker runs")
        wait_text(page, "Packet processed.", timeout=300000)
        log(f"standalone case status: {page.locator('#case-status').inner_text()}")
        page.get_by_role("button", name="‹ All cases").click()
        page.locator("#cohort-select").select_option(cohort_id)
        panel = page.locator("#unmatched-panel")
        panel.get_by_text("Unmatched packets (1)").click()
        panel.get_by_role("button", name="Find matching students").click()
        pick = panel.get_by_label("Matching student")
        try:
            pick.wait_for(timeout=30000)
        except Exception:
            shot("err-unmatched")
            log(f"panel={panel.inner_text()!r} error={page.locator('#error').inner_text()!r}")
            raise
        top = pick.locator("option").first.inner_text()
        log(f"top candidate: {top}")
        assert top.startswith(STANDALONE[0]), "top candidate must be the right student"
        panel.get_by_label("Assignment reason").fill("journey: student ID on the packet matches the SIS roster")
        panel.get_by_role("button", name="Assign packet").click()
        wait_text(page, "Unmatched packet assigned to student.")
        expect(panel).to_be_hidden()
        page.locator("#student-search").fill(STANDALONE[0].split()[-1])
        page.get_by_role("button", name=STANDALONE[0]).first.click()
        page.locator("#case-status").wait_for()
        log(f"{STANDALONE[0]} after assignment: {page.locator('#case-status').inner_text()}")
        page.get_by_role("button", name="Audit trail").click()
        page.locator("#audit-events h3").first.wait_for()
        log("audit kinds: " + ", ".join(dict.fromkeys(page.locator("#audit-events h3").all_inner_texts())))
        page.keyboard.press("Escape")
        shot("06-assigned")

        log(f"console errors: {problems}")
        browser.close()


if __name__ == "__main__":
    main()
