"""Browser tests against the real FastAPI server (uvicorn subprocess, loopback, random port).

Needs: the `api` extra, the synthetic dev dataset, Tesseract and a Playwright chromium build already on disk.
Anything missing skips the module; nothing here downloads a browser or touches the network.
"""

import json
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import pymupdf
import pytest

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "data/synthetic/v1"
PACKET = "S0017-clean_scan"
DOB = "fields.student.date_of_birth"

pytest.importorskip("fastapi")
sync_api = pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.skipif(
    not (DATASET / "dataset.json").exists() or shutil.which("tesseract") is None,
    reason="needs the synthetic dataset and tesseract",
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(mode: str, data_dir: Path, rosters: bool = True, *, courses_root: Path | None = None,
           workspace: bool = False):
    port = _free_port()
    command = [sys.executable, "-c", "from dualpath.cli import main; main()", "serve", "--mode", mode,
               "--data-dir", str(data_dir), "--port", str(port)]
    if rosters:
        command += ["--roster", str(DATASET / "rosters/gpa_roster.csv"),
                    "--roster", str(DATASET / "rosters/act_roster.csv")]
    if courses_root is not None:
        command += ["--courses-root", str(courses_root)]
    if workspace:
        command.append("--workspace")
    process = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if process.poll() is not None:
            raise RuntimeError(f"server exited: {process.stdout.read()}")
        try:
            urllib.request.urlopen(f"{url}/cases", timeout=1).read()
            return process, url
        except OSError:
            time.sleep(0.2)
    process.kill()
    raise RuntimeError("server did not start")


@pytest.fixture(scope="module")
def servers(tmp_path_factory):
    started = []
    try:
        for mode in ("real", "fixture"):
            started.append((mode, *_serve(mode, tmp_path_factory.mktemp(f"app-{mode}"))))
        # Like the cloud app: no global roster, so packets match only cohort students.
        started.append(("cohort-only", *_serve("real", tmp_path_factory.mktemp("app-cohort"), rosters=False)))
        yield {mode: url for mode, _, url in started}
    finally:
        for _, process, _ in started:
            process.terminate()
            process.wait(timeout=10)


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            instance = p.chromium.launch()
        except Exception as exc:  # the pinned chromium revision is not installed locally
            pytest.skip(f"chromium unavailable: {str(exc).splitlines()[0]}")
        yield instance
        instance.close()


@pytest.fixture(scope="module")
def packet_pdf(tmp_path_factory):
    from dualpath.workflow import demo_upload
    path = tmp_path_factory.mktemp("upload") / "S0017-demo.pdf"
    path.write_bytes(demo_upload(DATASET, PACKET))
    return path


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1400, "height": 1000})
    page = context.new_page()
    page.problems = []
    page.on("console", lambda m: m.type in ("error", "warning") and page.problems.append(m.text))
    page.on("requestfailed", lambda r: page.problems.append(f"failed {r.url}: {r.failure}")
            if r.failure != "net::ERR_ABORTED" else None)
    yield page
    context.close()


def upload_and_open(page, url, packet_pdf):
    page.goto(url)
    page.set_input_files("#packet-file", packet_pdf)
    page.get_by_role("button", name="Upload and process").click()
    page.get_by_text("Packet processed.").wait_for()
    page.locator("#review-content .field").first.wait_for()


def test_workspace_recovers_unclassified_scan(page, tmp_path):
    expect = sync_api.expect
    proc, url = _serve("real", tmp_path / "scan-recovery", rosters=False, workspace=True,
                       courses_root=ROOT / "examples/courses")
    try:
        with pymupdf.open() as pdf:
            pdf.new_page(width=420, height=160)
            packet = pdf.tobytes()
        upload = page.request.post(f"{url}/cases", multipart={
            "file": {"name": "Synthetic blank scan.pdf", "mimeType": "application/pdf", "buffer": packet},
        })
        assert upload.ok, upload.text()
        case_id = upload.json()["id"]
        path = f"{url}/cases/{case_id}"
        assert page.request.post(f"{path}/process").ok
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(f"{url}/#/case/{case_id}")
        page.get_by_role("button", name="Page 1 for Page 1 could not be classified").click()
        expect(page.get_by_text("No readable text", exact=False)).to_be_visible()
        with page.expect_response(lambda response: "rotation=90" in response.url and response.ok):
            page.get_by_role("button", name="Rotate preview").click()
        page.get_by_text("Identify this page", exact=True).click()
        form = page.get_by_role("form", name="Identify this page")
        form.get_by_label("Document type").select_option("transcript")
        form.get_by_label("Reason for the label").fill("Counselor identified the page type")
        with page.expect_response(lambda response: response.url.endswith("/pages/1/classify")) as submitted:
            form.get_by_role("button", name="Save label and reprocess").click()
        assert submitted.value.ok, submitted.value.text()
        expect(page.get_by_label("Original page")).to_contain_text("Page 1 · Transcript")
        expect(page.get_by_label("Original page")).to_be_focused()
        expect(page.get_by_text("Change page label", exact=True)).to_be_visible()
        expect(page.get_by_text("The packet could not be read.", exact=False).first).to_be_visible()
        assert not page.problems
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def shown(page) -> dict[str, str]:
    """Label -> displayed value for every field row."""
    rows = page.locator("#review-content .field")
    return {rows.nth(i).locator(".field-header").first.inner_text().split("\n")[0]:
            rows.nth(i).locator(".field-value, .metadata").first.inner_text() for i in range(rows.count())}


def ground_truth_value(path: str) -> str:
    folder = DATASET / "packets" / PACKET / "meta.json"
    pages = json.loads(folder.read_text())["pages"]
    transcript = next(p for p in pages if p["packet_page"] == 2)["variant_id"]
    truth = json.loads((DATASET / "variants" / transcript / "ground_truth.json").read_text())
    return truth["fields"][path]["value"]


def test_real_mode_shows_machine_readings_not_ground_truth(servers, page, packet_pdf):
    upload_and_open(page, servers["real"], packet_pdf)
    assert "REAL EXTRACTION" in page.locator("#extraction-mode").inner_text()
    assert "INSECURE LOCAL DEV AUTH" in page.locator(".auth-notice").inner_text()

    # The label parser now reads scalar transcript fields (including GPA), but never backfills unsupported
    # course rows or signatures from ground truth.
    assert page.locator("#review-content .course").count() == 0
    body = page.locator("#review-content").inner_text()
    assert "Missing" in body and "No value" in body
    assert "Conflicting readings" in body
    assert "Method tesseract-labelled" in body
    assert "Method fixture" not in body

    # Blocking issues panel opens automatically and the attention filter narrows fields.
    assert page.locator("#issues").evaluate("el => el.open") is True
    all_count = page.locator("#review-content .field").count()
    page.get_by_role("button", name="Needs attention").click()
    assert page.locator("#review-content .field").count() <= all_count
    page.get_by_role("button", name="All (").click()
    assert page.locator("#review-content .field").count() == all_count
    assert not page.problems


def test_fixture_mode_is_labelled_and_replays_ground_truth(servers, page, packet_pdf):
    upload_and_open(page, servers["fixture"], packet_pdf)
    assert "FIXTURE EXTRACTION" in page.locator("#extraction-mode").inner_text()
    values = page.locator("#review-content .field-value").all_inner_texts()
    assert ground_truth_value("transcript.cumulative_gpa") in values
    assert page.locator("#review-content .course").count() > 0
    assert not page.problems


def test_review_correct_block_override_approve_audit_and_pdfs(servers, page, packet_pdf):
    url = servers["real"]
    upload_and_open(page, url, packet_pdf)

    # Approval is blocked while blocking issues remain.
    assert page.get_by_role("button", name="Approve", exact=True).is_disabled()
    assert "Approval is blocked by" in page.locator("#approval-explanation").inner_text()

    # Correct the conflicting date of birth. The original reading and evidence stay visible.
    dob_row = page.locator("#review-content .field", has=page.get_by_text("Date of birth", exact=True)).first
    original = dob_row.locator(".field-value").inner_text()
    dob_row.get_by_role("button", name="Correct").click()
    dob_row.get_by_label("Corrected value").fill("02/26/2010")
    dob_row.get_by_label("Reason").fill("matches the transcript on page 2")
    dob_row.get_by_role("button", name="Save correction").click()
    page.get_by_text("Correction saved.").wait_for()
    dob_row = page.locator("#review-content .field", has=page.get_by_text("Date of birth", exact=True)).first
    assert dob_row.locator(".field-value").inner_text() == "02/26/2010"
    assert "Corrected · Original value" in dob_row.inner_text()
    assert original in dob_row.inner_text()

    # Other blocking issues remain, so plain approval stays blocked; an override needs a note.
    assert page.get_by_role("button", name="Approve", exact=True).is_disabled()
    page.get_by_role("button", name="Override approval").click()
    page.get_by_label("Override note").fill("synthetic packet, counselor accepts the open items")
    page.get_by_role("button", name="Confirm override").click()
    page.get_by_text("Case approved with an override.").wait_for()
    assert "Approved" in page.locator("#case-status").inner_text()

    # The audit trail lists the whole history.
    page.get_by_role("button", name="Audit trail").click()
    page.locator("#audit-events h3").first.wait_for()
    audit = page.locator("#audit-events").inner_text()
    for kind in ("Upload", "Classify", "Extract", "Reconcile", "Correct", "Approve"):
        assert kind in audit, audit
    assert "matches the transcript on page 2" in audit
    page.keyboard.press("Escape")

    for name in ("Summary PDF", "Packet PDF"):
        href = page.get_by_role("link", name=name).get_attribute("href")
        response = page.request.get(url + href)
        assert response.ok and response.body().startswith(b"%PDF")
        with pymupdf.open(stream=response.body()) as pdf:
            text = " ".join(p.get_text() for p in pdf)
        assert "Packet review approved with override" in text
        assert "Draft, not approved" not in text
        assert "Sample extraction" not in text
    assert not page.problems


