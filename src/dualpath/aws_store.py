"""AWS persistence adapters implementing `store.CaseStore`, `store.BlobStore`, and an SQS job queue.

Boto3 clients are injectable for offline tests and created lazily from `AWS_REGION` when omitted.
Document and student content is never logged here."""

from __future__ import annotations

import base64
import json
import os
import re
import time
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from botocore.exceptions import ClientError

from .cohorts import Cohort, StagedImport, summarize_cohort_student
from .documents import sha256
from .domain import StudentCase
from .store import ROSTER_LINK_CONFLICT, StaleCaseError

_KEY_RX = re.compile(r"(?:schools/[0-9a-f]{64}/)?sha256/[0-9a-f]{64}")


_SUMMARY_FIELDS = (
    "case_id", "student_name", "roster_id", "student_id", "local_student_id", "act_id",
    "grade_level", "weighted_gpa", "unweighted_gpa", "act_composite", "status",
    "school_id", "cohort_id", "institution_id", "program_id", "dual_credit_participating",
    "has_packet", "filename", "documents_count", "participations_count",
    "participation_states", "follow_up", "open_issue_count", "blocking_issue_count", "ambiguous_identity",
    "roster_linked", "program_rules",
)
_OPTIONAL_IDS = {"school_id", "cohort_id", "institution_id", "program_id", "roster_id"}


def _attribute(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, int):
        return {"N": str(value)}
    if value is None:
        return {"NULL": True}
    return {"S": value if isinstance(value, str) else json.dumps(value)}


def _summary(item: dict[str, Any]) -> dict[str, Any]:
    row = {}
    for field in _SUMMARY_FIELDS:
        attribute = item.get(field, {})
        if "N" in attribute:
            row[field] = int(attribute["N"])
        elif "BOOL" in attribute:
            row[field] = attribute["BOOL"]
        elif field == "participation_states":
            row[field] = json.loads(attribute["S"])
        elif field == "follow_up":
            row[field] = json.loads(attribute["S"]) if "S" in attribute else None
        elif field == "program_rules":
            row[field] = json.loads(attribute["S"]) if "S" in attribute else []
        else:
            row[field] = attribute.get("S")
    for field in item.get("empty_summary_ids", {}).get("SS", []):
        row[field] = ""
    return row


def _pages(operation: Any, **kwargs: Any):
    while True:
        page = operation(**kwargs)
        yield from page.get("Items", [])
        key = page.get("LastEvaluatedKey")
        if not key:
            return
        kwargs["ExclusiveStartKey"] = key


def _client(service: str, client: Any | None) -> Any:
    if client is not None:
        return client
    import boto3
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
    return boto3.client(service, region_name=region)


class _DynamoDbTable:
    def __init__(self, table_name: str, client: Any | None = None) -> None:
        if not table_name.strip():
            raise ValueError("table_name is required")
        self.table_name = table_name
        self._client = client

    def _ddb(self) -> Any:
        self._client = _client("dynamodb", self._client)
        return self._client


