from contextlib import closing
from io import BytesIO
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from dualpath.api import create_app
from dualpath.auth import Principal
from dualpath.courses import load_course_configs
from dualpath.domain import Evidence, FieldValue, Issue, PageClass, SourceDocument
from dualpath.roster import RosterRow
from dualpath.schema import FieldSpec, RecordSpec
from dualpath.service import Pipeline, Service
from dualpath.store import FsBlobStore, SqliteCaseStore, StaleCaseError

FIRST = "fields.student.first_name"


@pytest.fixture
def packet():
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=420, height=72)
        page.insert_text((12, 30), "Ione Quill")
        return pdf.tobytes()


def classify(pages):
    return [PageClass(page=page.number, label="application", confidence=1) for page in pages]


def group(classes, filename, sha256):
    return [SourceDocument(id="application", filename=filename, sha256=sha256, label="application",
                           pages=[page.page for page in classes], page_classes=classes)]


def reconcile(records, spec):
    values = {FIRST: FieldValue(path=FIRST, raw="lone", state="present",
                                evidence=[Evidence(document_id="application", page=1)])}
    issues = [
        Issue(kind="validation", message="Check source spelling"),
        Issue(kind="validation", severity="blocking", message="Another invented discrepancy remains"),
    ]
    return values, issues


@pytest.fixture
def service(tmp_path):
    pipeline = Pipeline(
        classify=classify, group=group, extract=lambda doc, source: [], reconcile=reconcile,
        completeness=lambda values, spec, labels: [], match=lambda values: (None, []),
        rules=lambda values: [], rule_issues=lambda results: [], validation=lambda record, document_id: [],
    )
    spec = RecordSpec(name="invented", fields=[FieldSpec(path="student.first_name", type="text")])
    with closing(SqliteCaseStore(":memory:")) as store:
        yield Service(store, FsBlobStore(tmp_path), pipeline, spec, mode="real")


@pytest.fixture
def client(service):
    with TestClient(create_app(service)) as test_client:
        yield test_client


def upload(client, packet):
    response = client.post("/cases", files={"file": ("invented.pdf", packet, "application/pdf")})
    assert response.is_success, response.text
    assert response.json()["status"] == "uploaded"
    return f"/cases/{response.json()['id']}"


def test_review_workflow(client, packet):
    case = upload(client, packet)
    case_id = case.rsplit("/", 1)[-1]
    assert client.get("/cases").json() == [
        {"id": case_id, "status": "uploaded", "cohort_id": None, "institution_id": None, "program_id": None,
         "roster_id": None, "open_issue_count": 0, "blocking_issue_count": 0, "follow_up": None, "filename": "invented.pdf"}
    ]
    assert client.post(f"{case}/process").json()["status"] == "processed"
    summary = client.get(case).json()
    assert summary["student"]["first_name"]["raw"] == "lone"
    assert summary["documents"][0]["pages"] == [1]
    correction = client.post(f"{case}/corrections", headers={"X-Actor": "reviewer-ione"}, json={
        "path": FIRST, "new_raw": "Ione", "reason": "Read the original name",
        "evidence": {"document_id": "application", "page": 1},
    }).json()
    assert correction["values"][FIRST]["raw"] == "Ione"
    assert correction["values"][FIRST]["original_raw"] == "lone"
    index = summary["open_issues"][0]["index"]
    assert client.post(f"{case}/issues/{index}/resolve", json={"note": "Confirmed spelling"}).is_success
    assert client.post(f"{case}/match", json={"roster_id": "ione-1", "reason": "Matched roster"}).json()[
        "roster_id"
    ] == "ione-1"
    assert client.get("/cases").json()[0]["open_issue_count"] == 1
    assert client.post(f"{case}/approve", json={"note": ""}).status_code == 409
    assert client.post(f"{case}/approve", json={"note": "", "override": True}).status_code == 422
    approval = client.post(f"{case}/approve", json={"note": "Reviewed the discrepancy", "override": True})
    assert approval.json()["status"] == "approved"
    assert client.post(f"{case}/process").status_code == 409
    assert client.post(f"{case}/reopen", json={"reason": "New information"}).json()["status"] == "in_review"
    audit = client.get(f"{case}/audit").json()
    assert audit[0]["actor"] == "counselor"
    [event] = [event for event in audit if event["kind"] == "correct"]
    assert (event["actor"], event["old"], event["new"]) == ("reviewer-ione", "lone", "Ione")
    assert event["evidence"][0]["page"] == 1
    assert audit[-2]["detail"]["override"] is True