def test_roster_first_cohort_import_confirm_attach_and_review(servers, page, packet_pdf, tmp_path):
    url = servers["real"]
    sis_csv = tmp_path / "fictional_sis.csv"
    sis_csv.write_text(
        'Bucket,Student Name,Student ID,ADA Grade,Chrono Grade,Homeroom,Script,Average,Calc Date,StudentID\n'
        'Weighted Cumulative GPA,"Eastwood, Harper",2359154,12,12,HR-1,Weighted Cumulative GPA,3.9100,10/22/2026 8:56:53 AM,7017\n'
        'Weighted Cumulative GPA,"Quintero, Kendall",9001002,11,11,HR-2,Weighted Cumulative GPA,3.4500,10/22/2026 8:56:53 AM,7018\n',
        encoding="utf-8",
    )
    act_csv = tmp_path / "fictional_act.csv"
    act_csv.write_text(
        'ACT ID,Last Name,First Name,Middle Initial,Test Date,DOB,ACT composite score,ACT math score,ACT science score,ACT English score,ACT reading score\n'
        'ACT880017,Eastwood,Harper,M,September 2026,2010-02-26,23,24,--,22,23\n',
        encoding="utf-8",
    )

    page.goto(url)
    # 1. Create a school cohort.
    page.locator("#new-cohort-details summary").click()
    page.locator("#cohort-school-id").fill("hs-copper")
    page.locator("#cohort-school-name").fill("Copper Bend High")
    page.locator("#cohort-year").fill("2026-2027")
    page.locator("#cohort-partner").fill("partner-cc")
    page.get_by_role("button", name="Create cohort").click()
    page.get_by_text("Cohort ready: Copper Bend High").wait_for()

    # 2. Preview & confirm SIS import (2 enrolled students, Roster only).
    page.set_input_files("#roster-file", str(sis_csv))
    page.get_by_role("button", name="Preview roster import").click()
    page.get_by_text("Import preview: fictional_sis.csv").wait_for()
    page.get_by_role("button", name="Confirm import").click()
    page.get_by_text("Roster imported: 2 created, 0 updated.").wait_for()
    assert "Harper Eastwood" in page.locator("#case-list").inner_text()
    assert "Roster only" in page.locator("#case-list").inner_text()

    # 3. Preview ACT import -> name-only match flagged as ambiguous -> counselor confirms link!
    page.set_input_files("#roster-file", str(act_csv))
    page.get_by_role("button", name="Preview roster import").click()
    page.get_by_text("Ambiguous / name-only matches").wait_for()
    link_select = page.locator("#import-preview select").first
    options = link_select.locator("option").all_inner_texts()
    target_opt = next(o for o in options if "Harper Eastwood" in o)
    link_select.select_option(label=target_opt)
    page.get_by_role("button", name="Confirm import").click()
    page.get_by_text("Roster imported: 0 created, 1 updated.").wait_for()

    # 4. Search & open Harper Eastwood -> verify Roster badge -> attach S0017 packet & process!
    page.locator("#student-search").fill("2359154")
    sync_api.expect(page.locator("#case-list tbody tr")).to_have_count(1)
    page.get_by_role("button", name="Harper Eastwood").click()
    page.locator("#review-content").get_by_text("Roster", exact=True).first.wait_for()
    page.locator("#review-content input[type='file']").set_input_files(str(packet_pdf))
    page.get_by_role("button", name="Attach and process").click()
    page.get_by_text("Packet attached and processed.").wait_for(timeout=30000)

    body = page.locator("#review-content").inner_text()
    assert "Method tesseract-labelled" in body
    assert "Method roster" in body

    page.get_by_role("button", name="Audit trail").click()
    page.locator("#audit-events h3").first.wait_for()
    audit = page.locator("#audit-events").inner_text()
    for kind in ("Import roster", "Link identity", "Attach packet", "Extract"):
        assert kind in audit, audit
    assert not page.problems



def test_unmatched_packet_is_assigned_in_the_browser(servers, page, packet_pdf, tmp_path):
    url = servers["cohort-only"]
    sis_csv = tmp_path / "fictional_sis_unmatched.csv"
    sis_csv.write_text(
        'Bucket,Student Name,Student ID,ADA Grade,Chrono Grade,Homeroom,Script,Average,Calc Date,StudentID\n'
        'Weighted Cumulative GPA,"Eastwood, Harper",2359154,12,12,HR-1,Weighted Cumulative GPA,3.9100,10/22/2026 8:56:53 AM,7017\n',
        encoding="utf-8",
    )
    page.goto(url)
    page.locator("#new-cohort-details summary").click()
    page.locator("#cohort-school-id").fill("hs-slate")
    page.locator("#cohort-school-name").fill("Slate Ridge High")
    page.locator("#cohort-year").fill("2026-2027")
    page.get_by_role("button", name="Create cohort").click()
    page.get_by_text("Cohort ready: Slate Ridge High").wait_for()
    cohort_id = page.locator("#cohort-select").input_value()
    page.set_input_files("#roster-file", str(sis_csv))
    page.get_by_role("button", name="Preview roster import").click()
    page.get_by_role("button", name="Confirm import").click()
    page.get_by_text("Roster imported: 1 created, 0 updated.").wait_for()

    # A packet uploaded into the cohort without picking a student lands in the unmatched panel.
    page.locator("#upload-cohort").fill(cohort_id)
    page.set_input_files("#packet-file", packet_pdf)
    page.get_by_role("button", name="Upload and process").click()
    page.get_by_text("Packet processed.").wait_for()
    page.get_by_role("button", name="‹ All cases").click()
    panel = page.locator("#unmatched-panel")
    panel.get_by_text("Unmatched packets (1)").click()
    panel.get_by_role("button", name="Find matching students").click()
    assert panel.get_by_label("Matching student").locator("option").first.inner_text().startswith("Harper Eastwood")
    panel.get_by_role("button", name="Assign packet").click()
    page.get_by_text("Unmatched packet assigned to student.").wait_for()
    sync_api.expect(panel).to_be_hidden()
    assert "Roster only" not in page.locator("#case-list").inner_text()
    assert not page.problems


@pytest.mark.skipif(not (ROOT / "src/dualpath/web/workspace/index.html").is_file(),
                    reason="build the workspace with npm --prefix frontend run build:workspace")