class DynamoDbSpendLedger(_DynamoDbTable):
    """Atomically maintain the budget counter and the individual call entries."""

    _total_key = {"pk": {"S": "LEDGER"}, "sk": {"S": "TOTAL"}}

    @staticmethod
    def call_item(record: Any, case_id: str | None) -> dict:
        item = {
            "pk": {"S": "LEDGER"},
            "sk": {"S": f"{time.time_ns()}#{record.request_sha}"},
            "cost": {"N": str(record.est_cost_usd)},
            "est_cost": {"N": str(record.est_cost_usd)},
            "model": {"S": record.model},
            "stage": {"S": record.stage},
            "cache_hit": {"BOOL": False},
            "state": {"S": "reserved"},
        }
        if case_id is not None:
            item["case_id"] = {"S": case_id}
        return item

    def _transact(self, *actions: dict) -> None:
        client = self._ddb()
        token = uuid4().hex
        for attempt in range(5):
            try:
                client.transact_write_items(TransactItems=list(actions), ClientRequestToken=token)
                return
            except ClientError as exc:
                conflict = any(r.get("Code") == "TransactionConflict"
                               for r in exc.response.get("CancellationReasons") or [])
                if not conflict or attempt == 4:
                    raise
                time.sleep(0.01 * 2**attempt)

    def reserve(self, item: dict, budget_usd: float) -> None:
        from .runtime import BudgetExceeded

        estimate = Decimal(item["est_cost"]["N"])
        available = Decimal(str(budget_usd)) - estimate
        if available < 0:
            raise BudgetExceeded(f"Cloud call estimate exceeds the ${budget_usd} budget")
        try:
            self._transact(
                {"Update": {
                    "TableName": self.table_name,
                    "Key": self._total_key,
                    "UpdateExpression": "ADD total_cost :estimate",
                    "ConditionExpression": "attribute_not_exists(total_cost) OR total_cost <= :available",
                    "ExpressionAttributeValues": {":estimate": {"N": str(estimate)}, ":available": {"N": str(available)}},
                }},
                {"Put": {
                    "TableName": self.table_name, "Item": item,
                    "ConditionExpression": "attribute_not_exists(pk)",
                }},
            )
        except ClientError as exc:
            reasons = exc.response.get("CancellationReasons") or []
            if reasons and reasons[0].get("Code") == "ConditionalCheckFailed":
                raise BudgetExceeded(f"Cloud spend plus this call estimate exceeds the ${budget_usd} budget") from exc
            raise

    def settle(self, item: dict, actual_cost: float) -> None:
        actual = Decimal(str(actual_cost))
        delta = actual - Decimal(item["est_cost"]["N"])
        self._transact(
            {"Update": {
                "TableName": self.table_name,
                "Key": self._total_key,
                "UpdateExpression": "ADD total_cost :delta",
                "ExpressionAttributeValues": {":delta": {"N": str(delta)}},
            }},
            {"Update": {
                "TableName": self.table_name,
                "Key": {"pk": item["pk"], "sk": item["sk"]},
                "UpdateExpression": "SET #cost = :actual, #state = :settled",
                "ConditionExpression": "#state = :reserved",
                "ExpressionAttributeNames": {"#cost": "cost", "#state": "state"},
                "ExpressionAttributeValues": {
                    ":actual": {"N": str(actual)}, ":settled": {"S": "settled"}, ":reserved": {"S": "reserved"},
                },
            }},
        )

    def record_free(self, item: dict, *, cache_hit: bool) -> None:
        self._ddb().put_item(
            TableName=self.table_name,
            Item={**item, "cost": {"N": "0"}, "cache_hit": {"BOOL": cache_hit}, "state": {"S": "settled"}},
            ConditionExpression="attribute_not_exists(pk)",
        )

    def spent_usd(self) -> Decimal:
        pages = self._ddb().get_paginator("query").paginate(
            TableName=self.table_name, ConsistentRead=True, KeyConditionExpression="pk = :ledger AND sk < :total",
            ExpressionAttributeValues={":ledger": {"S": "LEDGER"}, ":total": self._total_key["sk"]},
            ProjectionExpression="#cost", ExpressionAttributeNames={"#cost": "cost"},
        )
        return sum((Decimal(item["cost"]["N"]) for page in pages for item in page.get("Items", [])), Decimal(0))


