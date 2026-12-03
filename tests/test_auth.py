"""Offline tests for Cognito JWT auth, school-level tenant isolation, and Lambda API / SQS worker handlers."""

from __future__ import annotations

import base64
import io
import json
import time
from pathlib import Path

import pymupdf
import pytest

from dualpath import auth, lambda_handler, workflow
from dualpath.api import create_app
from dualpath.aws_store import DynamoDbCaseStore, S3BlobStore
from dualpath.cohorts import SqliteCohortStore, SqliteImportPreviewStore
from dualpath.domain import ExtractionResult, PageClass
from dualpath.schema import DocumentRecord, FieldSpec, RecordSpec
from dualpath.service import Service


class _FakeDdb:
    def __init__(self):
        self.items = {}

    def get_item(self, *, TableName, Key, ConsistentRead=False):
        item = self.items.get(Key["pk"]["S"])
        return {"Item": dict(item)} if item else {}

    def put_item(self, *, TableName, Item, **kwargs):
        self.items[Item["pk"]["S"]] = dict(Item)
        return {}

    def scan(self, *, TableName, **kwargs):
        return {"Items": [dict(v) for v in self.items.values()]}

    def query(self, *, TableName, IndexName=None, ExpressionAttributeValues=None, **kwargs):
        vals = ExpressionAttributeValues or {}
        if IndexName == "gsi_school":
            school = vals.get(":key", {}).get("S") or vals.get(":school_id", {}).get("S")
            return {"Items": [dict(v) for v in self.items.values()
                              if v.get("entity_type", {}).get("S") == "CASE" and v.get("school_id", {}).get("S") == school]}
        if IndexName == "gsi_cohort":
            cohort = vals.get(":key", {}).get("S") or vals.get(":cohort_id", {}).get("S")
            return {"Items": [dict(v) for v in self.items.values()
                              if v.get("entity_type", {}).get("S") == "CASE" and v.get("cohort_id", {}).get("S") == cohort]}
        return {"Items": []}


class _FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, *, Bucket, Key, Body, ServerSideEncryption=None):
        self.objects[(Bucket, Key)] = Body
        return {}

    def get_object(self, *, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}


def _http_event(method: str, path: str, *, claims: dict | None = None, headers: dict | None = None,
                body: bytes = b"", query: str = "") -> dict:
    req_ctx: dict = {"http": {"method": method, "path": path, "sourceIp": "127.0.0.1"}}
    if claims is not None:
        req_ctx["authorizer"] = {"jwt": {"claims": claims}}
    return {
        "rawPath": path,
        "rawQueryString": query,
        "headers": headers or {},
        "requestContext": req_ctx,
        "body": base64.b64encode(body).decode("ascii") if body else "",
        "isBase64Encoded": bool(body),
    }


def _tiny_pdf() -> bytes:
    with pymupdf.open() as pdf:
        pdf.new_page(width=200, height=200).insert_text((20, 40), "First Name: Rowan")
        return pdf.tobytes()


class _StubExtractor:
    name = "stub-real"

    def __init__(self):
        self.calls = 0
        self.fail_next = False

    def extract(self, source, pages, label, spec):
        self.calls += 1
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("transient extractor failure")
        return ExtractionResult(method=self.name, record=DocumentRecord.model_validate({
            "fields": {"student.first_name": {"value": "Rowan", "page": pages[0]}},
        }))


def _cloud_service(monkeypatch):
    spec = RecordSpec(name="invented", fields=[FieldSpec(path="student.first_name", type="text")])
    monkeypatch.setattr(workflow.classify, "classify_pages",
                        lambda pages: [PageClass(page=p.number, label="application_academic", confidence=1.0) for p in pages])
    ext = _StubExtractor()
    pipe = workflow.build_pipeline([ext], None, [], spec, mode="real")
    svc = Service(DynamoDbCaseStore("t", client=_FakeDdb()), S3BlobStore("b", client=_FakeS3()), pipe, spec, mode="real")
    return svc, ext


