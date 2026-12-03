"""Follow-up persistence, audit idempotency, API authorization, and compact summary parity."""

from __future__ import annotations

import json
from contextlib import closing

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from dualpath.api import create_app
from dualpath.auth import Principal
from dualpath.aws_store import DynamoDbCaseStore
from dualpath.cohorts import summarize_cohort_student
from dualpath.domain import FollowUp, StudentCase
from dualpath.schema import RecordSpec
from dualpath.service import Pipeline, Service
from dualpath.store import FsBlobStore, SqliteCaseStore

DUE = "2026-12-02T09:00:00-06:00"
DUE_UTC = "2026-12-02T15:00:00+00:00"


def _pipeline() -> Pipeline:
    return Pipeline(
        classify=lambda pages: [], group=lambda classes, filename, sha: [],
        extract=lambda document, source: [], reconcile=lambda records, spec: ({}, []),
        completeness=lambda values, spec, labels: [], match=lambda values: (None, []),
        rules=lambda values: [], rule_issues=lambda results: [], validation=lambda record, document_id: [],
    )


@pytest.fixture
def service(tmp_path) -> Service:
    with closing(SqliteCaseStore(":memory:")) as store:
        yield Service(store, FsBlobStore(tmp_path / "blobs"), _pipeline(),
                      RecordSpec(name="invented", fields=[]), mode="real")


def _case(service: Service, *, school_id: str = "alpha", cohort_id: str = "cohort-a") -> StudentCase:
    return service.create_case("invented.pdf", b"invented packet", "uploader",
                               school_id=school_id, cohort_id=cohort_id)


def _follow_up_events(case: StudentCase):
    return [event for event in case.audit if event.kind == "follow_up"]


def test_follow_up_persists_reloads_and_appears_in_summaries(service):
    case = _case(service)
    updated = service.set_follow_up(case.id, "snooze", DUE, "counselor", "  Check the transcript  ")

    assert updated.follow_up == FollowUp(kind="snooze", due_at=DUE_UTC, note="Check the transcript")
    stored, _ = service.store.get(case.id)
    assert stored.follow_up == updated.follow_up
    assert service.review_summary(case.id).follow_up == updated.follow_up
    assert service.get_case(case.id).follow_up == updated.follow_up

    event = _follow_up_events(stored)[-1]
    assert (event.actor, event.old, event.new) == ("counselor", None, DUE_UTC)
    assert event.detail["action"] == "schedule"

    rows, _ = service.store.query_cohort_summaries("cohort-a", school_id="alpha", limit=10)
    row = next(item for item in rows if item["case_id"] == case.id)
    assert row["follow_up"] == updated.follow_up.model_dump(mode="json")
    assert summarize_cohort_student(stored)["follow_up"] == updated.follow_up.model_dump(mode="json")


def test_follow_up_survives_a_new_sqlite_connection(tmp_path):
    path = tmp_path / "cases.db"
    with closing(SqliteCaseStore(path)) as store:
        service = Service(store, FsBlobStore(tmp_path / "blobs"), _pipeline(),
                          RecordSpec(name="invented", fields=[]), mode="real")
        case = _case(service)
        service.set_follow_up(case.id, "snooze", DUE, "counselor", "Persist me")

    with closing(SqliteCaseStore(path)) as reopened:
        case, _ = reopened.get(case.id)
        assert case.follow_up == FollowUp(kind="snooze", due_at=DUE_UTC, note="Persist me")
        assert _follow_up_events(case)[-1].actor == "counselor"


def test_stale_clear_keeps_the_newer_follow_up(service):
    case = _case(service)
    path = f"/cases/{case.id}/follow-up"
    with TestClient(create_app(service)) as client:
        original = client.post(path, json={"kind": "reminder", "due_at": DUE}).json()
        updated = client.post(path, json={"kind": "snooze", "due_at": DUE}).json()
        assert client.request("DELETE", path, json=original).status_code == 409
        assert client.get(f"/cases/{case.id}").json()["follow_up"] == updated["follow_up"]
        assert client.request("DELETE", path, json=updated).json() == {"follow_up": None}