class DynamoDbCaseStore(_DynamoDbTable):
    """DynamoDB case persistence with optimistic version locking."""

    @staticmethod
    def _pk(case_id: str) -> str:
        return f"CASE#{case_id}"

    def get(self, case_id: str) -> tuple[StudentCase, int]:
        resp = self._ddb().get_item(
            TableName=self.table_name,
            Key={"pk": {"S": self._pk(case_id)}},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        if not item:
            raise KeyError(case_id)
        return StudentCase.model_validate_json(item["snapshot"]["S"]), int(item["version"]["N"])

    def _case_put(self, case: StudentCase, expected_version: int | None) -> dict[str, Any]:
        version = 1 if expected_version is None else expected_version + 1
        item: dict[str, Any] = {
            "pk": {"S": self._pk(case.id)},
            "case_id": {"S": case.id},
            "version": {"N": str(version)},
            "status": {"S": case.status},
            "extraction_mode": {"S": case.extraction_mode},
            "updated_at": {"S": datetime.now(timezone.utc).isoformat()},
            "snapshot": {"S": case.model_dump_json()},
        }
        summary = summarize_cohort_student(case)
        item.update({
            field: _attribute(value)
            for field, value in summary.items()
            if field not in _OPTIONAL_IDS or value
        })
        empty_ids = sorted(field for field in _OPTIONAL_IDS if summary[field] == "")
        if empty_ids:
            item["empty_summary_ids"] = {"SS": empty_ids}
        item["entity_type"] = {"S": "CASE"}
        item["is_merged"] = {"BOOL": bool(case.merged_into)}
        if case.merged_into:
            item["merged_into"] = {"S": case.merged_into}
        if case.cohort_id:
            item["student_sort"] = {"S": f"{summary['student_name'].casefold()}#{case.id}"}
        item["search_text"] = {"S": " ".join(str(summary[field] or "") for field in (
            "student_name", "student_id", "local_student_id", "act_id", "roster_id", "filename",
        )).casefold()}

        kwargs: dict[str, Any] = {"TableName": self.table_name, "Item": item}
        if expected_version is None:
            kwargs["ConditionExpression"] = "attribute_not_exists(pk)"
        else:
            kwargs["ConditionExpression"] = "#v = :expected"
            kwargs["ExpressionAttributeNames"] = {"#v": "version"}
            kwargs["ExpressionAttributeValues"] = {":expected": {"N": str(expected_version)}}
        return kwargs

    def save(self, case: StudentCase, *, expected_version: int | None,
             roster_identity: tuple[str, str] | None = None) -> int:
        kwargs = self._case_put(case, expected_version)
        try:
            if roster_identity and case.cohort_id:
                claim_id = sha256(json.dumps([case.cohort_id, *roster_identity]).encode())
                owner = {"S": case.id}
                claim = {"TableName": self.table_name,
                         "Item": {"pk": {"S": f"ROSTER_OWNER#{claim_id}"}, "owner": owner},
                         "ConditionExpression": "attribute_not_exists(pk) OR #owner = :owner",
                         "ExpressionAttributeNames": {"#owner": "owner"},
                         "ExpressionAttributeValues": {":owner": owner}}
                self._ddb().transact_write_items(TransactItems=[{"Put": claim}, {"Put": kwargs}])
            else:
                self._ddb().put_item(**kwargs)
        except ClientError as exc:
            codes = [reason.get("Code") for reason in exc.response.get("CancellationReasons") or []]
            if codes and codes[0] == "ConditionalCheckFailed":
                raise StaleCaseError(ROSTER_LINK_CONFLICT) from exc
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException" or (
                "ConditionalCheckFailed" in codes or "TransactionConflict" in codes
            ):
                raise StaleCaseError(f"Case {case.id} has changed since version {expected_version}") from exc
            raise
        return 1 if expected_version is None else expected_version + 1

    def assign_packet(self, target: StudentCase, packet: StudentCase, *,
                      target_version: int, packet_version: int) -> None:
        cases = ((target, target_version), (packet, packet_version))
        writes = [{"Put": self._case_put(case, version)} for case, version in cases]
        try:
            self._ddb().transact_write_items(TransactItems=writes)
        except ClientError as exc:
            reasons = exc.response.get("CancellationReasons") or []
            for (case, version), reason in zip(cases, reasons):
                if reason.get("Code") in ("ConditionalCheckFailed", "TransactionConflict"):
                    raise StaleCaseError(f"Case {case.id} has changed since version {version}") from exc
            raise

    def query_cohort_summaries(
        self,
        cohort_id: str,
        *,
        school_id: str | None = None,
        q: str | None = None,
        participating: bool | None = None,
        has_packet: bool | None = None,
        status: str | None = None,
        has_issues: bool | None = None,
        institution_id: str | None = None,
        grade_level: str | None = None,
        ambiguous_identity: bool | None = None,
        unmatched_only: bool = False,
        limit: int = 100,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        filters = {
            "school_id": school_id, "institution_id": institution_id,
            "dual_credit_participating": participating, "has_packet": has_packet, "status": status,
            "grade_level": grade_level,
        }
        return self._query_summaries(
            "cohort", cohort_id, filters, limit, cursor, q=q, has_issues=has_issues,
            ambiguous_identity=ambiguous_identity, unmatched_only=unmatched_only,
        )

    def query_school_summaries(
        self, school_id: str, *, unmatched_only: bool = False, status: str | None = None,
        limit: int = 100, cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        return self._query_summaries(
            "school", school_id, {"status": status}, limit, cursor, unmatched_only=unmatched_only,
        )

    def _query_summaries(
        self, index: str, key: str, filters: dict[str, Any], limit: int, cursor: str | None,
        *, q: str | None = None, has_issues: bool | None = None, unmatched_only: bool = False,
        ambiguous_identity: bool | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        if limit < 1:
            raise ValueError("limit must be positive")
        names = {f"#{field}": field for field in _SUMMARY_FIELDS}
        values = {":cid": {"S": key}, ":false": {"BOOL": False}}
        conditions = ["is_merged = :false"]
        for field, value in filters.items():
            if value == "" and field in _OPTIONAL_IDS:
                conditions.append(f"contains(empty_summary_ids, :{field})")
                values[f":{field}"] = {"S": field}
            elif value is not None:
                conditions.append(f"#{field} = :{field}")
                values[f":{field}"] = _attribute(value)
        if has_issues is not None:
            operator = ">" if has_issues else "="
            conditions.append(f"#open_issue_count {operator} :zero")
            values[":zero"] = {"N": "0"}
        if query := (q or "").strip().casefold():
            conditions.append("contains(search_text, :q)")
            values[":q"] = {"S": query}
        if unmatched_only:
            conditions.extend(["#roster_linked = :false", "#has_packet = :packet"])
            values[":packet"] = {"BOOL": True}

        partition_key = f"{index}_id"
        sort_key = "student_sort" if index == "cohort" else "updated_at"
        cursor_keys = (partition_key, sort_key, "pk")
        kwargs = {
            "TableName": self.table_name,
            "IndexName": f"gsi_{index}",
            "KeyConditionExpression": f"{index}_id = :cid",
            "ProjectionExpression": ", ".join([*names, "empty_summary_ids", sort_key, "pk"]),
            "FilterExpression": " AND ".join(conditions),
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
        }
        if cursor:
            try:
                start = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
                if not isinstance(start, dict) or set(start) != set(cursor_keys) or any(
                    not isinstance(value, dict) or set(value) != {"S"}
                    or not isinstance(value["S"], str) or not value["S"]
                    for value in start.values()
                ):
                    raise ValueError("Invalid cursor key")
                if start[partition_key]["S"] != key or not start["pk"]["S"].startswith("CASE#"):
                    raise ValueError("Invalid cursor scope")
            except (ValueError, TypeError) as exc:
                raise ValueError("Invalid dashboard cursor") from exc
            kwargs["ExclusiveStartKey"] = start

        rows = []
        last_returned = None
        while True:
            page = self._ddb().query(**kwargs, Limit=limit + 1 - len(rows))
            for item in page.get("Items", []):
                row = _summary(item)
                if row["ambiguous_identity"] is None:
                    # Existing rows only need a snapshot lookup if an open issue could be ambiguous.
                    row["ambiguous_identity"] = bool(row["open_issue_count"]) and any(
                        issue.kind == "ambiguous_match" and not issue.resolved
                        for issue in self.get(row["case_id"])[0].issues
                    )
                if ambiguous_identity is not None and row["ambiguous_identity"] != ambiguous_identity:
                    continue
                if len(rows) == limit:
                    return rows, base64.urlsafe_b64encode(json.dumps(last_returned).encode()).decode()
                rows.append(row)
                last_returned = {field: item[field] for field in cursor_keys}
            last = page.get("LastEvaluatedKey")
            if not last:
                return rows, None
            kwargs["ExclusiveStartKey"] = last

    def list_cohort_cases_for_preview(self, cohort_id: str) -> list[StudentCase]:
        """Read the cohort snapshots in pages, including roster rows and identity links."""
        cases = []
        kwargs: dict[str, Any] = {
            "TableName": self.table_name,
            "IndexName": "gsi_cohort",
            "KeyConditionExpression": "cohort_id = :cid",
            "FilterExpression": "begins_with(pk, :prefix)",
            "ProjectionExpression": "#snapshot",  # SNAPSHOT is a DynamoDB reserved word
            "ExpressionAttributeNames": {"#snapshot": "snapshot"},
            "ExpressionAttributeValues": {":cid": {"S": cohort_id}, ":prefix": {"S": "CASE#"}},
        }
        while True:
            page = self._ddb().query(**kwargs)
            cases.extend(StudentCase.model_validate_json(item["snapshot"]["S"]) for item in page.get("Items", []))
            if not (last := page.get("LastEvaluatedKey")):
                break
            kwargs["ExclusiveStartKey"] = last
        cases.sort(key=lambda case: case.id)
        return cases

    def list(self) -> list[StudentCase]:
        cases: list[StudentCase] = []
        kwargs: dict[str, Any] = {
            "TableName": self.table_name,
            "FilterExpression": "begins_with(pk, :prefix)",
            "ExpressionAttributeValues": {":prefix": {"S": "CASE#"}},
        }
        while True:
            resp = self._ddb().scan(**kwargs)
            for item in resp.get("Items", []):
                cases.append(StudentCase.model_validate_json(item["snapshot"]["S"]))
            last = resp.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last
        cases.sort(key=lambda c: c.id)
        return cases


class S3BlobStore:
    """`store.BlobStore` backed by a private S3 bucket with AES256 encryption and SHA-256 verification."""

    def __init__(self, bucket: str, prefix: str = "blobs/", client: Any | None = None) -> None:
        if not bucket.strip():
            raise ValueError("bucket is required")
        self.bucket = bucket
        self.prefix = prefix.lstrip("/")
        if self.prefix and not self.prefix.endswith("/"):
            self.prefix += "/"
        self._client = client

    def _s3(self) -> Any:
        self._client = _client("s3", self._client)
        return self._client

    def _object_key(self, key: str) -> str:
        if _KEY_RX.fullmatch(key) is None:
            raise ValueError(f"Invalid blob key {key!r}")
        return f"{self.prefix}{key}"

    def put(self, key: str, data: bytes) -> str:
        obj_key = self._object_key(key)
        if key != f"sha256/{sha256(data)}":
            raise ValueError("Blob key does not match the content SHA-256")
        self._s3().put_object(
            Bucket=self.bucket,
            Key=obj_key,
            Body=data,
            ServerSideEncryption="AES256",
        )
        return key

    def get(self, key: str) -> bytes:
        obj_key = self._object_key(key)
        resp = self._s3().get_object(Bucket=self.bucket, Key=obj_key)
        body = resp["Body"]
        if hasattr(body, "read"):
            with closing(body):
                data = body.read()
        else:
            data = bytes(body)
        if key.startswith("schools/") and key.rsplit("/", 1)[-1] != sha256(data):
            raise ValueError("Uploaded object does not match its SHA-256")
        return data

    @staticmethod
    def _temp_key(key: str) -> str:
        if any(part in {"", ".", ".."} or not re.fullmatch(r"[A-Za-z0-9_.-]+", part)
               for part in key.split("/")):
            raise ValueError("Invalid temporary blob key")
        return f"previews/{key}"

    def put_temp(self, key: str, data: bytes) -> str:
        self._s3().put_object(
            Bucket=self.bucket, Key=self._temp_key(key), Body=data, ServerSideEncryption="AES256",
        )
        return key

    def get_temp(self, key: str) -> bytes:
        body = self._s3().get_object(Bucket=self.bucket, Key=self._temp_key(key))["Body"]
        return body.read() if hasattr(body, "read") else bytes(body)

    def delete_temp(self, key: str) -> None:
        self._s3().delete_object(Bucket=self.bucket, Key=self._temp_key(key))

    def exists(self, key: str) -> bool:
        try:
            self._s3().head_object(Bucket=self.bucket, Key=self._object_key(key))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise
        return True

    def presign_put(self, key: str, content_type: str, expires_in: int = 300) -> dict[str, Any]:
        """Generate a short-lived presigned PUT URL for browser uploads exceeding Lambda's 6 MB payload cap."""
        if not 1 <= expires_in <= 900:
            raise ValueError("expires_in must be between 1 and 900 seconds")
        obj_key = self._object_key(key)
        url = self._s3().generate_presigned_url(
            "put_object",
            Params={
                "Bucket": self.bucket,
                "Key": obj_key,
                "ContentType": content_type,
                "ServerSideEncryption": "AES256",
            },
            ExpiresIn=expires_in,
        )
        return {"url": url, "key": key, "headers": {"Content-Type": content_type, "x-amz-server-side-encryption": "AES256"}}


class DynamoDbCohortStore(_DynamoDbTable):
    """Cohort registry in the shared DynamoDB table."""

    def get(self, cohort_id: str) -> Cohort:
        response = self._ddb().get_item(
            TableName=self.table_name, Key={"pk": {"S": f"COHORT#{cohort_id}"}}, ConsistentRead=True,
        )
        if not (item := response.get("Item")):
            raise KeyError(cohort_id)
        return Cohort.model_validate_json(item["snapshot"]["S"])

    def save(self, cohort: Cohort) -> Cohort:
        item = {
            "pk": {"S": f"COHORT#{cohort.id}"},
            "entity_type": {"S": "COHORT"},
            "cohort_id": {"S": cohort.id},
            "school_id": {"S": cohort.school_id},
            "updated_at": {"S": datetime.now(timezone.utc).isoformat()},
            "snapshot": {"S": cohort.model_dump_json()},
        }
        try:
            self._ddb().put_item(
                TableName=self.table_name, Item=item,
                ConditionExpression="attribute_not_exists(pk) OR school_id = :school",
                ExpressionAttributeValues={":school": item["school_id"]},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise PermissionError("Access denied for another school's cohort") from exc
            raise
        return cohort

    def list(self, *, school_id: str | None = None) -> list[Cohort]:
        values = {":cohort": {"S": "COHORT"}}
        kwargs = {
            "TableName": self.table_name,
            "FilterExpression": "entity_type = :cohort",
            "ExpressionAttributeValues": values,
        }
        operation = self._ddb().scan
        if school_id is not None:
            operation = self._ddb().query
            kwargs.update(IndexName="gsi_school", KeyConditionExpression="school_id = :sid")
            values[":sid"] = {"S": school_id}
        return sorted(
            (Cohort.model_validate_json(item["snapshot"]["S"]) for item in _pages(operation, **kwargs)),
            key=lambda cohort: cohort.id,
        )


class DynamoDbImportPreviewStore(_DynamoDbTable):
    """TTL-backed staging. Confirmed records retain a receipt and basic import metadata."""

    def __init__(self, table_name: str, blob_store: S3BlobStore | None = None, client: Any = None):
        super().__init__(table_name, client)
        self.blob_store = blob_store

    @staticmethod
    def _meta(item: dict) -> dict:
        meta = {
            field: item[field]["S"] for field in ("preview_id", "cohort_id", "school_id", "actor", "source_sha256")
        }
        meta["expires_at"] = int(item["expires_at"]["N"])
        if "confirmed_at" in item:
            meta["confirmed_at"] = item["confirmed_at"]["S"]
            meta["confirm_result"] = json.loads(item["confirm_result"]["S"])
        return meta

    def put(self, staged: StagedImport, *, school_id: str, actor: str, ttl_seconds: int = 1800) -> dict:
        item = {
            "pk": {"S": f"PREVIEW#{staged.preview_id}"},
            "entity_type": {"S": "PREVIEW"},
            "preview_id": {"S": staged.preview_id},
            "cohort_id": {"S": staged.cohort_id},
            "school_id": {"S": school_id},
            "actor": {"S": actor},
            "source_sha256": {"S": staged.sha256},
            "expires_at": {"N": str(int(time.time()) + ttl_seconds)},
        }
        payload = staged.model_dump_json()
        if self.blob_store is None:
            item["payload"] = {"S": payload}
        else:
            item["payload_s3_key"] = {"S": self.blob_store.put_temp(
                f"{staged.preview_id}/{uuid4().hex}", payload.encode(),
            )}
            item["payload_header"] = {"S": staged.model_dump_json(include={
                "preview_id", "cohort_id", "filename", "sha256", "kind", "row_count", "student_count",
            })}
        try:
            self._ddb().put_item(
                TableName=self.table_name, Item=item, ConditionExpression="attribute_not_exists(pk)",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                self._delete_payload(item)
            raise
        return self._meta(item)

    def _delete_payload(self, item: dict) -> None:
        if self.blob_store is not None and "payload_s3_key" in item:
            self.blob_store.delete_temp(item["payload_s3_key"]["S"])

    def _load(self, preview_id: str, cohort_id: str, school_id: str | None, actor: str) -> dict:
        response = self._ddb().get_item(
            TableName=self.table_name, Key={"pk": {"S": f"PREVIEW#{preview_id}"}}, ConsistentRead=True,
        )
        if not (item := response.get("Item")):
            raise KeyError(preview_id)
        if any(item[field]["S"] != value for field, value in (
            ("cohort_id", cohort_id), ("school_id", school_id), ("actor", actor),
        )):
            raise PermissionError("Import preview scope does not match")
        if int(item["expires_at"]["N"]) <= time.time():
            self._delete_payload(item)
            raise ValueError("Import preview has expired")
        return item

    def get(self, preview_id: str, *, cohort_id: str, school_id: str | None, actor: str) -> tuple[StagedImport, dict]:
        item = self._load(preview_id, cohort_id, school_id, actor)
        if "payload" in item:
            payload = item["payload"]["S"]
        elif "confirmed_at" in item:
            payload = item["payload_header"]["S"]
        else:
            if self.blob_store is None:
                raise RuntimeError("Import preview requires a blob store")
            try:
                payload = self.blob_store.get_temp(item["payload_s3_key"]["S"])
            except ClientError as exc:
                if exc.response["Error"]["Code"] not in {"NoSuchKey", "404"}:
                    raise
                item = self._load(preview_id, cohort_id, school_id, actor)
                if "confirmed_at" not in item:
                    raise
                payload = item["payload_header"]["S"]
        return StagedImport.model_validate_json(payload), self._meta(item)

    def mark_confirmed(
        self, preview_id: str, *, cohort_id: str, school_id: str | None, actor: str,
        expected_sha256: str, result: dict,
    ) -> dict:
        item = self._load(preview_id, cohort_id, school_id, actor)
        if item["source_sha256"]["S"] != expected_sha256:
            raise ValueError("Import preview SHA-256 does not match")
        if "confirmed_at" not in item:
            try:
                response = self._ddb().update_item(
                    TableName=self.table_name,
                    Key={"pk": item["pk"]},
                    ConditionExpression="attribute_not_exists(confirmed_at) AND expires_at > :now "
                    "AND source_sha256 = :sha AND cohort_id = :cohort AND school_id = :school AND actor = :actor",
                    UpdateExpression="SET confirmed_at = :confirmed, confirm_result = :result",
                    ExpressionAttributeValues={
                        ":now": {"N": str(int(time.time()))},
                        ":sha": item["source_sha256"],
                        ":cohort": item["cohort_id"],
                        ":school": item["school_id"],
                        ":actor": item["actor"],
                        ":confirmed": {"S": datetime.now(timezone.utc).isoformat()},
                        ":result": {"S": json.dumps(result)},
                    },
                    ReturnValues="ALL_NEW",
                )
                item = response["Attributes"]
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                item = self._load(preview_id, cohort_id, school_id, actor)
                if item["source_sha256"]["S"] != expected_sha256 or "confirmed_at" not in item:
                    raise
        self._delete_payload(item)
        return json.loads(item["confirm_result"]["S"])

    def purge_expired(self) -> int:
        items = _pages(
            self._ddb().scan, TableName=self.table_name,
            FilterExpression="entity_type = :preview AND expires_at <= :now",
            ProjectionExpression="pk, payload_s3_key",
            ExpressionAttributeValues={
                ":preview": {"S": "PREVIEW"}, ":now": {"N": str(int(time.time()))},
            },
        )
        count = 0
        for item in items:
            self._delete_payload(item)
            response = self._ddb().delete_item(
                TableName=self.table_name, Key={"pk": item["pk"]}, ReturnValues="ALL_OLD",
            )
            count += bool(response.get("Attributes"))
        return count


class SqsJobQueue:
    """Thin SQS helper for decoupling packet upload from asynchronous worker processing."""

    def __init__(self, queue_url: str, client: Any | None = None) -> None:
        if not queue_url.strip():
            raise ValueError("queue_url is required")
        self.queue_url = queue_url
        self._client = client

    def _sqs(self) -> Any:
        self._client = _client("sqs", self._client)
        return self._client

    def enqueue_process(self, case_id: str, actor: str, detail: dict[str, Any] | None = None) -> str:
        body = {"action": "process", "case_id": case_id, "actor": actor, "detail": detail or {}}
        resp = self._sqs().send_message(QueueUrl=self.queue_url, MessageBody=json.dumps(body))
        return str(resp["MessageId"])

    @staticmethod
    def parse_event(event: dict[str, Any]) -> list[dict[str, Any]]:
        jobs = []
        for record in event.get("Records", []):
            payload = json.loads(record["body"])
            jobs.append({"message_id": record["messageId"], **payload})
        return jobs
