"""School isolation at the HTTP boundary, with fake storage and no external calls."""

from __future__ import annotations

import base64
import io
import json
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Mount

from dualpath import auth, workflow
from dualpath.api import create_app
from dualpath.aws_store import DynamoDbCohortStore, S3BlobStore
from dualpath.cohorts import Cohort, SqliteCohortStore, SqliteImportPreviewStore
from dualpath.roster import RosterRow
from dualpath.schema import FieldSpec, RecordSpec
from dualpath.service import Service
from dualpath.store import SqliteCaseStore
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    from aws_security_check import (
        DIGEST, GATEWAY_ONLY, PACKET, PUBLIC_ROUTES, School, main, private_markers, probes, school_upload_key,
        seed_school,
    )
finally:
    sys.path.pop(0)


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.reads = []

    def put_object(self, *, Bucket, Key, Body, **kwargs):
        self.objects[Bucket, Key] = Body

    def get_object(self, *, Bucket, Key):
        self.reads.append(Key)
        return {"Body": io.BytesIO(self.objects[Bucket, Key])}

    def head_object(self, *, Bucket, Key):
        self.reads.append(Key)
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")

    def generate_presigned_url(self, operation, *, Params, ExpiresIn):
        assert operation == "put_object"
        return f"https://storage.test/{Params['Key']}"