@pytest.fixture
def course_configs():
    return load_course_configs(Path(__file__).resolve().parents[1] / "examples/courses")


def test_courses_for_unconfigured_school(service, packet, course_configs):
    case = service.create_case("invented.pdf", packet, "reviewer", school_id="another-high")
    with TestClient(create_app(service, course_configs=course_configs)) as client:
        response = client.get(f"/cases/{case.id}/courses")
    assert response.status_code == 200
    assert response.json() == {"configured": False, "reason": "Course eligibility is not configured for this school."}


def test_courses_use_the_same_school_boundary_as_case_review(service, packet, course_configs):
    allowed = service.create_case("invented.pdf", packet, "reviewer", school_id="sample-high")
    denied = service.create_case("invented.pdf", packet, "reviewer", school_id="another-high")
    def principal():
        return Principal(actor="reviewer", display_name="Reviewer", tenant_id="sample-high", auth_mode="cognito_jwt")

    app = create_app(service, auth_mode="cognito_jwt", principal_dependency=principal, course_configs=course_configs)
    with TestClient(app) as client:
        assert client.get(f"/cases/{allowed.id}").status_code == 200
        response = client.get(f"/cases/{allowed.id}/courses", params={"term": "2027SP"})
        assert response.status_code == 200
        body = response.json()
        assert body["configured"] is True
        assert body["school_id"] == "sample-high"
        assert body["term"]["id"] == "2027SP"
        assert body["courses"][0]["status"] == "needs_verification"
        assert client.get(f"/cases/{allowed.id}/courses", params={"term": "unknown"}).status_code == 404
        assert client.get(f"/cases/{denied.id}").status_code == 403
        assert client.get(f"/cases/{denied.id}/courses").status_code == 403


def test_pdf_source_and_cached_page(client, packet, monkeypatch):
    case = upload(client, packet)
    source = client.get(f"{case}/source")
    assert source.content == packet
    assert source.headers["content-type"] == "application/pdf"
    page = client.get(f"{case}/pages/1.png")
    assert page.headers["content-type"] == "image/png"
    with Image.open(BytesIO(page.content)) as image:
        assert max(image.size) == 1600
    for number in (0, -1, 2):
        assert client.get(f"{case}/pages/{number}.png").status_code == 404

    def unexpected_render(*args, **kwargs):
        pytest.fail("A cached preview should not be rendered again")

    monkeypatch.setattr("dualpath.documents.load", unexpected_render)
    assert client.get(f"{case}/pages/1.png").content == page.content


def test_page_request_is_bound_to_the_packet_digest(client, packet):
    from hashlib import sha256

    case = upload(client, packet)
    path = f"{case}/pages/1.png"
    assert client.get(path, params={"sha256": sha256(packet).hexdigest()}).status_code == 200
    response = client.get(path, params={"sha256": "0" * 64})
    assert response.status_code == 409
    assert "packet changed" in response.json()["detail"].lower()


def test_preview_rotation_preserves_original_packet(client, packet):
    case = upload(client, packet)
    path = f"{case}/pages/1.png"
    with Image.open(BytesIO(client.get(path).content)) as original:
        with Image.open(BytesIO(client.get(path, params={"rotation": 90}).content)) as rotated:
            assert rotated.size == original.size[::-1]
    assert client.get(path, params={"rotation": 45}).status_code == 422
    assert client.get(f"{case}/source").content == packet


def test_label_unknown_preview_and_reprocess(client, service, packet):
    from dualpath.classify import group_documents

    service.pipeline.classify = lambda pages: [
        PageClass(page=page.number, label="unknown", confidence=0, signals=["No readable text"])
        for page in pages
    ]
    service.pipeline.group = group_documents
    case = upload(client, packet)
    response = client.post(f"{case}/process")
    assert response.status_code == 200
    first = response.json()
    blocker = next(i for i in first["issues"] if i["kind"] == "unknown_page")
    assert blocker["evidence"][0]["snippet"] == "No readable text"
    url = f"{case}/pages/1/classify"
    data = {"label": "transcript", "upload_sha256": first["documents"][0]["sha256"],
            "reason": "Read the transcript heading"}
    assert client.post(url, json={**data, "upload_sha256": "0" * 64}).status_code == 409
    recovered = client.post(url, json=data)
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["documents"][0]["label"] == "transcript"
    assert not any(i["kind"] == "unknown_page" for i in recovered.json()["issues"])