def test_bulk_follow_up_checks_the_selected_snapshot_and_preserves_newer_notes(service):
    case = _case(service)
    path = f"/cases/{case.id}/follow-up"
    first = {"kind": "reminder", "due_at": DUE, "note": "Call home", "expected_follow_up": None}
    with TestClient(create_app(service)) as client:
        created = client.post(path, json=first).json()["follow_up"]
        assert client.post(path, json=first).status_code == 200
        assert len(_follow_up_events(service.get_case(case.id))) == 1

        replacement = {"kind": "snooze", "due_at": "2026-12-21T12:00:00+00:00", "note": "Call home"}
        assert client.post(path, json={**replacement, "expected_follow_up": None}).status_code == 409
        replaced = client.post(path, json={**replacement, "expected_follow_up": created})
        assert replaced.status_code == 200
        assert replaced.json()["follow_up"] == replacement

        assert client.post(path, json={**replacement, "note": None, "expected_follow_up": created}).status_code == 409
        assert service.get_case(case.id).follow_up == FollowUp(**replacement)
        assert len(_follow_up_events(service.get_case(case.id))) == 2


def test_identical_retry_is_a_no_op_and_reschedule_and_clear_are_audited(service):
    case = _case(service)
    first = service.set_follow_up(case.id, "reminder", DUE, "counselor", "Call home")
    version = service.store.get(case.id)[1]

    retry = service.set_follow_up(case.id, "reminder", DUE, "counselor", "Call home")
    assert retry.follow_up == first.follow_up
    assert len(_follow_up_events(retry)) == 1
    assert service.store.get(case.id)[1] == version

    rescheduled_at = "2026-12-09T12:00:00+00:00"
    rescheduled = service.set_follow_up(case.id, "snooze", rescheduled_at, "second-counselor")
    event = _follow_up_events(rescheduled)[-1]
    assert (event.actor, event.old, event.new) == ("second-counselor", DUE_UTC, rescheduled_at)
    assert event.detail["action"] == "reschedule"
    assert rescheduled.follow_up.kind == "snooze" and rescheduled.follow_up.note is None

    cleared = service.clear_follow_up(case.id, "counselor")
    assert cleared.follow_up is None
    event = _follow_up_events(cleared)[-1]
    assert (event.actor, event.old, event.new) == ("counselor", rescheduled_at, None)
    assert event.detail["action"] == "clear"

    version = service.store.get(case.id)[1]
    assert service.clear_follow_up(case.id, "counselor").follow_up is None
    assert service.store.get(case.id)[1] == version
    assert len(_follow_up_events(service.get_case(case.id))) == 3


def test_overdue_follow_up_is_retained_until_cleared(service):
    case = _case(service)
    service.set_follow_up(case.id, "reminder", "2020-01-01T00:00:00+00:00", "counselor")
    assert service.get_case(case.id).follow_up is not None
    service.clear_follow_up(case.id, "counselor")
    assert service.get_case(case.id).follow_up is None


@pytest.mark.parametrize("due_at", ["2026-12-02T09:00:00", "not-a-timestamp"])
def test_naive_or_invalid_due_at_is_rejected_without_writing(service, due_at):
    case = _case(service)
    audit_length = len(case.audit)
    with pytest.raises(ValueError):
        service.set_follow_up(case.id, "reminder", due_at, "counselor")
    stored = service.get_case(case.id)
    assert stored.follow_up is None
    assert len(stored.audit) == audit_length


def test_legacy_snapshot_and_dashboard_rows_read_as_null(tmp_path):
    with closing(SqliteCaseStore(tmp_path / "legacy.db")) as store:
        legacy = StudentCase(id="legacy-case", school_id="alpha", cohort_id="cohort-a")
        snapshot = legacy.model_dump_json(exclude={"follow_up"})
        assert "follow_up" not in snapshot
        with store._conn:
            store._conn.execute("INSERT INTO cases VALUES (?, ?, ?)", (legacy.id, 1, snapshot))

        case, _ = store.get(legacy.id)
        assert case.follow_up is None
        assert summarize_cohort_student(case)["follow_up"] is None
        cohort_rows, _ = store.query_cohort_summaries("cohort-a", school_id="alpha")
        school_rows, _ = store.query_school_summaries("alpha")
        assert cohort_rows[0]["follow_up"] is None
        assert school_rows[0]["follow_up"] is None