def test_principal_from_http_api_event_fails_closed_and_checks_expiry():
    with pytest.raises(PermissionError):
        auth.principal_from_http_api_event({})
    with pytest.raises(PermissionError):
        auth.principal_from_http_api_event({"requestContext": {"authorizer": {"jwt": {"claims": {"iss": "x"}}}}})
    with pytest.raises(PermissionError, match="expired"):
        auth.principal_from_http_api_event(_http_event("GET", "/cases", claims={
            "iss": "https://cognito.test/pool", "sub": "u1", "exp": int(time.time()) - 60,
        }))

    p = auth.principal_from_http_api_event(_http_event("GET", "/cases", claims={
        "iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_abc",
        "sub": "user-123",
        "email": "counselor@example.org",
        "cognito:groups": "[counselors]",
        "custom:school_id": "hs-001",
        "exp": int(time.time()) + 3600,
    }))
    assert p.actor == "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_abc#user-123"
    assert p.tenant_id == "hs-001" and p.groups == ("counselors",) and p.auth_mode == "cognito_jwt"


def test_api_lambda_enforces_cognito_jwt_school_isolation_and_binary_pdf(monkeypatch):
    svc, _ = _cloud_service(monkeypatch)
    app = create_app(
        svc,
        principal_dependency=auth.make_principal_dependency("cognito_jwt"),
        auth_mode="cognito_jwt",
        cohort_store=SqliteCohortStore(":memory:"),
        preview_store=SqliteImportPreviewStore(":memory:"),
    )
    handler = lambda_handler.make_api_handler(app)
    exp = int(time.time()) + 3600
    school_a = {"iss": "https://cognito.test/pool", "sub": "counselor-a", "email": "a@example.org",
                "custom:school_id": "hs-alpha", "exp": exp}
    school_b = {"iss": "https://cognito.test/pool", "sub": "counselor-b", "email": "b@example.org",
                "custom:school_id": "hs-beta", "exp": exp}
    no_school = {"iss": "https://cognito.test/pool", "sub": "counselor-x", "email": "x@example.org", "exp": exp}
    expired_a = {**school_a, "exp": int(time.time()) - 10}

    # Unauthenticated & forged X-Actor & expired token -> 401
    assert handler(_http_event("GET", "/cases", headers={"X-Actor": "spoofed-admin"}))["statusCode"] == 401
    assert handler(_http_event("GET", "/cases", claims=expired_a))["statusCode"] == 401
    # Missing custom:school_id -> 403 fail-closed
    assert handler(_http_event("GET", "/cases", claims=no_school))["statusCode"] == 403
    # Public /auth/config succeeds without auth and exposes no secrets
    cfg = handler(_http_event("GET", "/auth/config"))
    assert cfg["statusCode"] == 200 and json.loads(cfg["body"])["auth_mode"] == "cognito_jwt"
    settings = json.loads(handler(_http_event("GET", "/settings", claims=school_a))["body"])
    assert settings["display_name"] == "a@example.org"
    assert settings["email"] == "a@example.org"

    # School A creates cohort & case
    c_resp = handler(_http_event("POST", "/cohorts", claims=school_a, headers={"content-type": "application/json"},
                                 body=json.dumps({"school_id": "hs-alpha", "school_name": "Alpha High",
                                                  "academic_year": "2026-2027"}).encode()))
    assert c_resp["statusCode"] == 200
    cohort_a_id = json.loads(c_resp["body"])["id"]

    # School A cannot forge a cohort for hs-beta -> 403
    forged_cohort = handler(_http_event("POST", "/cohorts", claims=school_a, headers={"content-type": "application/json"},
                                        body=json.dumps({"school_id": "hs-beta", "school_name": "Beta High",
                                                         "academic_year": "2026-2027"}).encode()))
    assert forged_cohort["statusCode"] == 403

    case = svc.create_case("invented.pdf", _tiny_pdf(), "https://cognito.test/pool#counselor-a",
                           school_id="hs-alpha", cohort_id=cohort_a_id)
    svc.process_case(case.id, "https://cognito.test/pool#counselor-a")

    # School A reads case, corrects with verified JWT actor (ignoring forged X-Actor), downloads PDF
    detail = handler(_http_event("GET", f"/cases/{case.id}", claims=school_a))
    assert detail["statusCode"] == 200
    body = json.loads(detail["body"])
    assert body["dev_auth_insecure"] is False and body["values"]["fields.student.first_name"]["raw"] == "Rowan"

    corr = handler(_http_event(
        "POST", f"/cases/{case.id}/corrections", claims=school_a,
        headers={"content-type": "application/json", "X-Actor": "spoofed-admin"},
        body=json.dumps({"path": "fields.student.first_name", "new_raw": "Rowan A", "reason": "Verified"}).encode(),
    ))
    assert corr["statusCode"] == 200
    assert json.loads(corr["body"])["audit"][-1]["actor"] == "https://cognito.test/pool#counselor-a"

    pdf_resp = handler(_http_event("GET", f"/cases/{case.id}/summary.pdf", claims=school_a))
    assert pdf_resp["statusCode"] == 200 and pdf_resp["isBase64Encoded"] is True
    assert base64.b64decode(pdf_resp["body"]).startswith(b"%PDF")

    # School B is strictly blocked (403) from every School A resource!
    assert handler(_http_event("GET", f"/cases/{case.id}", claims=school_b))["statusCode"] == 403
    assert handler(_http_event("GET", f"/cases/{case.id}/summary.pdf", claims=school_b))["statusCode"] == 403
    assert handler(_http_event("GET", f"/cases/{case.id}/packet.pdf", claims=school_b))["statusCode"] == 403
    assert handler(_http_event("GET", f"/cases/{case.id}/audit", claims=school_b))["statusCode"] == 403
    assert handler(_http_event("GET", f"/cohorts/{cohort_a_id}/students", claims=school_b))["statusCode"] == 403
    assert handler(_http_event("GET", "/cohorts", claims=school_b, query="school_id=hs-alpha"))["statusCode"] == 403
    assert json.loads(handler(_http_event("GET", "/cases", claims=school_b))["body"]) == []