def test_workspace_sign_in_gates_navigation_and_restores_the_requested_view(page, tmp_path):
    proc, url = _serve("fixture", tmp_path / "sign-in", rosters=False, workspace=True)
    cohorts_requested = []
    session_settings = {
        "extraction_mode": "real", "auth_mode": "cognito_jwt", "actor": "fictional-counselor",
        "display_name": "Sample Counselor", "email": "counselor-a@example.org", "school_id": "sample-high",
        "async_processing": False, "presigned_uploads": False,
    }
    settings_status = 200
    students_status = 200
    first_cohort_request = True
    expect = sync_api.expect

    def get_cohorts(route):
        nonlocal first_cohort_request
        cohorts_requested.append(route.request.headers.get("authorization"))
        if first_cohort_request:
            first_cohort_request = False
            route.fulfill(status=503, json={"detail": "Simulated temporary failure"})
        else:
            route.fulfill(json=[{"id": "sample-cohort", "school_name": "Sample High", "academic_year": "2026–27"}])

    try:
        page.route(url + "/auth/config", lambda route: route.fulfill(json={
            "auth_mode": "cognito_jwt", "extraction_mode": "real",
            "cognito": {"authority": url, "client_id": "test-client", "domain": url, "redirect_uri": url + "/"},
        }))
        page.route(url + "/vendor/oidc-client-ts.min.js", lambda route: route.fulfill(
            content_type="application/javascript",
            body="""window.oidc = {
              UserManager: class {
                async getUser() { return null }
                async signinRedirect({ state }) {
                  sessionStorage.setItem('test-return-location', JSON.stringify(state))
                  const outcome = sessionStorage.getItem('test-redirect-outcome')
                  sessionStorage.removeItem('test-redirect-outcome')
                  if (outcome === 'return') return
                  location.assign(outcome === 'deny' ? '/?error=access_denied&state=fixture-state'
                                                    : '/?code=fixture-code&state=fixture-state')
                }
                async signinRedirectCallback() {
                  const state = JSON.parse(sessionStorage.getItem('test-return-location'))
                  if (new URLSearchParams(location.search).has('error')) {
                    throw Object.assign(new Error('callback rejected'), { state })
                  }
                  return { expired: false, id_token: 'fixture-token', state }
                }
                async removeUser() {
                  sessionStorage.removeItem('test-return-location')
                  if (sessionStorage.getItem('test-pause-logout')) {
                    sessionStorage.removeItem('test-pause-logout')
                    await new Promise(resolve => window.addEventListener('test-finish-logout', resolve, { once: true }))
                  }
                }
              },
              InMemoryWebStorage: class {},
              WebStorageStateStore: class {},
            }""",
        ))
        page.route(url + "/settings", lambda route: route.fulfill(status=settings_status, json=session_settings))
        page.route(url + "/cohorts", get_cohorts)
        page.route(url + "/cohorts/sample-cohort/students?*", lambda route: route.fulfill(
            status=students_status, json=[] if students_status == 200 else {"detail": "Unauthorized"},
        ))
        page.route(url + "/logout?*", lambda route: route.fulfill(status=302, headers={"location": "/"}))
        nav = page.get_by_role("navigation", name="Main navigation")
        sign_in = page.get_by_role("button", name="Sign in to DualPath")

        page.goto(url + "/?cohort=sample-cohort#/imports")
        expect(sign_in).to_be_visible()
        expect(nav).to_have_count(0)
        assert not cohorts_requested

        page.evaluate("sessionStorage.setItem('test-redirect-outcome', 'return')")
        sign_in.click()
        expect(sign_in).to_be_enabled()

        page.evaluate("sessionStorage.setItem('test-redirect-outcome', 'deny')")
        sign_in.click()
        expect(page.get_by_role("alert")).to_have_text("Sign-in could not be completed. Try signing in again.")
        expect(page).to_have_url(url + "/?cohort=sample-cohort#/imports")
        expect(nav).to_have_count(0)
        assert not cohorts_requested

        page.keyboard.press("Tab")
        expect(sign_in).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name="DualPath is unavailable")).to_be_visible()
        expect(nav).to_have_count(0)
        page.get_by_role("button", name="Try again").click()
        expect(nav).to_be_visible()
        expect(page.get_by_role("heading", name="Imports", exact=True)).to_be_visible()
        expect(page).to_have_url(url + "/?cohort=sample-cohort#/imports")
        assert cohorts_requested == ["Bearer fixture-token"] * 3

        account = page.get_by_role("button", name="Sample Counselor, account menu")
        account.click()
        expect(page.get_by_text("Signed in as", exact=True)).to_be_visible()
        expect(page.get_by_text("Sample Counselor", exact=True)).to_be_visible()
        expect(page.get_by_text("counselor-a@example.org", exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        expect(account).to_be_focused()

        page.evaluate("sessionStorage.setItem('test-pause-logout', '1')")
        page.get_by_role("button", name="Sample Counselor, account menu").click()
        page.get_by_role("button", name="Sign out").click()
        expect(page.get_by_role("status")).to_have_text("Signing out…")
        expect(sign_in).to_have_count(0)
        expect(nav).to_have_count(0)
        page.evaluate("window.dispatchEvent(new Event('test-finish-logout'))")
        expect(page).to_have_url(url + "/")
        expect(sign_in).to_be_visible()
        page.go_back()
        expect(sign_in).to_be_enabled()
        expect(nav).to_have_count(0)

        students_status = 401
        page.goto(url + "/?cohort=sample-cohort#/imports")
        sign_in.click()
        expect(page.get_by_role("alert")).to_have_text("Your session has ended. Sign in again to continue.")
        expect(nav).to_have_count(0)
        expect(sign_in).to_be_enabled()
        assert cohorts_requested == ["Bearer fixture-token"] * 5

        settings_status = 403
        sign_in.click()
        expect(page.get_by_role("heading", name="School access required")).to_be_visible()
        expect(nav).to_have_count(0)
        page.get_by_role("button", name="Use a different account").click()
        expect(sign_in).to_be_visible()
        expect(nav).to_have_count(0)
        assert cohorts_requested == ["Bearer fixture-token"] * 5
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(not (ROOT / "src/dualpath/web/workspace/index.html").is_file(),
                    reason="build the workspace with npm --prefix frontend run build:workspace")
def test_workspace_counselor_journey(page, packet_pdf, tmp_path):
    from datetime import datetime, timedelta

    proc, url = _serve("fixture", tmp_path / "store", workspace=True, courses_root=ROOT / "examples/courses")
    expect = sync_api.expect
    try:
        page.goto(url + "/#/imports")
        page.get_by_text("Create a cohort", exact=True).click()
        page.get_by_label("School ID (required)").fill("sample-high")
        page.get_by_label("School name (required)").fill("Sample High School")
        page.get_by_label("Academic year (required)").fill("2026–27")
        page.get_by_label("Partner institution ID").fill("example-cc")
        page.get_by_role("button", name="Create cohort", exact=True).click()
        roster = (
            "Bucket,Student Name,Student ID,ADA Grade,Chrono Grade,Homeroom,Script,Average,Calc Date,StudentID\n"
            'Weighted Cumulative GPA,"Eastwood, Harper",2359154,12,12,HR-1,Weighted Cumulative GPA,3.9100,10/22/2026 8:56:53 AM,7017\n'
        )
        page.get_by_label("SIS Grade Script or ACT Roster (required)").set_input_files({
            "name": "fictional_sis.csv", "mimeType": "text/csv", "buffer": roster.encode(),
        })
        page.get_by_role("button", name="Preview roster import").click()
        expect(page.get_by_label("Rows without a match or confirmed link (required)")).to_have_count(0)
        page.get_by_role("button", name="Confirm import").click()
        expect(page.get_by_text("fictional_sis.csv", exact=True)).to_be_visible()
        page.goto(url + "/#/queue")
        page.wait_for_url("**/?cohort=*#/queue")
        page.set_viewport_size({"width": 1024, "height": 800})
        page.locator(".queue-ledger").get_by_role("button", name="Missing packet", exact=False).click()
        student_link = page.get_by_role("link", name="Harper Eastwood", exact=False).and_(page.locator(".queue-row-link"))
        student_link.focus()
        page.set_viewport_size({"width": 1023, "height": 800})
        expect(student_link).to_be_focused()
        page.set_viewport_size({"width": 1400, "height": 1000})
        expect(student_link).to_be_focused()
        student_link.click()
        expect(page.get_by_role("heading", name="Harper Eastwood", exact=True)).to_be_focused()
        expect(page.get_by_role("heading", name="No packet yet")).to_be_visible()
        expect(page.get_by_role("heading", name="Course placement")).to_have_count(0)
        page.set_viewport_size({"width": 1440, "height": 900})
        navigation = page.get_by_role("navigation", name="Main navigation")
        expect(navigation.get_by_role("link")).to_have_text(["Queue", "Groups", "Follow-ups", "Imports"])
        student = page.locator('#case-students [aria-current="page"]')
        expect(student).to_have_accessible_name("Harper Eastwood, No packet attached")
        expect(page.get_by_role("heading", name="Documents")).to_have_count(0)
        dialog = page.get_by_role("dialog")
        page.set_viewport_size({"width": 1400, "height": 1000})
        page.get_by_role("button", name="Attach packet", exact=True).first.click()
        dialog.locator('input[type="file"]').set_input_files(str(packet_pdf))
        dialog.get_by_role("button", name="Attach packet", exact=True).click()
        expect(dialog).to_be_hidden()
        page.get_by_role("button", name="Process packet", exact=True).first.click()
        dialog.get_by_role("button", name="Process packet", exact=True).click()
        expect(dialog).to_be_hidden(timeout=20000)
        expect(page.get_by_text("Fictional course eligibility for tests and demos.", exact=True)).to_be_visible()
        case_path = urlparse(page.url).fragment.replace("/case/", "/cases/", 1)
        case_url = url + case_path

        def processing_case(route):
            response = route.fetch()
            route.fulfill(response=response, json={**response.json(), "status": "processing"})

        page.route(case_url, processing_case)
        page.reload()
        expect(page.get_by_role("heading", name="Processing packet")).to_be_visible()
        expect(page.get_by_role("heading", name="Course placement")).to_have_count(0)
        expect(page.get_by_role("heading", name="Program requirements")).to_have_count(0)
        page.unroute(case_url, processing_case)
        expect(page.get_by_role("heading", name="Course placement")).to_be_visible(timeout=10000)
        expect(page.get_by_role("heading", name="Program requirements")).to_be_visible()
        course = page.get_by_role("button", name="Course details for", exact=False).first
        course.click()
        expect(dialog.get_by_role("columnheader", name="On file")).to_be_visible()
        page.keyboard.press("Escape")
        expect(course).to_be_focused()
        shared_rules = page.get_by_role("button", name="View shared rules")
        shared_rules.click()
        expect(dialog.get_by_role("heading", name="Shared course and program rules")).to_be_visible()
        expect(dialog.get_by_role("heading", name="Academic requirements")).to_be_visible()
        page.keyboard.press("Escape")
        expect(shared_rules).to_be_focused()
        page.get_by_role("button", name="View documents").click()
        source = page.get_by_role("heading", name="Documents")
        expect(source).to_be_visible()
        expect(page.locator(".case-source-pane img")).to_be_visible()
        page.keyboard.press("Escape")
        expect(source).to_be_hidden()
        expect(page.get_by_role("button", name="View documents")).to_be_focused()
        student = page.locator('#case-students [aria-current="page"]')
        student.focus()
        page.set_viewport_size({"width": 1279, "height": 800})
        expect(page.get_by_role("button", name="Students", exact=True)).to_be_focused()
        page.set_viewport_size({"width": 1280, "height": 800})
        expect(student).to_be_focused()
        page.get_by_role("button", name="View documents").click()
        expect(student).to_be_hidden()
        page.set_viewport_size({"width": 1440, "height": 900})
        expect(student).to_be_visible()
        expect(page.get_by_role("combobox", name="Original page")).to_be_focused()
        page.set_viewport_size({"width": 390, "height": 844})
        page.get_by_role("button", name="Students", exact=True).click()
        expect(student).to_be_focused()
        page.get_by_role("button", name="Students", exact=True).click()
        expect(student).to_be_hidden()
        page.get_by_role("button", name="View documents").click()
        sheet = page.get_by_role("dialog", name="Documents")
        expect(sheet.locator("img")).to_be_visible()
        expect(sheet.get_by_text("On this page", exact=True)).to_have_count(0)
        sheet.get_by_role("button", name="View extracted info").click()
        values = page.get_by_role("dialog", name="Extracted values")
        expect(values).to_be_visible()
        original = values.get_by_role("region", name="Original scan")
        expect(original).to_be_hidden()
        values.get_by_role("button", name="Show original").click()
        expect(original).to_be_visible()
        expect(values.get_by_role("button", name="Original", exact=True)).to_have_attribute("aria-pressed", "true")
        values.get_by_role("button", name="Values", exact=True).click()
        expect(original).to_be_hidden()
        values.get_by_role("button", name="Original", exact=True).click()
        expect(original).to_be_visible()
        values.get_by_role("button", name="Values", exact=True).click()
        first_source = values.get_by_role("button", name="Page 1 for First name", exact=True)
        first_source.click()
        expect(original.get_by_role("combobox", name="Original page")).to_have_value("1")
        values.get_by_role("button", name="Values", exact=True).click()
        expect(first_source).to_be_focused()
        assert values.evaluate("(el) => el.scrollWidth <= el.clientWidth")
        page.keyboard.press("Escape")
        expect(values).to_be_hidden()
        expect(sheet.get_by_role("button", name="View extracted info")).to_be_focused()
        page.keyboard.press("Escape")
        expect(sheet).to_be_hidden()
        expect(page.get_by_role("button", name="View documents")).to_be_focused()
        page.set_viewport_size({"width": 1440, "height": 900})
        page.get_by_role("link", name="Queue", exact=True).click()
        page.get_by_role("link", name="Review blockers: Harper Eastwood", exact=True).click()
        blockers = page.get_by_role("button", name="Hide blockers", exact=True)
        expect(blockers).to_have_attribute("aria-expanded", "true")
        focused_correction = page.get_by_role("button", name="Review and correct Date of birth", exact=True)
        focused_correction.click()
        expect(values.get_by_role("textbox", name="Date of birth", exact=True)).to_be_focused()
        expect(values.get_by_role("textbox", name="First name", exact=True)).to_have_count(0)
        expect(values.get_by_role("region", name="Original scan").locator("img")).to_be_visible()
        values.get_by_role("button", name="Show all fields", exact=True).click()
        expect(values.get_by_role("searchbox", name="Find a field")).to_be_focused()
        page.keyboard.press("Escape")
        expect(focused_correction).to_be_focused()
        blockers.click()
        expect(focused_correction).to_be_hidden()
        page.locator(".case-record-pane").evaluate("pane => { pane.scrollTop = pane.scrollHeight }")
        page.locator(".case-header").get_by_role("button", name="Review blockers", exact=True).click()
        expect(blockers).to_be_focused()
        expect(focused_correction).to_be_visible()
        # Return to the regular case route for the existing value-review assertions.
        page.goto(page.url.removesuffix("/blockers"))
        page.get_by_role("button", name="View extracted info").click()
        expect(values).to_be_visible()
        original = values.get_by_role("region", name="Original scan")
        expect(original).to_be_hidden()
        filters = values.get_by_role("group", name="Value filter")
        expect(filters.get_by_role("button", name="All fields", exact=True)).to_be_visible()
        attention = filters.get_by_role("button", name="Needs attention", exact=True)
        attention.click()
        expect(values.get_by_role("textbox", name="First name", exact=True)).to_be_hidden()
        expect(values.get_by_role("textbox", name="Date of birth", exact=True)).to_be_visible()
        filters.get_by_role("button", name="All fields", exact=True).click()
        field_search = values.get_by_role("searchbox", name="Find a field")
        field_search.fill("algebra ii")
        expect(values.get_by_role("textbox", name="Algebra II · Final · 2025–2026", exact=True)).to_have_value("80")
        expect(values.get_by_role("textbox", name="Algebra II · Final · 2026–2027", exact=True)).to_have_value("")
        field_search.fill("first name")
        first_name = values.get_by_role("textbox", name="First name", exact=True)
        expect(first_name).to_have_value("Harper")
        first_row = values.locator("li").filter(has=page.get_by_role("textbox", name="First name", exact=True))
        expect(first_row.get_by_role("button", name="Page 1 for First name")).to_have_count(1)
        expect(first_row.get_by_role("button", name="Page 2 for First name")).to_have_count(1)
        expect(first_row.get_by_role("button", name="Page 3 for First name")).to_have_count(1)
        assert first_row.get_by_role("button", name="Page ", exact=False).evaluate_all(
            "(buttons) => buttons.map(button => button.getAttribute('aria-label'))"
        ) == ["Page 1 for First name", "Page 2 for First name", "Page 3 for First name"]
        first_name.clear()
        expect(first_name).to_have_attribute("placeholder", "Harper")
        first_name.fill("Harper-Jane")
        values.get_by_label("Reason for change").fill("Draft only")
        field_search.press("Enter")
        expect(values.get_by_text("1 unsaved change", exact=True)).to_be_visible()
        case_url = url + "/cases/" + page.url.rsplit("/", 1)[1]
        assert page.request.get(case_url).json()["values"]["fields.student.first_name"]["raw"] == "Harper"
        first_name.press("Escape")
        keep_editing = values.get_by_role("button", name="Keep editing")
        expect(keep_editing).to_be_focused()
        keep_editing.press("Enter")
        expect(first_name).to_be_focused()
        expect(first_name).to_have_value("Harper-Jane")
        values.get_by_role("button", name="Restore First name").click()
        expect(first_name).to_have_value("Harper")
        field_search.fill("date of birth")
        dob = values.get_by_role("textbox", name="Date of birth", exact=False)
        previous_dob = dob.input_value()
        dob.fill("02/27/2010")
        evidence = values.get_by_role("button", name="Field evidence for Date of birth", exact=True)
        expect(evidence).to_have_attribute("aria-expanded", "false")
        evidence.click()
        expect(evidence).to_have_attribute("aria-expanded", "true")
        expect(values.get_by_role("list", name="Alternative readings")).to_have_count(1)
        values.get_by_role("button", name="Show original").click()
        expect(original.locator("img")).to_be_visible()
        page_select = original.get_by_role("combobox", name="Original page")
        options = page_select.locator("option").all_inner_texts()
        assert len(options) == 3
        assert [option.split(" · ")[0] for option in options] == ["Page 1", "Page 2", "Page 3"]
        assert options[1] == "Page 2 · Transcript"
        page_select.select_option("3")
        values.get_by_role("button", name="Hide original").click()
        values.get_by_role("button", name="Show original").click()
        expect(page_select).to_have_value("3")
        page_select.select_option(label="Page 2 · Transcript")
        expect(original.get_by_text("On this page", exact=True)).to_have_count(0)
        expect(dob).to_have_value("02/27/2010")
        assert dob.bounding_box()["x"] < original.bounding_box()["x"]
        field_search.fill("city")
        city = values.get_by_role("textbox", name="City", exact=True)
        city.fill("Copper Bend")
        field_search.clear()
        values.get_by_label("Reason for change").fill("Demo transcription correction")
        page.route(case_url, lambda route: route.fulfill(status=200, body="temporary invalid JSON"), times=1)
        values.get_by_role("button", name="Save changes").click()
        expect(values.get_by_text("2 corrections saved", exact=True)).to_be_visible()
        expect(values.get_by_role("alert")).to_contain_text("Could not refresh the case")
        expect(dob).to_have_value("02/27/2010")
        expect(city).to_have_value("Copper Bend")
        values.get_by_role("button", name="Retry refresh").click()
        expect(values.get_by_role("alert")).to_be_hidden()
        expect(dob).to_be_editable()
        expect(dob).to_have_value("02/27/2010")
        expect(city).to_have_value("Copper Bend")
        corrections = [event for event in page.request.get(case_url + "/audit").json()
                       if event["kind"] == "correct" and event["reason"] == "Demo transcription correction"]
        assert len(corrections) == 2 and all(not event["evidence"] for event in corrections)
        evidence = values.get_by_role("button", name="Field evidence for Date of birth", exact=True)
        if evidence.get_attribute("aria-expanded") == "false":
            evidence.click()
        expect(values.get_by_text(f"Original value · {previous_dob}", exact=True)).to_be_visible()
        expect(values.get_by_role("list", name="Alternative readings")).to_have_count(1)
        page.keyboard.press("Escape")
        expect(values).to_be_hidden()
        expect(page.get_by_role("button", name="View extracted info")).to_be_focused()
        page.get_by_role("button", name="Override approval", exact=True).click()
        dialog.get_by_label("Override note").fill("Reviewer confirmed the fictional packet")
        dialog.get_by_role("button", name="Confirm override").click()
        expect(dialog).to_be_hidden()
        expect(page.locator("#case-decision-title")).to_have_text("Approved")
        expect(page.locator("#case-decision-title")).to_be_focused()
        page.get_by_role("button", name="Audit trail", exact=True).click()
        expect(dialog.get_by_text("Reviewer confirmed the fictional packet", exact=True)).to_be_visible()
        expect(dialog.get_by_text("Demo transcription correction", exact=True)).to_have_count(2)
        expect(dialog.get_by_text("New value · Copper Bend", exact=True)).to_be_visible()
        expect(dialog.get_by_text("New value · 02/27/2010", exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        with page.expect_download() as downloaded:
            page.get_by_role("button", name="Summary PDF", exact=True).click()
        assert downloaded.value.path().read_bytes().startswith(b"%PDF")
        page.get_by_role("button", name="Reopen for review", exact=True).click()
        dialog.get_by_label("Reason").fill("Check the follow-up workflow")
        dialog.get_by_role("button", name="Reopen for review", exact=True).click()
        expect(dialog).to_be_hidden()
        page.get_by_role("button", name="Snooze", exact=True).click()
        dialog.get_by_label("Date and time").fill((datetime.now() + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M"))
        dialog.get_by_role("button", name="Snooze", exact=True).click()
        expect(dialog).to_be_hidden()
        page.get_by_role("link", name="Follow-ups", exact=True).click()
        expect(page.get_by_role("link", name="Harper Eastwood", exact=True)).to_be_visible()
        other = page.request.post(url + "/cohorts", data={
            "id": "other-cohort", "school_id": "sample-high", "school_name": "Sample High School", "academic_year": "2025–26",
        })
        assert other.ok
        page.reload()
        expect(page.get_by_role("button", name="Cohort, Sample High School / 2026–27")).to_be_visible()
        expect(page.get_by_role("link", name="Harper Eastwood", exact=True)).to_be_visible()
        page.get_by_role("button", name="Clear follow-up for Harper Eastwood", exact=True).click()
        expect(page.get_by_text("No follow-ups are scheduled for this cohort.", exact=False)).to_be_visible()
        page.get_by_role("link", name="Queue", exact=True).click()
        page.get_by_role("checkbox", name="Select Harper Eastwood").check()
        bulk = page.get_by_role("form", name="Selected cases")
        bulk.get_by_label("Due date and time").fill((datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"))
        bulk.get_by_role("button", name="Schedule", exact=True).click()
        expect(page.get_by_text("Scheduled 1 of 1.", exact=True)).to_be_visible()
        page.get_by_role("link", name="Follow-ups", exact=True).click()
        expect(page.get_by_role("link", name="Harper Eastwood", exact=True)).to_be_visible()
        case_link = page.get_by_role("link", name="Harper Eastwood", exact=True).get_attribute("href")
        page.get_by_role("button", name="Cohort, Sample High School / 2026–27").click()
        page.get_by_role("menuitemradio", name="Sample High School / 2025–26").click()
        expect(page.get_by_role("button", name="Cohort, Sample High School / 2025–26")).to_be_visible()
        page.evaluate("href => { location.hash = href }", case_link)
        expect(page.get_by_role("heading", name="Harper Eastwood", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Cohort, Sample High School / 2026–27")).to_be_visible()
        expect(page.locator('#case-students [aria-current="page"]')).to_contain_text("Harper Eastwood")
        assert not page.problems
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.parametrize("surface", ["queue", "groups"])
@pytest.mark.skipif(not (ROOT / "src/dualpath/web/workspace/index.html").is_file(),
                    reason="build the workspace with npm --prefix frontend run build:workspace")
def test_workspace_bulk_follow_ups_keep_existing_by_default(page, tmp_path, surface):
    from datetime import datetime, timedelta, timezone

    proc, url = _serve("fixture", tmp_path / "bulk-follow-up", workspace=True)
    expect = sync_api.expect
    try:
        cohort = page.request.post(url + "/cohorts", data={
            "school_id": "sample-high", "school_name": "Sample High", "academic_year": "2026-27",
        })
        assert cohort.ok
        cohort_id = cohort.json()["id"]
        path = f"{url}/cohorts/{cohort_id}"
        riley_ada_grade = 11 if surface == "queue" else 12
        roster = (
            "Bucket,Student Name,Student ID,ADA Grade,Chrono Grade,Homeroom,Script,Average,Calc Date,StudentID\n"
            'Weighted Cumulative GPA,"Eastwood, Harper",2359154,12,12,HR-1,Weighted Cumulative GPA,3.9,10/22/2026,7017\n'
            f'Weighted Cumulative GPA,"Chen, Riley",2359155,{riley_ada_grade},12,HR-1,Weighted Cumulative GPA,3.8,10/22/2026,7018\n'
        )
        if surface == "groups":
            roster += 'Weighted Cumulative GPA,"Vale, Rowan",2359156,11,11,HR-1,Weighted Cumulative GPA,3.8,10/22/2026,7019\n'
        preview = page.request.post(path + "/imports/preview", multipart={
            "file": {"name": "invented.csv", "mimeType": "text/csv", "buffer": roster.encode()},
        })
        assert preview.ok
        assert page.request.post(path + f"/imports/{preview.json()['preview_id']}/confirm", data={}).ok
        rows = {row["student_name"]: row["case_id"] for row in page.request.get(path + "/students").json()}
        harper = f"{url}/cases/{rows['Harper Eastwood']}"
        riley = f"{url}/cases/{rows['Riley Chen']}"
        due = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        prior = page.request.post(harper + "/follow-up", data={
            "kind": "reminder", "due_at": due, "note": "Call family about signature",
        }).json()["follow_up"]

        if surface == "queue":
            page.set_viewport_size({"width": 390, "height": 844})
        page.goto(url + f"/?cohort={cohort_id}#/" + ("queue" if surface == "queue" else "groups/grade%3A12"))
        missing = page.locator(".queue-ledger").get_by_role("button", name="Missing packet", exact=False)
        expect(missing).to_be_visible()
        if surface == "queue":
            filters = page.locator(".workspace-filters")
            expect(missing).to_have_attribute("aria-expanded", "false")
            filters.get_by_role("button", name="Missing packet", exact=False).click()
            expect(missing).to_have_attribute("aria-expanded", "true")
            filters.get_by_role("button", name="All students", exact=False).click()
            expect(missing).to_have_attribute("aria-expanded", "false")
        if missing.get_attribute("aria-expanded") == "false":
            missing.click()
        first = page.get_by_role("checkbox", name="Select Harper Eastwood")
        second = page.get_by_role("checkbox", name="Select Riley Chen")
        second_top = second.bounding_box()["y"]
        first.check()
        if surface == "groups":
            assert second.bounding_box()["y"] == second_top
        second.check()

        if surface == "groups":
            scheduler = page.get_by_role("button", name="Schedule follow-ups", exact=True)
            student_row = page.get_by_role("link", name="Harper Eastwood", exact=True, include_hidden=True)
            expect(student_row).to_be_in_viewport()
            top = student_row.bounding_box()["y"]
            scheduler.click()
            dialog = page.get_by_role("dialog", name="Schedule follow-ups")
            expect(dialog).to_be_visible()
            assert student_row.bounding_box()["y"] == top
            page.keyboard.press("Escape")
            expect(dialog).to_be_hidden()
            expect(scheduler).to_be_focused()
            page.set_viewport_size({"width": 390, "height": 568})
            scheduler.click()
            expect(dialog.get_by_role("button", name="Schedule selected")).to_be_in_viewport()
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            page.set_viewport_size({"width": 320, "height": 568})
            expect(dialog.get_by_role("button", name="Schedule selected")).to_be_in_viewport()
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            page.get_by_label("Note (optional)").fill("First batch only")
        else:
            toggle = page.get_by_role("button", name="Follow-up", exact=True)
            expect(toggle).to_be_in_viewport()
            toggle.click()
        policy = page.get_by_role("combobox", name="1 selected case has a follow-up")
        expect(policy).to_have_value("keep")
        date = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M")
        page.get_by_label("Due date and time").fill(date)
        page.get_by_role("button", name="Schedule" if surface == "queue" else "Schedule selected", exact=True).click()
        expect(page.get_by_text("Kept 1 existing follow-up.", exact=False)).to_be_visible()
        assert page.request.get(harper).json()["follow_up"] == prior
        assert page.request.get(riley).json()["follow_up"] is not None

        first.check()
        if surface == "groups":
            expect(dialog).to_be_hidden()
            scheduler.click()
            expect(page.get_by_label("Due date and time")).to_have_value("")
            expect(page.get_by_label("Note (optional)")).to_have_value("")
        else:
            toggle = page.get_by_role("button", name="Follow-up", exact=True)
            expect(toggle).to_be_in_viewport()
            toggle.click()
        expect(policy).to_have_value("keep")
        policy.select_option("replace")
        confirm_replace = page.get_by_role("checkbox", name="Replace 1 existing follow-up")
        confirm_replace.check()
        page.get_by_label("Due date and time").fill(date)
        newer = page.request.post(harper + "/follow-up", data={
            "kind": "reminder", "due_at": (datetime.now(timezone.utc) + timedelta(days=4)).isoformat(),
            "note": "New reminder from another counselor",
        }).json()["follow_up"]
        submit = page.get_by_role("button", name="Schedule" if surface == "queue" else "Schedule selected", exact=True)
        submit.click()
        expect(page.get_by_role("alert").filter(has_text="The follow-up changed")).to_be_visible()
        expect(policy).to_have_value("keep")
        expect(page.locator(".bulk-follow-up-dates time")).to_have_attribute("datetime", newer["due_at"])
        assert page.request.get(harper).json()["follow_up"] == newer
        policy.select_option("replace")
        expect(confirm_replace).not_to_be_checked()
        confirm_replace.check()
        with page.expect_response(lambda response: response.url == harper + "/follow-up"
                                  and response.request.method == "POST") as response:
            page.get_by_role("button", name="Schedule" if surface == "queue" else "Schedule selected", exact=True).click()
        assert response.value.ok
        updated = response.value.json()["follow_up"]
        assert updated["due_at"] != prior["due_at"]
        assert updated["note"] == newer["note"]
        if surface == "groups":
            expect(dialog).to_be_hidden()
            expect(page.get_by_role("heading", name="Students", exact=True)).to_be_focused()
            first.check()
            scheduler.click()
            page.get_by_label("Due date and time").fill(date)
            page.get_by_label("Note (optional)").fill("Grade 12 draft")
            page.keyboard.press("Escape")
            expect(dialog).to_be_hidden()
            page.evaluate("location.hash = '#/groups/grade%3A11'")
            page.get_by_role("checkbox", name="Select Rowan Vale").check()
            scheduler.click()
            expect(page.get_by_label("Due date and time")).to_have_value("")
            expect(page.get_by_label("Note (optional)")).to_have_value("")
        if surface == "queue":
            page.goto(url + f"/?cohort={cohort_id}#/case/{rows['Riley Chen']}")
            page.get_by_role("button", name="Show the open issue", exact=True).click()
            expect(page.locator("#case-issues")).to_have_attribute("open", "")
            expect(page.locator("#case-issues > summary")).to_be_focused()
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(not (ROOT / "src/dualpath/web/workspace/index.html").is_file(),
                    reason="build the workspace with npm --prefix frontend run build:workspace")
def test_workspace_roster_confirmation_refreshes_unmatched_packets(page, tmp_path):
    proc, url = _serve("fixture", tmp_path / "unmatched-refresh", workspace=True, courses_root=ROOT / "examples/courses")
    expect = sync_api.expect
    confirmed = False
    fail_refresh = False
    hold_refresh = False
    held_routes = []
    unmatched_reads = 0

    def unmatched(route):
        nonlocal unmatched_reads
        path = route.request.url.split("?", 1)[0]
        if hold_refresh and route.request.method == "GET" and (path.endswith("/cohorts") or "/students" in path):
            held_routes.append(route)
        elif path.endswith("/packets/unmatched"):
            unmatched_reads += 1
            if fail_refresh:
                route.abort()
            else:
                route.fulfill(json=[] if confirmed else [{
                    "case_id": "unmatched-case",
                    "filename": "unmatched.png",
                    "student_name": "Unknown student",
                    "status": "uploaded",
                }])
        else:
            route.continue_()

    try:
        page.route("**/*", unmatched)
        page.goto(url + "/#/imports")
        page.get_by_text("Create a cohort", exact=True).click()
        page.get_by_label("School ID (required)").fill("sample-high")
        page.get_by_label("School name (required)").fill("Sample High School")
        page.get_by_label("Academic year (required)").fill("2026-27")
        page.get_by_role("button", name="Create cohort", exact=True).click()
        expect(page.get_by_text("1 unmatched", exact=True)).to_be_visible()
        page.wait_for_load_state("networkidle")
        unmatched_reads = 0

        roster = (
            "Bucket,Student Name,Student ID,ADA Grade,Chrono Grade,Homeroom,Script,Average,Calc Date,StudentID\n"
            'Weighted Cumulative GPA,"Eastwood, Harper",2359154,12,12,HR-1,Weighted Cumulative GPA,3.9100,10/22/2026 8:56:53 AM,7017\n'
        )
        page.get_by_label("SIS Grade Script or ACT Roster (required)").set_input_files({
            "name": "fictional_sis.csv", "mimeType": "text/csv", "buffer": roster.encode(),
        })
        page.get_by_role("button", name="Preview roster import").click()
        expect(page.get_by_label("Rows without a match or confirmed link (required)")).to_have_count(0)
        hold_refresh = True
        with page.expect_response(lambda response: response.request.method == "POST"
                                  and "/imports/" in response.url and response.url.endswith("/confirm")) as response:
            page.get_by_role("button", name="Confirm import", exact=True).click()
        assert response.value.ok
        confirmed = True
        expect(page.get_by_text("Import confirmed.", exact=False)).to_be_visible()
        expect(page.get_by_text("No unmatched packets in this cohort.", exact=True)).to_be_visible()
        expect(page.locator(".stat-strip > div").filter(has_text="Unmatched").locator("dd")).to_have_text("0Needs assignment")
        assert unmatched_reads >= 1

        recent = page.locator("section.imports-panel").filter(has=page.locator("#recent-imports"))
        expect(recent.get_by_text("Import history is refreshing.", exact=True)).to_be_visible()
        expect(page.locator(".stat-strip > div").filter(has_text="Roster students").locator("dd")).to_have_text("Loading…Linked to a roster")
        expect(page.locator(".stat-strip > div").filter(has_text="Cases with blockers").locator("dd")).to_have_text("Loading…Refreshing…")
        expect(recent.get_by_text("No confirmed imports for this cohort.", exact=True)).to_have_count(0)
        hold_refresh = False
        for route in held_routes:
            if route.request.url.split("?", 1)[0].endswith("/cohorts"):
                route.abort()
            else:
                route.continue_()
        held_routes.clear()

        retry_cohorts = page.get_by_role("button", name="Retry cohort data", exact=True)
        expect(retry_cohorts).to_be_visible()
        expect(recent.get_by_text("Import history is unavailable until cohort data refreshes.", exact=True)).to_be_visible()
        expect(recent.get_by_text("No confirmed imports for this cohort.", exact=True)).to_have_count(0)

        page.get_by_role("button", name="Cohort, Sample High School / 2026-27", exact=True).click()
        page.get_by_role("menuitemradio", name="Standalone cases", exact=True).click()
        page.get_by_role("link", name="Imports", exact=True).click()
        expect(page.get_by_role("heading", name="Imports", exact=True)).to_be_visible()
        cohort_button = page.get_by_role("button", name="Cohort, Standalone cases", exact=True)
        cohort_button.focus()
        page.keyboard.press("Enter")
        expect(cohort_button).to_have_attribute("aria-expanded", "true")
        page.get_by_role("menuitemradio", name="Sample High School / 2026-27", exact=True).evaluate("element => element.click()")
        page.get_by_role("link", name="Imports", exact=True).click()
        expect(retry_cohorts).to_be_hidden()
        expect(recent.get_by_text("fictional_sis.csv", exact=True).first).to_be_visible()

        fail_refresh = True
        page.get_by_label("SIS Grade Script or ACT Roster (required)").set_input_files({
            "name": "fictional_sis.csv", "mimeType": "text/csv", "buffer": roster.encode(),
        })
        page.get_by_role("button", name="Preview roster import").click()
        with page.expect_response(lambda response: response.request.method == "POST"
                                  and "/imports/" in response.url and response.url.endswith("/confirm")) as response:
            page.get_by_role("button", name="Confirm import", exact=True).click()
        assert response.value.ok
        panel = page.locator("section.imports-panel").filter(has=page.locator("#unmatched"))
        expect(panel.get_by_role("alert")).to_be_visible()
        expect(page.get_by_text("No unmatched packets in this cohort.", exact=True)).to_have_count(0)
        expect(page.get_by_text("unmatched.png", exact=True)).to_have_count(0)
        expect(page.locator(".stat-strip > div").filter(has_text="Unmatched").locator("dd")).to_have_text("—Needs assignment")

        fail_refresh = False
        page.get_by_role("button", name="Refresh Imports data", exact=True).click()
        expect(page.get_by_text("No unmatched packets in this cohort.", exact=True)).to_be_visible()
        expect(page.locator(".stat-strip > div").filter(has_text="Unmatched").locator("dd")).to_have_text("0Needs assignment")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(not (ROOT / "src/dualpath/web/workspace/index.html").is_file(),
                    reason="build the workspace with npm --prefix frontend run build:workspace")
def test_workspace_reviews_unresolved_roster_matches_from_history(page, tmp_path):
    proc, url = _serve("fixture", tmp_path / "roster-history", workspace=True)
    expect = sync_api.expect
    try:
        page.goto(url + "/#/imports")
        page.get_by_text("Create a cohort", exact=True).click()
        page.get_by_label("School ID (required)").fill("sample-high")
        page.get_by_label("School name (required)").fill("Sample High School")
        page.get_by_label("Academic year (required)").fill("2026-27")
        page.get_by_role("button", name="Create cohort", exact=True).click()
        roster = page.get_by_label("SIS Grade Script or ACT Roster (required)")
        stage = page.get_by_role("button", name="Preview roster import")
        confirm = page.get_by_role("button", name="Confirm import", exact=True)

        sis = b'Bucket,Student Name,Student ID,ADA Grade,Chrono Grade,Homeroom,Script,Average,Calc Date,StudentID\nWeighted Cumulative GPA,"Vale, Rowan",9000111,12,12,HR-1,Weighted Cumulative GPA,3.91,10/22/2026,4111\n'
        act = b'ACT ID,Last Name,First Name,Test Date,DOB,ACT composite score\nACT990001,Vale,Rowan,September 2026,04/15/2009,24\n'
        sis_file = {"name": "sis.csv", "mimeType": "text/csv", "buffer": sis}
        act_file = {"name": "act.csv", "mimeType": "text/csv", "buffer": act}
        roster.set_input_files(sis_file)
        stage.click()
        confirm.click()
        expect(page.get_by_text("Import confirmed.", exact=False)).to_be_visible()
        roster.set_input_files(act_file)
        stage.click()
        choices = page.get_by_label("Rows without a match or confirmed link (required)")
        choices.select_option("skip")
        confirm.click()

        review = page.get_by_role("button", name="Review 1 unresolved match from act.csv")
        review.click()
        expect(roster).to_be_focused()
        page.get_by_role("button", name="Exit match review").click()
        expect(review).to_be_focused()
        review.click()
        expect(roster).to_be_focused()
        roster.set_input_files(sis_file)
        stage.click()
        expect(page.get_by_role("alert").filter(has_text="Choose the original file")).to_be_visible()
        def fuzzy_birth_date_match(route):
            response = route.fetch()
            preview = response.json()
            preview["ambiguous_matches"][0]["candidates"][0]["reasons"] = [
                "first name exact", "last name fuzzy", "dob exact",
            ]
            route.fulfill(response=response, json=preview)

        page.route("**/imports/preview", fuzzy_birth_date_match, times=1)
        roster.set_input_files(act_file)
        stage.click()
        save = page.get_by_role("button", name="Confirm selected links")
        expect(save).to_be_disabled()
        expect(choices).to_have_count(0)
        expect(page.get_by_role("heading", name="Review roster matches")).to_be_focused()
        expect(page.get_by_label("Link Rowan Vale")).to_be_in_viewport()
        expect(page.get_by_role("heading", name="Application packet")).to_be_attached()
        page.set_viewport_size({"width": 390, "height": 844})
        expect(page.get_by_label("Link Rowan Vale")).to_be_in_viewport()
        expect(save).to_be_in_viewport()
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        expect(page.get_by_role("button", name="Select 1 ID or birth-date match")).to_have_count(0)
        target = page.get_by_label("Link Rowan Vale")
        target.select_option(label="Link to Rowan Vale")
        page.get_by_role("button", name="Clear selections").click()
        expect(target).to_be_focused()
        expect(target).to_have_value("")
        target.select_option(label="Link to Rowan Vale")
        save.click()
        expect(page.get_by_text("Import confirmed. 0 created, 1 updated.", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="Review 1 unresolved match from act.csv")).to_have_count(0)
        expect(page.get_by_role("button", name="Exit match review")).to_have_count(0)
        expect(roster).to_be_focused()
        roster.set_input_files(sis_file)
        stage.click()
        expect(page.get_by_role("heading", name="Review roster import")).to_be_visible()
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(not (ROOT / "src/dualpath/web/workspace/index.html").is_file(),
                    reason="build the workspace with npm --prefix frontend run build:workspace")
def test_workspace_long_match_review_keeps_candidates_and_confirm_reachable(page, tmp_path):
    proc, url = _serve("fixture", tmp_path / "long-roster-review", workspace=True)
    expect = sync_api.expect
    try:
        cohort = page.request.post(url + "/cohorts", data={
            "school_id": "sample-high", "school_name": "Sample High", "academic_year": "2026-27",
        })
        assert cohort.ok
        cohort_id = cohort.json()["id"]
        base = f"{url}/cohorts/{cohort_id}/imports"
        sis = "Student Name,Student ID,ADA Grade,Chrono Grade,Script,Average,StudentID\n"
        sis += "".join(
            f'"Vale{min(i, 11)}, Rowan",{9000100 + i},12,12,Weighted Cumulative GPA,3.9,{4100 + i}\n'
            for i in range(13)
        )
        preview = page.request.post(base + "/preview", multipart={
            "file": {"name": "students.csv", "mimeType": "text/csv", "buffer": sis.encode()},
        })
        assert preview.ok
        assert page.request.post(base + f"/{preview.json()['preview_id']}/confirm", data={}).ok

        page.set_viewport_size({"width": 320, "height": 568})
        page.goto(url + f"/?cohort={cohort_id}#/imports")
        act = "ACT ID,Last Name,First Name,Test Date,ACT composite score\n"
        act += "".join(f"ACT{900000 + i},Vale{i},Rowan,September 2026,24\n" for i in range(12))
        page.get_by_label("SIS Grade Script or ACT Roster (required)").set_input_files({
            "name": "act.csv", "mimeType": "text/csv", "buffer": act.encode(),
        })
        page.get_by_role("button", name="Preview roster import").click()
        choices = page.locator(".imports-matches select")
        expect(choices).to_have_count(12)
        confirm = page.get_by_role("button", name="Confirm import", exact=True)
        expect(confirm).to_be_in_viewport()
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")

        row = choices.last.locator("xpath=ancestor::tr")
        shown = row.locator(".imports-candidates").first
        expect(shown.locator("li")).to_have_count(2)
        more = row.locator(".imports-more-candidates")
        more.locator("summary").click()
        candidate = more.locator("li").last
        expect(candidate).to_be_visible()
        option = choices.last.locator("option").last
        label = option.text_content().strip()
        identifier = label.split(" · ")[-1]
        expect(candidate).to_contain_text(identifier)
        choices.last.select_option(label=label)
        expect(shown.locator("li")).to_have_count(3)
        expect(shown).to_contain_text(identifier)
        labels = choices.last.get_by_role("option").all_text_contents()
        assert len(labels) == len(set(labels))

        unmatched = page.get_by_label("Rows without a match or confirmed link (required)")
        confirm.click()
        expect(unmatched).to_be_focused()
        page.wait_for_function("""() => document.activeElement.getBoundingClientRect().bottom <=
            document.querySelector('.imports-confirm-bar').getBoundingClientRect().top""")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(not (ROOT / "src/dualpath/web/workspace/index.html").is_file(),
                    reason="build the workspace with npm --prefix frontend run build:workspace")
def test_workspace_packet_upload_invalidates_import_counts_before_processing(page, packet_pdf, tmp_path):
    proc, url = _serve("fixture", tmp_path / "packet-refresh", workspace=True, courses_root=ROOT / "examples/courses")
    expect = sync_api.expect
    hold_counts = False
    held_counts = []
    held_process = []
    entry_refresh = False
    entry_reads = 0

    def routes(route):
        nonlocal entry_reads
        path = route.request.url.split("?", 1)[0]
        if route.request.method == "POST" and path.endswith("/process"):
            held_process.append(route)
        elif hold_counts and route.request.method == "GET" and (path.endswith("/cohorts") or "/students" in path):
            held_counts.append(route)
        elif entry_refresh and route.request.method == "GET" and (path.endswith("/cohorts") or "/students" in path):
            entry_reads += 1
            route.continue_()
        else:
            route.continue_()

    def uploaded(request):
        nonlocal hold_counts
        if request.method == "POST" and request.url.split("?", 1)[0].endswith("/cases"):
            hold_counts = True

    try:
        page.on("request", uploaded)
        page.route("**/*", routes)
        page.goto(url + "/#/imports")
        page.get_by_text("Create a cohort", exact=True).click()
        page.get_by_label("School ID (required)").fill("sample-high")
        page.get_by_label("School name (required)").fill("Sample High School")
        page.get_by_label("Academic year (required)").fill("2026-27")
        page.get_by_role("button", name="Create cohort", exact=True).click()
        expect(page.get_by_label("Application packet (required)")).to_be_enabled()
        page.wait_for_load_state("networkidle")

        page.get_by_label("Application packet (required)").set_input_files(str(packet_pdf))
        page.get_by_role("button", name="Upload and process", exact=True).click()
        for _ in range(100):
            if held_process and held_counts:
                break
            page.wait_for_timeout(100)
        assert held_process and held_counts
        expect(page.locator(".imports-packet-state").get_by_text("Uploaded", exact=True)).to_be_visible()
        expect(page.locator(".stat-strip > div").filter(has_text="Roster students").locator("dd")).to_have_text("Loading…Linked to a roster")
        expect(page.locator(".stat-strip > div").filter(has_text="Dual credit").locator("dd")).to_have_text("Loading…Participating")

        hold_counts = False
        for route in held_counts:
            route.continue_()
        held_counts.clear()
        for route in held_process:
            route.continue_()
        held_process.clear()
        expect(page.locator(".imports-packet-state").get_by_text("Processed", exact=True)).to_be_visible(timeout=30000)
        expect(page.get_by_label("Application packet (required)")).to_be_enabled()

        entry_refresh = True
        entry_reads = 0
        page.get_by_role("link", name="Queue", exact=True).click()
        page.get_by_role("link", name="Imports", exact=True).click()
        expect(page.locator(".stat-strip")).to_be_visible()
        expect(page.locator(".stat-strip > div").filter(has_text="Roster students").locator("dd")).not_to_have_text("Loading…Linked to a roster")
        assert entry_reads > 0
        entry_refresh = False
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(not (ROOT / "src/dualpath/web/workspace/index.html").is_file(),
                    reason="build the workspace with npm --prefix frontend run build:workspace")
def test_workspace_failed_cohort_load_after_creation_shows_retry(page, tmp_path):
    proc, url = _serve("fixture", tmp_path / "cohort-load-failure", workspace=True, courses_root=ROOT / "examples/courses")
    expect = sync_api.expect
    fail_cohort = False

    def cohorts(route):
        nonlocal fail_cohort
        path = route.request.url.split("?", 1)[0]
        if route.request.method == "POST" and path.endswith("/cohorts"):
            response = route.fetch()
            route.fulfill(response=response)
            fail_cohort = True
            return
        if fail_cohort and route.request.method == "GET" and path.endswith("/cohorts"):
            route.abort()
            return
        route.continue_()

    try:
        page.route("**/*", cohorts)
        page.goto(url + "/#/imports")
        page.get_by_text("Create a cohort", exact=True).click()
        page.get_by_label("School ID (required)").fill("sample-high")
        page.get_by_label("School name (required)").fill("Sample High School")
        page.get_by_label("Academic year (required)").fill("2026-27")
        page.get_by_role("button", name="Create cohort", exact=True).click()
        expect(page.get_by_text("The selected cohort could not be loaded. Packet upload stays paused until the retry succeeds.", exact=True)).to_be_visible()
        expect(page.get_by_text("Loading the selected cohort.", exact=False)).to_have_count(0)
        expect(page.get_by_label("Application packet (required)")).to_have_count(0)
        recent = page.locator("section.imports-panel").filter(has=page.locator("#recent-imports"))
        expect(recent.get_by_text("Import history is unavailable until the selected cohort loads.", exact=True)).to_be_visible()
        expect(recent.get_by_text("Select a cohort to see its import history.", exact=True)).to_have_count(0)

        fail_cohort = False
        page.get_by_role("button", name="Retry cohort load", exact=True).click()
        expect(page.get_by_label("Application packet (required)")).to_be_enabled()
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(not (ROOT / "src/dualpath/web/workspace/index.html").is_file(),
                    reason="build the workspace with npm --prefix frontend run build:workspace")
def test_workspace_created_cohort_missing_from_list_is_retryable(page, tmp_path):
    proc, url = _serve("fixture", tmp_path / "cohort-eventual", workspace=True, courses_root=ROOT / "examples/courses")
    expect = sync_api.expect
    hide_created = False

    def cohorts(route):
        nonlocal hide_created
        path = route.request.url.split("?", 1)[0]
        if route.request.method == "POST" and path.endswith("/cohorts"):
            response = route.fetch()
            route.fulfill(response=response)
            hide_created = True
            return
        if hide_created and route.request.method == "GET" and path.endswith("/cohorts"):
            route.fulfill(json=[])
            return
        route.continue_()

    try:
        page.route("**/*", cohorts)
        page.goto(url + "/#/imports")
        page.get_by_text("Create a cohort", exact=True).click()
        page.get_by_label("School ID (required)").fill("sample-high")
        page.get_by_label("School name (required)").fill("Sample High School")
        page.get_by_label("Academic year (required)").fill("2026-27")
        page.get_by_role("button", name="Create cohort", exact=True).click()
        expect(page.get_by_text("The selected cohort could not be loaded. Packet upload stays paused until the retry succeeds.", exact=True)).to_be_visible()
        expect(page.get_by_text("Loading the selected cohort.", exact=False)).to_have_count(0)
        recent = page.locator("section.imports-panel").filter(has=page.locator("#recent-imports"))
        expect(recent.get_by_text("Import history is unavailable until the selected cohort loads.", exact=True)).to_be_visible()
        expect(recent.get_by_text("Select a cohort to see its import history.", exact=True)).to_have_count(0)

        hide_created = False
        page.get_by_role("button", name="Retry cohort load", exact=True).click()
        expect(page.get_by_label("Application packet (required)")).to_be_enabled()
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(not (ROOT / "src/dualpath/web/workspace/index.html").is_file(),
                    reason="build the workspace with npm --prefix frontend run build:workspace")
def test_workspace_resumes_processing_poll_after_returning_to_imports(page, packet_pdf, tmp_path):
    proc, url = _serve("fixture", tmp_path / "processing-resume", workspace=True, courses_root=ROOT / "examples/courses")
    expect = sync_api.expect
    complete = False
    polls = 0

    def routes(route):
        nonlocal polls
        path = urlparse(route.request.url).path
        if route.request.method == "POST" and path.endswith("/process"):
            route.fulfill(json={"status": "processing"})
        elif route.request.method == "GET" and path.startswith("/cases/") and path.count("/") == 2:
            polls += 1
            route.fulfill(json={"status": "processed" if complete else "processing"})
        else:
            route.continue_()

    try:
        page.route("**/*", routes)
        page.goto(url + "/#/imports")
        page.get_by_text("Create a cohort", exact=True).click()
        page.get_by_label("School ID (required)").fill("sample-high")
        page.get_by_label("School name (required)").fill("Sample High School")
        page.get_by_label("Academic year (required)").fill("2026-27")
        page.get_by_role("button", name="Create cohort", exact=True).click()
        expect(page.get_by_label("Application packet (required)")).to_be_enabled()
        page.wait_for_load_state("networkidle")

        page.get_by_label("Application packet (required)").set_input_files(str(packet_pdf))
        page.get_by_role("button", name="Upload and process", exact=True).click()
        expect(page.get_by_text("Processing", exact=True)).to_be_visible(timeout=30000)
        assert page.evaluate("Object.keys(sessionStorage).find(key => key.startsWith('dualpath-processing-case:')) ?? null") is not None

        page.get_by_label("SIS Grade Script or ACT Roster (required)").set_input_files({
            "name": "students.csv", "mimeType": "text/csv",
            "buffer": b'Student Name,Student ID,ADA Grade,Chrono Grade,Script,Average,StudentID\n"Vale, Rowan",9000111,12,12,Weighted Cumulative GPA,3.91,4111\n',
        })
        page.get_by_role("button", name="Preview roster import").click()
        preview_heading = page.get_by_role("heading", name="Review roster import")
        expect(preview_heading).to_be_visible()
        before_preview_poll = polls
        page.wait_for_event("response", lambda response: "/cases/" in response.url and response.request.method == "GET",
                            timeout=10000)
        assert polls > before_preview_poll
        expect(preview_heading).to_be_visible()
        page.get_by_role("button", name="Cancel preview").click()

        page.get_by_role("link", name="Queue", exact=True).click()
        expect(page.get_by_role("heading", name="Review queue", exact=True)).to_be_visible()
        complete = True
        page.get_by_role("link", name="Imports", exact=True).click()
        expect(page.get_by_text("Processing", exact=True)).to_be_visible()
        expect(page.get_by_text("Processed", exact=True)).to_be_visible(timeout=10000)
        assert polls >= 1
        assert page.evaluate("Object.keys(sessionStorage).find(key => key.startsWith('dualpath-processing-case:')) ?? null") is None
    finally:
        proc.terminate()
        proc.wait(timeout=10)