def test_api_round_trip_and_list_projection(service):
    case = _case(service)
    with TestClient(create_app(service)) as client:
        response = client.post(f"/cases/{case.id}/follow-up",
                               json={"kind": "snooze", "due_at": DUE, "note": "Check the transcript"})
        assert response.status_code == 200, response.text
        payload = {"kind": "snooze", "due_at": DUE_UTC, "note": "Check the transcript"}
        assert response.json() == {"follow_up": payload}
        assert client.get(f"/cases/{case.id}").json()["follow_up"] == payload

        entry = next(row for row in client.get("/cases", params={"school_id": "alpha"}).json()
                     if row["id"] == case.id)
        assert entry["follow_up"] == payload
        assert len([event for event in client.get(f"/cases/{case.id}/audit").json()
                    if event["kind"] == "follow_up"]) == 1

        assert client.post(f"/cases/{case.id}/follow-up",
                           json={"kind": "snooze", "due_at": DUE, "note": "Check the transcript"}).is_success
        assert len([event for event in client.get(f"/cases/{case.id}/audit").json()
                    if event["kind"] == "follow_up"]) == 1

        path = f"/cases/{case.id}/follow-up"
        assert client.delete(path).status_code == 422
        cleared = client.request("DELETE", path, json={"follow_up": payload})
        assert cleared.status_code == 200 and cleared.json() == {"follow_up": None}
        assert client.get(f"/cases/{case.id}").json()["follow_up"] is None
        assert client.request("DELETE", path, json={"follow_up": payload}).json() == {"follow_up": None}


@pytest.mark.parametrize("body", [
    {"kind": "snooze", "due_at": "2026-12-02T09:00:00"},
    {"kind": "urgent", "due_at": DUE},
])
def test_api_rejects_naive_or_unknown_follow_up(service, body):
    case = _case(service)
    with TestClient(create_app(service)) as client:
        assert client.post(f"/cases/{case.id}/follow-up", json=body).status_code == 422
    assert service.get_case(case.id).follow_up is None


def test_cross_school_follow_up_writes_are_denied(service):
    own = _case(service, school_id="alpha")
    foreign = _case(service, school_id="beta")

    def principal() -> Principal:
        return Principal(actor="alpha-counselor", display_name="Alpha", tenant_id="alpha",
                         auth_mode="cognito_jwt")

    app = create_app(service, auth_mode="cognito_jwt", principal_dependency=principal)
    with TestClient(app) as client:
        body = {"kind": "reminder", "due_at": DUE}
        assert client.post(f"/cases/{foreign.id}/follow-up", json=body).status_code == 403
        assert client.delete(f"/cases/{foreign.id}/follow-up").status_code == 403
        assert client.post(f"/cases/{own.id}/follow-up", json=body).status_code == 200

    stored = service.get_case(foreign.id)
    assert stored.follow_up is None
    assert _follow_up_events(stored) == []
    assert service.get_case(own.id).follow_up is not None


class FakeDdb:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def put_item(self, *, TableName, Item, ConditionExpression=None, ExpressionAttributeNames=None,
                 ExpressionAttributeValues=None):
        existing = self.items.get(Item["pk"]["S"])
        code = "ConditionalCheckFailedException"
        if ConditionExpression == "attribute_not_exists(pk)" and existing is not None:
            raise ClientError({"Error": {"Code": code, "Message": "exists"}}, "PutItem")
        if ConditionExpression == "#v = :expected" and (
            existing is None or existing["version"]["N"] != ExpressionAttributeValues[":expected"]["N"]
        ):
            raise ClientError({"Error": {"Code": code, "Message": "stale"}}, "PutItem")
        self.items[Item["pk"]["S"]] = dict(Item)

    def get_item(self, *, TableName, Key, ConsistentRead=False):
        item = self.items.get(Key["pk"]["S"])
        return {"Item": dict(item)} if item else {}

    def query(self, *, TableName, IndexName, KeyConditionExpression, FilterExpression,
              ExpressionAttributeValues, ProjectionExpression=None, ExpressionAttributeNames=None,
              Limit=None, ExclusiveStartKey=None):
        cohort = ExpressionAttributeValues[":cid"]["S"]
        items = [dict(item) for item in self.items.values() if item.get("cohort_id", {}).get("S") == cohort]
        return {"Items": items}


def test_dynamo_compact_projection_parity_and_legacy_null():
    fake = FakeDdb()
    store = DynamoDbCaseStore("cases", client=fake)
    case = StudentCase(id="case-1", school_id="alpha", cohort_id="cohort-a")
    case.follow_up = FollowUp(kind="reminder", due_at=DUE, note="Call home")
    store.save(case, expected_version=None)

    rows, cursor = store.query_cohort_summaries("cohort-a", limit=10)
    assert cursor is None
    assert rows == [summarize_cohort_student(case)]
    assert rows[0]["follow_up"] == {"kind": "reminder", "due_at": DUE_UTC, "note": "Call home"}

    item = fake.items["CASE#case-1"]
    del item["follow_up"]
    rows, _ = store.query_cohort_summaries("cohort-a", limit=10)
    assert rows[0]["follow_up"] is None

    snapshot = json.loads(item["snapshot"]["S"])
    snapshot.pop("follow_up")
    item["snapshot"]["S"] = json.dumps(snapshot)
    assert store.get("case-1")[0].follow_up is None