def test_worker_lambda_handles_duplicates_and_recovers_from_failure(monkeypatch):
    svc, ext = _cloud_service(monkeypatch)
    case = svc.create_case("invented.pdf", _tiny_pdf(), "https://cognito.test/pool#u1", school_id="hs-alpha")
    _, upload_sha = svc.mark_processing(case.id, "https://cognito.test/pool#u1", job_id="job-1")
    worker = lambda_handler.make_worker_handler(svc)

    # First delivery succeeds (1 extraction call).
    msg = {"messageId": "m-1", "body": json.dumps({
        "action": "process", "case_id": case.id, "actor": "https://cognito.test/pool#u1",
        "detail": {"job_id": "job-1", "upload_sha256": upload_sha},
    })}
    assert worker({"Records": [msg]}) == {"batchItemFailures": []}
    assert svc.get_case(case.id).status == "processed" and ext.calls == 1

    # Duplicate SQS delivery with same job_id / upload_sha256 is skipped cleanly (still 1 extraction call!).
    assert worker({"Records": [{**msg, "messageId": "m-1-dup"}]}) == {"batchItemFailures": []}
    assert ext.calls == 1

    # Missing case reports partial batch failure without crashing batch.
    bad = {"messageId": "m-bad", "body": json.dumps({"action": "process", "case_id": "missing-id", "actor": "u1"})}
    assert worker({"Records": [bad]}) == {"batchItemFailures": [{"itemIdentifier": "m-bad"}]}


