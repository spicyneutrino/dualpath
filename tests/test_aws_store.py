"""Offline unit tests for DynamoDbCaseStore, S3BlobStore, and SqsJobQueue using in-memory fakes."""

from __future__ import annotations

import io
import json
import re
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError

from dualpath.aws_store import (
    DynamoDbCaseStore, DynamoDbCohortStore, DynamoDbImportPreviewStore, S3BlobStore, SqsJobQueue,
)
from dualpath.cohorts import Cohort, StagedImport, summarize_cohort_student
from dualpath.documents import sha256
from dualpath.domain import AuditEvent, CourseParticipation, Issue, StudentCase
from dualpath.store import SqliteCaseStore, StaleCaseError
from dualpath.synth.cohort import cohort_students


class FakeDdb:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def get_item(self, *, TableName, Key, ConsistentRead=False):
        item = self.items.get(Key["pk"]["S"])
        return {"Item": dict(item)} if item else {}

    def put_item(self, *, TableName, Item, ConditionExpression=None, ExpressionAttributeNames=None,
                 ExpressionAttributeValues=None):
        pk = Item["pk"]["S"]
        existing = self.items.get(pk)
        if ConditionExpression == "attribute_not_exists(pk)" and existing is not None:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "exists"}}, "PutItem")
        if ConditionExpression == "#v = :expected":
            expected = ExpressionAttributeValues[":expected"]["N"]
            if existing is None or existing["version"]["N"] != expected:
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "stale"}}, "PutItem")
        self.items[pk] = dict(Item)
        return {}

    def transact_write_items(self, *, TransactItems):
        before = self.items.copy()
        for index, action in enumerate(TransactItems):
            put = action["Put"].copy()
            try:
                if put.get("ConditionExpression") == "attribute_not_exists(pk) OR #owner = :owner":
                    item = put["Item"]
                    existing = self.items.get(item["pk"]["S"])
                    if existing is not None and existing["owner"] != item["owner"]:
                        raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
                    self.items[item["pk"]["S"]] = item.copy()
                else:
                    self.put_item(**put)
            except ClientError as exc:
                self.items = before
                reasons = [{"Code": "ConditionalCheckFailed" if i == index else "None"}
                           for i in range(len(TransactItems))]
                raise ClientError({"Error": {"Code": "TransactionCanceledException"},
                                   "CancellationReasons": reasons}, "TransactWriteItems") from exc
        return {}

    @staticmethod
    def _matches(item, expression, names, values):
        for clause in expression.split(" AND "):
            if clause.startswith("NOT "):
                if FakeDdb._matches(item, clause[4:], names, values):
                    return False
                continue
            if match := re.fullmatch(r"(attribute_not_exists|begins_with|contains)\(([^,)]+)(?:, (:[^)]+))?\)", clause):
                function, name, token = match.groups()
                attribute = item.get(names.get(name, name))
                if function == "attribute_not_exists":
                    if attribute is not None:
                        return False
                elif attribute is None:
                    return False
                elif function == "contains":
                    if values[token]["S"] not in (attribute.get("S") or attribute.get("SS", [])):
                        return False
                elif not attribute["S"].startswith(values[token]["S"]):
                    return False
                continue
            name, operator, token = clause.split()
            actual = item.get(names.get(name, name))
            expected = values[token]
            if actual is None:
                return False
            if operator == "=" and actual != expected:
                return False
            if operator == ">" and not Decimal(actual["N"]) > Decimal(expected["N"]):
                return False
            if operator == "<=" and not Decimal(actual["N"]) <= Decimal(expected["N"]):
                return False
            assert operator in {"=", ">", "<="}
        return True

    @staticmethod
    def _project(item, projection, names):
        if projection is None:
            return dict(item)
        fields = [names.get(field, field) for field in projection.split(", ")]
        return {field: item[field] for field in fields if field in item}

    def scan(self, *, TableName, FilterExpression, ExpressionAttributeValues, ProjectionExpression=None):
        return {"Items": [
            self._project(item, ProjectionExpression, {}) for item in self.items.values()
            if self._matches(item, FilterExpression, {}, ExpressionAttributeValues)
        ]}

    def query(self, *, TableName, IndexName, KeyConditionExpression, FilterExpression,
              ExpressionAttributeValues, ProjectionExpression=None, ExpressionAttributeNames=None,
              Limit=None, ExclusiveStartKey=None):
        names = ExpressionAttributeNames or {}
        partition, sort_key = {
            "gsi_cohort": ("cohort_id", "student_sort"),
            "gsi_school": ("school_id", "updated_at"),
        }[IndexName]
        keys = (partition, sort_key, "pk")
        assert KeyConditionExpression.startswith(f"{partition} = ")
        items = sorted(
            (item for item in self.items.values() if all(key in item for key in keys)
             and self._matches(item, KeyConditionExpression, names, ExpressionAttributeValues)),
            key=lambda item: tuple(item[key]["S"] for key in keys[1:]),
        )
        if ExclusiveStartKey:
            offset = next(i for i, item in enumerate(items)
                          if all(item[key] == ExclusiveStartKey[key] for key in keys))
            items = items[offset + 1:]
        evaluated = items[:Limit]
        response = {"Items": [
            self._project(item, ProjectionExpression, names) for item in evaluated
            if self._matches(item, FilterExpression, names, ExpressionAttributeValues)
        ]}
        if "is_merged" in FilterExpression:
            assert ProjectionExpression is not None
            assert "snapshot" not in [names.get(field, field) for field in ProjectionExpression.split(", ")]
        if Limit is not None and len(evaluated) == Limit:
            response["LastEvaluatedKey"] = {key: evaluated[-1][key] for key in keys}
        return response

    def update_item(self, *, TableName, Key, ConditionExpression, UpdateExpression,
                    ExpressionAttributeValues, ReturnValues):
        item = self.items.get(Key["pk"]["S"], {})
        if not self._matches(item, ConditionExpression, {}, ExpressionAttributeValues):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        assert UpdateExpression.startswith("SET ")
        for assignment in UpdateExpression[4:].split(", "):
            field, _, token = assignment.split()
            item[field] = ExpressionAttributeValues[token]
        assert ReturnValues == "ALL_NEW"
        return {"Attributes": dict(item)}

    def delete_item(self, *, TableName, Key, ReturnValues):
        assert ReturnValues == "ALL_OLD"
        item = self.items.pop(Key["pk"]["S"], None)
        return {"Attributes": item} if item else {}


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict] = {}

    def put_object(self, *, Bucket, Key, Body, ServerSideEncryption=None):
        self.objects[(Bucket, Key)] = {"Body": Body, "SSE": ServerSideEncryption}
        return {}

    def get_object(self, *, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise KeyError(Key)
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)]["Body"])}

    def head_object(self, *, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {}

    def delete_object(self, *, Bucket, Key):
        self.objects.pop((Bucket, Key), None)
        return {}

    def generate_presigned_url(self, ClientMethod, Params, ExpiresIn):
        return f"https://s3.test/{Params['Bucket']}/{Params['Key']}?expires={ExpiresIn}&sse={Params['ServerSideEncryption']}"


class FakeSqs:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    def send_message(self, *, QueueUrl, MessageBody):
        msg_id = f"msg-{len(self.messages) + 1}"
        self.messages.append({"QueueUrl": QueueUrl, "MessageId": msg_id, "Body": MessageBody})
        return {"MessageId": msg_id}


def test_dynamodb_case_store_crud_and_optimistic_locking():
    fake = FakeDdb()
    store = DynamoDbCaseStore("dualpath-cases", client=fake)
    case = StudentCase(id="c1", extraction_mode="real", cohort_id="fall-2026", institution_id="partner-cc")

    assert store.save(case, expected_version=None) == 1
    with pytest.raises(StaleCaseError):
        store.save(case, expected_version=None)

    loaded, ver = store.get("c1")
    assert ver == 1 and loaded.cohort_id == "fall-2026" and loaded.institution_id == "partner-cc"

    case.status = "processed"
    assert store.save(case, expected_version=1) == 2
    with pytest.raises(StaleCaseError):
        store.save(case, expected_version=1)

    with pytest.raises(KeyError):
        store.get("missing")
    assert [c.id for c in store.list()] == ["c1"]


@pytest.mark.parametrize("backend", ["sqlite", "dynamodb"])
def test_roster_identity_claim_and_case_update_are_atomic(tmp_path, backend):
    store = SqliteCaseStore(tmp_path / "cases.sqlite") if backend == "sqlite" else DynamoDbCaseStore("cases", client=FakeDdb())
    first = StudentCase(id="c1", extraction_mode="real", cohort_id="fall-2026")
    second = StudentCase(id="c2", extraction_mode="real", cohort_id="fall-2026")
    identity = ("act", "act:invented-01")
    store.save(first, expected_version=None)
    with pytest.raises(StaleCaseError):
        store.save(first, expected_version=None, roster_identity=identity)
    assert store.save(second, expected_version=None, roster_identity=identity) == 1
    with pytest.raises(StaleCaseError, match="already assigned"):
        store.save(first, expected_version=1, roster_identity=identity)
    assert store.get(first.id)[1] == 1
    assert store.save(second, expected_version=1, roster_identity=identity) == 2
    if isinstance(store, SqliteCaseStore):
        store.close()


def test_s3_blob_store_digest_sse_and_presign():
    fake = FakeS3()
    blobs = S3BlobStore("dualpath-bucket", client=fake)
    data = b"%PDF-1.4 invented"
    key = f"sha256/{sha256(data)}"

    assert not blobs.exists(key)
    assert blobs.put(key, data) == key
    assert blobs.get(key) == data
    assert blobs.exists(key)
    assert fake.objects[("dualpath-bucket", f"blobs/{key}")]["SSE"] == "AES256"

    with pytest.raises(ValueError, match="SHA-256"):
        blobs.put(f"sha256/{'0' * 64}", data)
    with pytest.raises(ValueError, match="Invalid blob key"):
        blobs.put("../escape", data)

    signed = blobs.presign_put(key, "application/pdf", expires_in=120)
    assert "sse=AES256" in signed["url"] and signed["headers"]["x-amz-server-side-encryption"] == "AES256"


def test_sqs_job_queue_enqueue_and_parse():
    fake = FakeSqs()
    q = SqsJobQueue("https://sqs.us-east-1.amazonaws.com/111122223333/dualpath-q", client=fake)
    mid = q.enqueue_process("case-1", "iss#sub-1")
    assert mid == "msg-1"
    parsed = q.parse_event({"Records": [{"messageId": mid, "body": fake.messages[0]["Body"]}]})
    assert parsed == [{"message_id": "msg-1", "action": "process", "case_id": "case-1", "actor": "iss#sub-1", "detail": {}}]

def test_300_student_dashboard_parity(tmp_path, monkeypatch):
    fake = FakeDdb()
    ddb = DynamoDbCaseStore("cases", client=fake)
    sqlite = SqliteCaseStore(tmp_path / "cases.db")

    def unexpected_scan(**kwargs):
        pytest.fail("Dashboard performed a table scan")

    monkeypatch.setattr(fake, "scan", unexpected_scan)
    for i, student in enumerate(cohort_students(300)):
        case = StudentCase(
            id=f"case-{i:03}", school_id="north" if i < 275 else "south", cohort_id="fall",
            institution_id="partner" if i % 2 else "" if i == 0 else None,
            status="processed" if i % 2 else "uploaded",
            roster_id=f"roster-{i:03}" if i % 2 else "" if i == 276 else None,
            merged_into="case-000" if i in {49, 99} else None,
            dual_credit_participating=i % 3 == 0,
            roster_records=[{"values": {
                "first_name": student.first_name, "last_name": student.last_name, "student_id": student.student_id,
                "local_student_id": student.local_student_id, "act_id": student.act_id, "grade_level": "11",
                "weighted_gpa": "3.7", "unweighted_gpa": "3.5", "act_composite": "25",
            }}],
            audit=[AuditEvent(kind="upload", actor="test", detail={"filename": f"packet-{i:03}.pdf"})]
            if i % 4 == 0 else [],
            issues=[Issue(kind="missing", message="Invented missing item", severity="blocking")]
            if i % 7 == 0 else [],
            participations=[CourseParticipation(course_id="fictional-course")] if i % 3 == 0 else [],
        )
        sqlite.save(case, expected_version=None)
        ddb.save(case, expected_version=None)
    rows = [summarize_cohort_student(case) for case in sqlite.list() if not case.merged_into]
    rows.sort(key=lambda row: (row["student_name"].casefold(), row["case_id"]))

    def pages(**filters):
        cursor = None
        while True:
            page, cursor = ddb.query_cohort_summaries("fall", limit=50, cursor=cursor, **filters)
            if cursor:
                assert len(page) == 50
            yield from page
            if cursor is None:
                return

    assert len(rows) == 298
    assert list(pages()) == rows
    for argument, field in (("participating", "dual_credit_participating"), ("has_packet", "has_packet"),
                            ("has_issues", "open_issue_count")):
        for flag in (True, False):
            assert list(pages(**{argument: flag})) == [row for row in rows if bool(row[field]) == flag]
    for field in ("student_name", "student_id", "local_student_id", "act_id", "roster_id", "filename"):
        value = next(row[field] for row in rows if row[field])
        assert list(pages(q=f" {value.upper()} ")) == [row for row in rows if value in (row[field] or "")]
    assert list(pages(institution_id="")) == [row for row in rows if row["institution_id"] == ""]
    assert list(pages(school_id="south", status="processed", institution_id="partner")) == [
        row for row in rows if row["school_id"] == "south" and row["status"] == "processed"
        and row["institution_id"] == "partner"
    ]
    school, cursor = ddb.query_school_summaries("south", unmatched_only=True, status="uploaded")
    assert cursor is None
    assert sorted(school, key=lambda row: row["case_id"]) == sorted([
        row for row in rows if row["school_id"] == "south" and row["has_packet"]
        and not row["roster_linked"] and row["status"] == "uploaded"
    ], key=lambda row: row["case_id"])
    # Every invented case carries roster records, so none is an unmatched packet.
    assert school == []


def test_dynamodb_dashboard_ambiguity_and_cursor_scope():
    fake = FakeDdb()
    store = DynamoDbCaseStore("cases", client=fake)
    for i in range(4):
        store.save(StudentCase(
            id=f"case-{i}", school_id="fictional", cohort_id="alpha",
            roster_records=[{"values": {"grade_level": str(11 + i % 2)}}],
            issues=[Issue(kind="ambiguous_match", message="Fictional ambiguity", resolved=i == 2)]
            if i in (0, 2) else [],
        ), expected_version=None)
    del fake.items["CASE#case-0"]["ambiguous_identity"]  # Legacy item written before the projection changed.

    first, cursor = store.query_cohort_summaries("alpha", limit=2)
    last, final = store.query_cohort_summaries("alpha", limit=2, cursor=cursor)
    assert cursor is not None and final is None
    assert [row["case_id"] for row in first + last] == ["case-0", "case-1", "case-2", "case-3"]
    with pytest.raises(ValueError, match="Invalid dashboard cursor"):
        store.query_cohort_summaries("beta", cursor=cursor)
    ambiguous, final = store.query_cohort_summaries("alpha", grade_level="11", ambiguous_identity=True)
    assert [row["case_id"] for row in ambiguous] == ["case-0"]
    assert final is None
    clear, _ = store.query_cohort_summaries("alpha", grade_level="11", ambiguous_identity=False)
    assert [row["case_id"] for row in clear] == ["case-2"]


def test_dynamodb_cohort_store():
    fake = FakeDdb()
    cohorts = DynamoDbCohortStore("cases", client=fake)
    cohort = Cohort(id="fall", school_id="north", school_name="Fictional North", academic_year="2026")
    other = cohort.model_copy(update={"id": "spring", "school_id": "south"})
    assert cohorts.save(cohort) == cohort
    cohorts.save(other)
    DynamoDbCaseStore("cases", client=fake).save(
        StudentCase(id="case", school_id="north", cohort_id="fall"), expected_version=None,
    )
    assert cohorts.get("fall") == cohort
    assert cohorts.list() == [cohort, other]
    assert cohorts.list(school_id="north") == [cohort]
    with pytest.raises(KeyError):
        cohorts.get("missing")


@pytest.mark.parametrize("use_s3", [False, True])
def test_preview_scope_expiry_and_idempotent_confirm(monkeypatch, use_s3):
    now = 1000
    monkeypatch.setattr("dualpath.aws_store.time.time", lambda: now)
    fake = FakeDdb()
    s3 = FakeS3()
    blobs = S3BlobStore("bucket", client=s3)
    store = DynamoDbImportPreviewStore("cases", blobs if use_s3 else None, fake)
    staged = StagedImport(
        preview_id="preview", cohort_id="fall", filename="fictional.csv", sha256="a" * 64,
        kind="sis", row_count=1, student_count=1, new_students=[{"name": "Fictional Student"}],
    )
    scope = {"cohort_id": "fall", "school_id": "north", "actor": "counselor"}
    meta = store.put(staged, school_id="north", actor="counselor", ttl_seconds=10)
    assert meta["expires_at"] == 1010
    assert store.get("preview", **scope) == (staged, meta)
    if use_s3:
        assert len(s3.objects) == 1
        assert next(iter(s3.objects.values()))["SSE"] == "AES256"
        assert "payload" not in fake.items["PREVIEW#preview"]
    for key in scope:
        wrong_scope = {**scope, key: "wrong"}
        with pytest.raises(PermissionError):
            store.get("preview", **wrong_scope)
        with pytest.raises(PermissionError):
            store.mark_confirmed("preview", **wrong_scope, expected_sha256=staged.sha256, result={})
    with pytest.raises(ValueError, match="SHA-256"):
        store.mark_confirmed("preview", **scope, expected_sha256="wrong", result={})
    result = {"created": ["case-1"]}
    assert store.mark_confirmed("preview", **scope, expected_sha256=staged.sha256, result=result) == result
    assert store.mark_confirmed("preview", **scope, expected_sha256=staged.sha256, result={}) == result
    _, confirmed_meta = store.get("preview", **scope)
    assert confirmed_meta["confirmed_at"]
    assert confirmed_meta["confirm_result"] == result
    assert not s3.objects

    for preview_id in ("expired-read", "expired-purge"):
        store.put(staged.model_copy(update={"preview_id": preview_id}), school_id="north", actor="counselor",
                  ttl_seconds=5)
    now = 1005
    with pytest.raises(ValueError, match="expired"):
        store.get("expired-read", **scope)
    with pytest.raises(ValueError, match="expired"):
        store.mark_confirmed("expired-purge", **scope, expected_sha256=staged.sha256, result={})
    assert store.purge_expired() == 2
    with pytest.raises(KeyError):
        store.get("expired-read", **scope)
    assert store.purge_expired() == 0
    assert not s3.objects
    with pytest.raises(ValueError, match="Invalid temporary blob key"):
        blobs.put_temp("../escape", b"fictional")

def test_preview_concurrent_confirmation_returns_winning_result(monkeypatch):
    fake = FakeDdb()
    store = DynamoDbImportPreviewStore("cases", client=fake)
    staged = StagedImport(
        cohort_id="fall", filename="fictional.csv", sha256="a" * 64, kind="sis",
        row_count=1, student_count=1,
    )
    store.put(staged, school_id="north", actor="counselor")
    update = fake.update_item

    def competing_update(**kwargs):
        winning_values = {**kwargs["ExpressionAttributeValues"], ":result": {"S": '{"created": 1}'}}
        update(**{**kwargs, "ExpressionAttributeValues": winning_values})
        return update(**kwargs)

    monkeypatch.setattr(fake, "update_item", competing_update)
    assert store.mark_confirmed(
        staged.preview_id, cohort_id="fall", school_id="north", actor="counselor",
        expected_sha256=staged.sha256, result={"created": 2},
    ) == {"created": 1}


def test_projection_expressions_never_use_bare_reserved_words():
    import re
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "src/dualpath/aws_store.py").read_text()
    reserved = {"snapshot", "status", "name", "data", "state", "cost", "version", "timestamp", "count"}
    for expression in re.findall(r'"ProjectionExpression":\s*"([^"]+)"', source):
        bare = {token.strip().lower() for token in expression.split(",") if not token.strip().startswith("#")}
        assert not bare & reserved, expression