def test_queue_failure_is_retryable_with_same_job_id(service, packet):
    class Queue:
        def __init__(self):
            self.dispatches = []

        def enqueue_process(self, case_id, actor, detail):
            self.dispatches.append((case_id, detail["job_id"]))
            if len(self.dispatches) == 1:
                raise TimeoutError("queue reply lost")

    queue = Queue()
    with TestClient(create_app(service, job_queue=queue)) as client:
        case = upload(client, packet)
        assert client.post(f"{case}/process").status_code == 503
        assert client.get(case).json()["status"] == "failed"
        assert client.post(f"{case}/process").json()["status"] == "processing"
        assert queue.dispatches[0] == queue.dispatches[1]


def test_queue_timeout_cannot_fail_replacement_packet(service, packet):
    class Queue:
        def enqueue_process(self, case_id, actor, detail):
            service.attach_packet(case_id, "synthetic replacement.pdf", packet + b"\n", actor)
            raise TimeoutError("queue reply lost")

    with TestClient(create_app(service, job_queue=Queue())) as client:
        case = upload(client, packet)
        assert client.post(f"{case}/process").status_code == 503
        assert client.get(case).json()["status"] == "uploaded"


def test_override_rejects_new_blockers_after_dialog_open(client, service, packet):
    case = upload(client, packet)
    client.post(f"{case}/process").raise_for_status()
    snapshot, version = service.store.get(case.split("/")[-1])
    previous = [i.model_dump(mode="json") for i in snapshot.issues if i.severity == "blocking"]
    snapshot.issues.append(Issue(kind="validation", severity="blocking", message="New blocker"))
    service.store.save(snapshot, expected_version=version)
    response = client.post(f"{case}/approve", json={"note": "Reviewed prior issues", "override": True,
                                                   "expected_blockers": previous})
    assert response.status_code == 409
    assert client.get(case).json()["status"] == "processed"


@pytest.mark.parametrize(("format_name", "extension", "media_type"),
                         [("PNG", "png", "image/png"), ("JPEG", "jpeg", "image/jpeg")])
def test_image_upload(client, format_name, extension, media_type):
    data = BytesIO()
    Image.new("RGB", (20, 10)).save(data, format_name)
    case_id = client.post("/cases", files={"file": (f"image.{extension}", data.getvalue(), media_type)}).json()["id"]
    source = client.get(f"/cases/{case_id}/source")
    assert source.headers["content-type"] == media_type
    assert source.content == data.getvalue()
    preview = client.get(f"/cases/{case_id}/pages/1.png")
    with Image.open(BytesIO(preview.content)) as image:
        assert image.format == "PNG"
        assert image.size == (20, 10)


@pytest.mark.parametrize(("filename", "data", "media_type", "expected"), [
    ("plain.txt", b"plain", "text/plain", 415),
    ("disguised.pdf", b"plain", "application/pdf", 415),
    ("huge.pdf", b"%PDF-" + b" " * (25 * 1024 * 1024), "application/pdf", 413),
    ("empty.pdf", b"", "application/pdf", 422),
])
def test_rejected_upload(client, filename, data, media_type, expected):
    response = client.post("/cases", files={"file": (filename, data, media_type)})
    assert response.status_code == expected
    assert isinstance(response.json()["detail"], str)
    assert client.get("/cases").json() == []


def test_unknown_case_illegal_state_and_bad_input(client, packet):
    assert client.get("/cases/missing").status_code == 404
    case = upload(client, packet)
    assert client.post(f"{case}/approve", json={"note": ""}).status_code == 409
    assert client.post(f"{case}/reopen", json={"reason": "New information"}).status_code == 409
    assert client.post(f"{case}/process", headers={"X-Actor": " "}).status_code == 422
    assert client.post(f"{case}/process").is_success
    assert client.post(f"{case}/issues/99/resolve", json={"note": "Checked"}).status_code == 404
    correction = client.post(f"{case}/corrections", json={"path": FIRST, "new_raw": "Ione", "reason": " "})
    assert correction.status_code == 422
    assert isinstance(correction.json()["detail"], str)
    invalid_body = client.post(f"{case}/corrections", json={"path": FIRST})
    assert invalid_body.status_code == 422
    assert isinstance(invalid_body.json()["detail"], str)


def test_stale_write(client, packet, service, monkeypatch):
    case = upload(client, packet)

    def stale(*args, **kwargs):
        raise StaleCaseError("Case changed")

    monkeypatch.setattr(service.store, "save", stale)
    response = client.post(f"{case}/process")
    assert response.status_code == 409
    assert response.json() == {"detail": "Case changed"}
    assert client.get(case).json()["status"] == "uploaded"