def test_build_aws_service_from_env_refuses_insecure_auth_or_fixture_mode():
    with pytest.raises(ValueError, match="cognito_jwt"):
        lambda_handler.build_aws_service_from_env({"DUALPATH_AUTH_MODE": "local_dev", "DUALPATH_TABLE": "t", "DUALPATH_BUCKET": "b"})
    with pytest.raises(ValueError, match="real"):
        lambda_handler.build_aws_service_from_env({"DUALPATH_AUTH_MODE": "cognito_jwt", "DUALPATH_MODE": "fixture", "DUALPATH_TABLE": "t", "DUALPATH_BUCKET": "b"})
    svc = lambda_handler.build_aws_service_from_env(
        {"DUALPATH_AUTH_MODE": "cognito_jwt", "DUALPATH_MODE": "real", "DUALPATH_TABLE": "t", "DUALPATH_BUCKET": "b",
         "DUALPATH_EXTRACTOR": "tesseract-labelled"},
        ddb_client=_FakeDdb(), s3_client=_FakeS3(),
    )
    assert svc.mode == "real"


def test_lambda_adapter_returns_static_file_bodies(monkeypatch):
    """Starlette FileResponse listens for disconnects; the adapter must not report one before the body is sent."""
    svc, _ = _cloud_service(monkeypatch)
    app = create_app(svc, principal_dependency=auth.make_principal_dependency("cognito_jwt"), auth_mode="cognito_jwt",
                     cohort_store=SqliteCohortStore(":memory:"), preview_store=SqliteImportPreviewStore(":memory:"))
    handler = lambda_handler.make_api_handler(app)
    web = Path(lambda_handler.__file__).parent / "web"
    for path, name in (("/", "index.html"), ("/app.js", "app.js")):
        response = handler(_http_event("GET", path))
        assert response["statusCode"] == 200
        assert response["body"] == (web / name).read_text()


def test_packet_pdf_limit_leaves_room_for_lambda_proxy_envelope():
    from fastapi import FastAPI, Response

    app = FastAPI()
    pdf = b"%PDF-" + b"x" * (lambda_handler._PACKET_PDF_MAX_BYTES - 5)

    @app.get("/packet.pdf")
    def packet():
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": 'attachment; filename="case-packet.pdf"'})

    response = lambda_handler.make_api_handler(app)(_http_event("GET", "/packet.pdf"))
    assert response["statusCode"] == 200
    assert response["isBase64Encoded"]
    assert base64.b64decode(response["body"]) == pdf
    assert len(json.dumps(response).encode()) <= 6 * 1024 * 1024


def test_aws_frontend_setting_selects_the_root_and_preserves_auth(monkeypatch, tmp_path):
    from dualpath import api

    monkeypatch.setattr(api, "__file__", str(tmp_path / "api.py"))
    web = tmp_path / "web"
    workspace = web / "workspace"
    workspace.mkdir(parents=True)
    assets = web / "vendor" / "workspace" / "assets"
    assets.mkdir(parents=True)
    (web / "index.html").write_text("<title>Legacy</title>")
    script_path = "/vendor/workspace/assets/workspace.js"
    (workspace / "index.html").write_text(f'<script src="{script_path}"></script>')
    (assets / "workspace.js").write_text("export {}")
    env = {
        "DUALPATH_AUTH_MODE": "cognito_jwt",
        "DUALPATH_TABLE": "t",
        "DUALPATH_BUCKET": "b",
        "DUALPATH_EXTRACTOR": "tesseract-labelled",
    }
    for setting, expected in (({}, "<title>Legacy</title>"),
                              ({"DUALPATH_WEB_FRONTEND": "workspace"}, script_path)):
        app = lambda_handler.build_aws_app_from_env(
            env | setting, ddb_client=_FakeDdb(), s3_client=_FakeS3(),
        )
        handler = lambda_handler.make_api_handler(app)
        response = handler(_http_event("GET", "/"))
        assert response["statusCode"] == 200
        assert expected in response["body"]
        assert "default-src 'self'" in response["headers"]["content-security-policy"]
        assert handler(_http_event("GET", script_path))["body"] == "export {}"
        assert handler(_http_event("GET", "/cases"))["statusCode"] == 401