class FakeCohortTable:
    def __init__(self):
        self.items = {}

    def get_item(self, *, TableName, Key, ConsistentRead):
        item = self.items.get(Key["pk"]["S"])
        return {"Item": item} if item else {}

    def put_item(self, *, TableName, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        key = Item["pk"]["S"]
        if ConditionExpression:
            assert ConditionExpression == "attribute_not_exists(pk) OR school_id = :school"
            if key in self.items and self.items[key]["school_id"] != ExpressionAttributeValues[":school"]:
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.items[key] = Item


class StubExtractor:
    name = "offline-school-isolation"

    def extract(self, *args):
        pytest.fail("Authorization probes must not run extraction")


@pytest.fixture
def configured_app(tmp_path):
    spec = RecordSpec(name="invented", fields=[FieldSpec(path="student.first_name", type="text")])
    pipeline = workflow.build_pipeline([StubExtractor()], spec=spec, mode="real")
    fake_s3 = FakeS3()
    with (
        closing(SqliteCaseStore(tmp_path / "cases.db")) as case_store,
        closing(SqliteCohortStore(tmp_path / "cohorts.db")) as cohort_store,
        closing(SqliteImportPreviewStore(tmp_path / "previews.db")) as preview_store,
    ):
        service = Service(case_store, S3BlobStore("packets", client=fake_s3), pipeline, spec, mode="real")
        app = create_app(service, auth_mode="cognito_jwt",
                         principal_dependency=auth.make_principal_dependency("cognito_jwt"),
                         cohort_store=cohort_store, preview_store=preview_store)
        claims = {
            actor: {"iss": "https://issuer.test/pool", "sub": f"counselor-{actor}", "exp": int(time.time()) + 3600}
            for actor in ("a", "b", "no-school", "expired", "bad-exp", "missing-exp")
        }
        claims["a"]["custom:school_id"] = "scope-test-alpha"
        claims["b"]["custom:school_id"] = "scope-test-beta"
        claims["expired"].update(exp=0, **{"custom:school_id": "scope-test-beta"})
        claims["bad-exp"].update(exp="NaN", **{"custom:school_id": "scope-test-beta"})
        claims["missing-exp"]["custom:school_id"] = "scope-test-beta"
        del claims["missing-exp"]["exp"]

        async def gateway(scope, receive, send):
            if scope["type"] == "http":
                bearer = dict(scope["headers"]).get(b"authorization", b"").removeprefix(b"Bearer ").decode()
                if bearer in claims:
                    scope["aws.event"] = {"requestContext": {"authorizer": {"jwt": {"claims": claims[bearer]}}}}
            await app(scope, receive, send)

        with TestClient(gateway) as client:
            def send(actor, method, path, **options):
                headers = dict(options.pop("headers", {}))
                if actor != "none":
                    headers["Authorization"] = f"Bearer {actor}"
                return client.request(method, path, headers=headers, **options)

            def setup(actor, method, path, expect_rows=None, **options):
                response = send(actor, method, path, **options)
                assert response.status_code == 200, (method, path, response.text)
                return response.json()

            def stage(actor, signed):
                key = urlsplit(signed["url"]).path.lstrip("/")
                fake_s3.put_object(Bucket="packets", Key=key, Body=PACKET)

            a = seed_school("a", "offline", setup, stage)
            b = seed_school("b", "offline", setup, stage)
            yield app, service, fake_s3, send, a, b


def test_every_api_route_is_public_or_tenant_checked(configured_app):
    app, _, _, _, a, b = configured_app
    inventory = set()
    for route in app.routes:
        if isinstance(route, Mount):
            inventory.add(("MOUNT", route.path))
        else:
            assert isinstance(route, APIRoute), route
            inventory.update((method, route.path) for method in route.methods)
    matrix = probes(a, b)
    protected = {(p.method, p.route) for p in matrix if p.actor == "b"}
    public = {("MOUNT" if p.route == "" else p.method, p.route)
              for p in matrix if p.actor == "none" and p.expected == (200,)}
    assert public == PUBLIC_ROUTES
    assert public.isdisjoint(protected)
    assert inventory == public | protected


@pytest.mark.parametrize("name", [
    p.name for p in probes(School.placeholders("a"), School.placeholders("b")) if p.actor not in GATEWAY_ONLY
])
def test_school_isolation_matrix(configured_app, name):
    _, _, _, send, a, b = configured_app
    probe = next(p for p in probes(a, b) if p.name == name)
    response = send(probe.actor, probe.method, probe.path, **probe.request)
    result = probe.result(response.status_code, response.content, private=private_markers(a))
    assert result["pass"], (result, response.text)


def test_owner_can_read_document_and_confirm_presigned_upload(configured_app):
    _, _, _, send, a, _ = configured_app
    response = send("a", "GET", f"/cases/{a.uploaded}/source")
    assert response.status_code == 200 and response.content == PACKET
    response = send("a", "GET", f"/cases/{a.uploaded}/pages/1.png")
    assert response.status_code == 200 and response.headers["content-type"] == "image/png"
    assert a.upload_key == school_upload_key(a.school_id)
    response = send("a", "POST", "/cases/from-s3", json={"blob_key": a.upload_key, "filename": "invented.png"})
    assert response.status_code == 200 and response.json()["school_id"] == a.school_id
    response = send("a", "POST", f"/cases/{a.roster}/attach-s3",
                    json={"blob_key": a.upload_key, "filename": "invented.png"})
    assert response.status_code == 200 and response.json()["status"] == "uploaded"


def test_foreign_s3_key_is_denied_without_storage_lookup(configured_app):
    _, _, blobs, send, a, b = configured_app
    blobs.reads.clear()
    for path in ("/cases/from-s3", f"/cases/{b.roster}/attach-s3"):
        response = send("b", "POST", path, json={"blob_key": a.upload_key, "filename": "invented.png"})
        assert response.status_code == 403
    assert blobs.reads == []


def test_staged_blob_digest_is_checked_on_confirmation(configured_app):
    _, _, blobs, send, a, _ = configured_app
    blobs.put_object(Bucket="packets", Key=f"blobs/{a.upload_key}", Body=PACKET + b"mismatch")
    for path in ("/cases/from-s3", f"/cases/{a.roster}/attach-s3"):
        response = send("a", "POST", path, json={"blob_key": a.upload_key, "filename": "invented.png"})
        assert response.status_code == 422


@pytest.mark.parametrize("actor", ["bad-exp", "missing-exp"])
def test_invalid_expiry_fails_closed(configured_app, actor):
    _, _, _, send, _, _ = configured_app
    assert send(actor, "GET", "/settings").status_code == 401


def test_missing_school_is_rejected_before_resource_lookup(configured_app):
    _, _, _, send, a, _ = configured_app
    assert send("no-school", "GET", f"/cases/{a.roster}").status_code == 403
    assert send("no-school", "GET", "/cases/nonexistent").status_code == 403


def test_verified_actor_is_written_to_audit(configured_app):
    _, _, _, send, a, b = configured_app
    response = send("b", "POST", f"/cases/{b.roster}/participating", headers={"X-Actor": a.actor},
                    json={"participating": True, "reason": "Audit attribution check"})
    assert response.status_code == 200
    assert response.json()["audit"][-1]["actor"] == b.actor


def test_cloud_student_lists_and_imports_exclude_unassigned_cases(configured_app):
    _, service, _, send, _, b = configured_app
    row = RosterRow(key="9000123", kind="unknown", source_row=2,
                    values={"student_id": "9000123", "first_name": "Heather", "last_name": "Legacycheck"})
    case, _ = service.create_or_update_roster_case(
        row.key, [row.model_dump()], "legacy-import", cohort_id=b.cohort,
    )
    path = f"/cohorts/{b.cohort}"
    response = send("b", "GET", f"{path}/students")
    assert response.status_code == 200 and case.id not in response.text
    assert send("b", "GET", f"/cases/{case.id}").status_code == 403
    csv = b"Student ID,Student Name\n9000123,Heather Legacycheck\n"
    response = send("b", "POST", f"{path}/imports/preview", files={"file": ("legacy.csv", csv, "text/csv")})
    assert response.status_code == 200 and case.id not in response.text
    preview = response.json()
    assert len(preview["new_students"]) == 1


def test_confirm_cannot_claim_legacy_case_added_after_preview(configured_app):
    _, service, _, send, _, b = configured_app
    path = f"/cohorts/{b.cohort}"
    csv = b"Student ID,Student Name\n9000123,Heather Legacycheck\n"
    response = send("b", "POST", f"{path}/imports/preview", files={"file": ("legacy.csv", csv, "text/csv")})
    assert response.status_code == 200
    preview = response.json()
    assert len(preview["new_students"]) == 1
    case, _ = service.create_or_update_roster_case("9000123", [], "legacy-import", cohort_id=b.cohort)
    response = send("b", "POST", f"{path}/imports/{preview['preview_id']}/confirm", json={})
    assert response.status_code == 200 and response.json()["students_created"] == 1
    assert service.get_case(case.id).school_id is None


def test_confirm_checks_automatically_matched_case_again(configured_app):
    _, service, _, send, _, b = configured_app
    row = RosterRow(key="9000123", kind="unknown", source_row=2,
                    values={"student_id": "9000123", "first_name": "Heather", "last_name": "Legacycheck"})
    case, _ = service.create_or_update_roster_case(
        row.key, [row.model_dump()], b.actor, school_id=b.school_id, cohort_id=b.cohort,
    )
    path = f"/cohorts/{b.cohort}"
    csv = b"Student ID,Student Name\n9000123,Heather Legacycheck\n"
    response = send("b", "POST", f"{path}/imports/preview", files={"file": ("legacy.csv", csv, "text/csv")})
    assert response.status_code == 200
    preview = response.json()
    assert preview["updated_students"][0]["case_id"] == case.id
    _, version = service.store.get(case.id)
    service.store.save(case.model_copy(update={"school_id": None}), expected_version=version)
    response = send("b", "POST", f"{path}/imports/{preview['preview_id']}/confirm", json={})
    assert response.status_code == 403
    assert service.get_case(case.id).school_id is None


def test_manual_match_can_only_use_roster_keys_from_own_school(configured_app):
    _, service, _, send, a, b = configured_app
    case, version = service.store.get(b.packet)
    service.store.save(case.model_copy(update={"status": "processed"}), expected_version=version)
    path = f"/cases/{case.id}/match"
    response = send("b", "POST", path, json={"roster_id": a.roster_key, "reason": "Scope check"})
    assert response.status_code in (403, 404)
    assert service.get_case(case.id).roster_id is None
    response = send("b", "POST", path, json={"roster_id": b.roster_key, "reason": "Scope check"})
    assert response.status_code == 200 and response.json()["roster_id"] == b.roster_key


@pytest.mark.parametrize("backend", ["sqlite", "dynamodb"])
def test_cohort_store_rejects_cross_school_write_after_lookup(backend):
    store = SqliteCohortStore(":memory:") if backend == "sqlite" else DynamoDbCohortStore("cohorts", FakeCohortTable())
    first = Cohort(id="shared-id", school_id="school-a", school_name="Fictional A", academic_year="2026-2027")
    second = first.model_copy(update={"school_id": "school-b", "school_name": "Fictional B"})
    try:
        with pytest.raises(KeyError):
            store.get(first.id)
        store.save(first)
        # The other school had already seen the key missing when the first request won the race.
        with pytest.raises(PermissionError):
            store.save(second)
        updated = first.model_copy(update={"school_name": "Fictional A update"})
        assert store.save(updated) == store.get(first.id) == updated
    finally:
        if backend == "sqlite":
            store.close()


def test_same_school_staged_key_with_noncanonical_suffix_is_rejected(configured_app):
    _, _, blobs, send, a, _ = configured_app
    blobs.reads.clear()
    key = f"{a.upload_key.removesuffix(DIGEST)}{DIGEST}/extra"
    response = send("a", "POST", "/cases/from-s3", json={"blob_key": key, "filename": "invented.png"})
    assert response.status_code == 403
    assert blobs.reads == []


@pytest.mark.parametrize("gateway_rejects_invalid_tokens", [True, False])
def test_live_checker_outputs_report_and_status_offline(
    configured_app, monkeypatch, tmp_path, capsys, gateway_rejects_invalid_tokens,
):
    _, _, blobs, send, a, b = configured_app
    client_class = httpx.Client
    token_actors = {}
    options = []
    for actor, school in (("a", a), ("b", b)):
        claims = json.dumps({"custom:school_id": school.school_id}).encode()
        payload = base64.urlsafe_b64encode(claims).decode().rstrip("=")
        token = f"fixture.{payload}.signature-{actor}"
        token_actors[token] = actor
        token_file = tmp_path / f"{actor}.json"
        token_file.write_text(json.dumps({"id_token": token}))
        options.extend([f"--token-{actor}", str(token_file)])

    def dispatch(request):
        if request.url.host == "storage.test":
            assert "authorization" not in request.headers
            blobs.put_object(Bucket="packets", Key=request.url.path.lstrip("/"), Body=request.content)
            return httpx.Response(200)
        assert request.url.host == "dev.test"
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if token and token not in token_actors and gateway_rejects_invalid_tokens:
            return httpx.Response(401)
        actor = token_actors.get(token, "b" if token else "none")
        headers = {name: value for name, value in request.headers.items() if name != "authorization"}
        return send(actor, request.method, request.url.raw_path.decode(), content=request.content, headers=headers)

    transport = httpx.MockTransport(dispatch)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_class(transport=transport, **kwargs))
    output = tmp_path / "report.json"
    assert main(["--url", "https://dev.test", "--out", str(output), *options]) == int(not gateway_rejects_invalid_tokens)
    report = json.loads(output.read_text())
    assert {actor for actor in report["created"]} == {"a", "b"}
    assert not report.get("error")
    failures = {p["principal"] for p in report["probes"] if p["pass"] is False}
    assert failures == (set() if gateway_rejects_invalid_tokens else GATEWAY_ONLY)
    stdout = capsys.readouterr().out
    for token in token_actors:
        assert token not in output.read_text()
        assert token not in stdout