def test_injected_roster_limits_manual_matches(service, packet):
    roster = [RosterRow(key="ione-1", kind="gpa", values={"first_name": "Ione"}, source_row=2)]
    with TestClient(create_app(service, roster=roster)) as client:
        case = upload(client, packet)
        assert client.post(f"{case}/process").is_success
        rejected = client.post(f"{case}/match", json={"roster_id": "missing", "reason": "Checked"})
        assert rejected.status_code == 422
        accepted = client.post(f"{case}/match", json={"roster_id": "ione-1", "reason": "Checked"})
        assert accepted.json()["roster_id"] == "ione-1"


def test_unexpected_error_hides_internal_details(service, monkeypatch):
    def broken_list():
        raise RuntimeError("invented internal detail")

    monkeypatch.setattr(service.store, "list", broken_list)
    with TestClient(create_app(service), raise_server_exceptions=False) as client:
        response = client.get("/cases")
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}


def test_review_ui_is_same_origin(service, tmp_path, monkeypatch):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text('<script src="/app.js"></script>')
    (web / "app.js").write_text("document.title = 'DualPath';")
    monkeypatch.setattr("dualpath.api.__file__", str(tmp_path / "api.py"))
    with TestClient(create_app(service)) as client:
        page = client.get("/", headers={"Origin": "https://example.test"})
        assert page.text == '<script src="/app.js"></script>'
        assert page.headers["content-security-policy"].startswith("default-src 'self'")
        assert "'unsafe-inline'" not in page.headers["content-security-policy"]
        assert "access-control-allow-origin" not in page.headers
        assert client.get("/app.js").text == "document.title = 'DualPath';"
        assert client.get("/cases").json() == []


@pytest.mark.parametrize("name", ["summary.pdf", "packet.pdf"])
def test_pdf_exports(client, packet, name):
    pytest.importorskip("dualpath.packet_pdf")
    case = upload(client, packet)
    assert client.post(f"{case}/process").is_success
    assert client.post(f"{case}/approve", json={"note": "Reviewed", "override": True}).is_success

    response = client.get(f"{case}/{name}")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"].startswith("attachment;")
    with pymupdf.open(stream=response.content, filetype="pdf") as exported:
        assert len(exported) >= (2 if name == "packet.pdf" else 1)


def test_packet_export_above_configured_limit_offers_summary(service, packet):
    with TestClient(create_app(service, packet_pdf_max_bytes=100)) as client:
        case = upload(client, packet)
        response = client.get(f"{case}/packet.pdf")
        assert response.status_code == 413
        assert "Summary PDF" in response.json()["detail"]
        assert client.get(f"{case}/summary.pdf").status_code == 200


def test_cohort_filtering_context_updates_and_course_participation_lifecycle(client, packet):
    r1 = client.post(
        "/cases",
        files={"file": ("fall.pdf", packet, "application/pdf")},
        data={"cohort_id": "fall-2026", "institution_id": "partner-cc", "program_id": "dual-credit"},
    )
    assert r1.is_success
    cid1 = r1.json()["id"]
    r2 = client.post(
        "/cases",
        files={"file": ("spring.pdf", packet, "application/pdf")},
        data={"cohort_id": "spring-2027", "institution_id": "other-college"},
    )
    assert r2.is_success
    cid2 = r2.json()["id"]

    assert [c["id"] for c in client.get("/cases", params={"cohort_id": "fall-2026"}).json()] == [cid1]
    assert [c["id"] for c in client.get("/cases", params={"institution_id": "other-college"}).json()] == [cid2]

    ctx = client.post(f"/cases/{cid1}/context", json={
        "cohort_id": "fall-2026-honors", "reason": "Counselor assigned cohort",
    })
    assert ctx.is_success and ctx.json()["cohort_id"] == "fall-2026-honors"

    for state in ("applied", "eligible", "enrolled", "in_progress", "completed", "credit_confirmed"):
        resp = client.post(f"/cases/{cid1}/participations", json={
            "course_id": "ENG-1113", "title": "English Composition I",
            "status": state, "term": "Fall 2026", "reason": f"Recorded {state}",
        })
        assert resp.is_success, resp.text
        assert resp.json()["participations"][0]["status"] == state

    summary = client.get(f"/cases/{cid1}").json()
    assert summary["status"] == "uploaded"  # participation never mutates case approval status
    assert summary["participations"][0]["status"] == "credit_confirmed"
    kinds = [e["kind"] for e in client.get(f"/cases/{cid1}/audit").json()]
    assert "update_context" in kinds and kinds.count("update_participation") == 6

