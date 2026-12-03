"""Offline checks for the SQS worker and its shared spend ledger."""

import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pymupdf
import pytest
import yaml
from botocore.exceptions import ClientError

from dualpath import cli, lambda_handler, runtime, workflow
from dualpath.aws_store import DynamoDbSpendLedger
from dualpath.domain import ExtractionResult, PageClass
from dualpath.schema import DocumentRecord, FieldSpec, RecordSpec


@pytest.fixture
def worker_job(tmp_path, monkeypatch):
    class Extractor:
        name = "invented"
        calls = 0
        fail = False

        def extract(self, source, pages, label, spec):
            self.calls += 1

            def call():
                if self.fail:
                    raise RuntimeError("invented private text")
                return {}, {"cost_usd": 0.02}

            runtime.cached_call("extract", "bedrock", "fictional", {}, 0.03, call)
            return ExtractionResult(method=self.name, record=DocumentRecord.model_validate({
                "fields": {"application.program_type": "academic"},
            }))

    monkeypatch.delenv("DUALPATH_LEDGER", raising=False)
    monkeypatch.setattr(runtime, "LEDGER", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(runtime, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(runtime, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(runtime, "BUDGET_USD", 10)
    monkeypatch.setattr(workflow.classify, "classify_pages", lambda pages: [
        PageClass(page=p.number, label="application_academic", confidence=1.0) for p in pages
    ])
    extractor = Extractor()
    spec = RecordSpec(name="invented", fields=[FieldSpec(path="student.first_name", type="text")])
    service = workflow.build_service(tmp_path / "app", spec, [extractor], None, [], mode="real")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((20, 40), "Invented First Name")
        case = service.create_case("invented.pdf", pdf.tobytes(), "worker-test", school_id="hs-fictional")
    _, digest = service.mark_processing(case.id, "worker-test", job_id="job-1")
    record = {"messageId": "m-1", "body": json.dumps({
        "action": "process", "case_id": case.id, "actor": "worker-test",
        "detail": {"job_id": "job-1", "upload_sha256": digest},
    })}

    def deliver(attempt, *others):
        return worker({"Records": [{**record, "attributes": {"ApproximateReceiveCount": str(attempt)}}, *others]})

    worker = lambda_handler.make_worker_handler(service)
    return service, case.id, extractor, deliver


def test_lambda_import_defers_aws_and_document_dependencies():
    subprocess.run([sys.executable, "-c", """
import sys
import dualpath.lambda_handler

heavy = {"pymupdf", "boto3", "dualpath.extractors.adapters"} & sys.modules.keys()
assert not heavy, heavy
"""], check=True)


def test_worker_retries_extractor_failure_then_audits_duplicate(worker_job, capsys):
    service, case_id, extractor, deliver = worker_job
    extractor.fail = True
    assert deliver(1) == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    assert service.get_case(case_id).status == "processing"
    extractor.fail = False
    assert deliver(2, {"messageId": "poison", "body": "{broken"}) == {
        "batchItemFailures": [{"itemIdentifier": "poison"}],
    }
    assert service.get_case(case_id).status == "processed"
    assert deliver(3) == {"batchItemFailures": []}
    assert extractor.calls == 2
    assert runtime.spent_usd() == pytest.approx(0.05)
    case = service.get_case(case_id)
    assert case.audit[-1].detail == {"job_id": "job-1", "outcome": "duplicate"}
    stdout = capsys.readouterr().out
    assert "invented private text" not in stdout
    logs = [json.loads(line) for line in stdout.splitlines()]
    assert [(r["attempt"], r["outcome"], r["call_count"], r["cost_usd"]) for r in logs] == [
        (1, "retry", 1, 0.03), (2, "processed", 1, 0.02),
        (1, "retry", 0, 0.0), (3, "duplicate", 0, 0.0),
    ]
    assert logs[0]["case_id"] == case_id and logs[0]["school_id"] == "hs-fictional"
    assert all(row["duration_ms"] >= 0 for row in logs)


def test_worker_marks_final_failure_and_keeps_message_for_redrive(worker_job, capsys):
    service, case_id, extractor, deliver = worker_job
    extractor.fail = True
    assert deliver(3) == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    case = service.get_case(case_id)
    assert case.status == "failed"
    assert any(issue.severity == "blocking" and "Extraction failed" in issue.message for issue in case.issues)
    assert case.audit[-1].detail == {"job_id": "job-1", "error": "RuntimeError"}
    assert json.loads(capsys.readouterr().out)["outcome"] == "failed"
    extractor.fail = False
    assert deliver(1) == {"batchItemFailures": []}
    case = service.get_case(case_id)
    assert case.status == "processed"
    assert all("Extraction failed" not in issue.message for issue in case.issues)


def test_worker_does_not_extract_an_in_progress_duplicate(worker_job, monkeypatch, capsys):
    _, _, extractor, deliver = worker_job
    extract = extractor.extract

    def overlapping_delivery(*args):
        assert deliver(2) == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
        return extract(*args)

    monkeypatch.setattr(extractor, "extract", overlapping_delivery)
    assert deliver(1) == {"batchItemFailures": []}
    assert extractor.calls == 1
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [log["outcome"] for log in logs] == ["in_progress", "processed"]


@pytest.fixture
def roster_case(worker_job):
    service, packet_id, _, _ = worker_job
    row = {
        "key": "sis-123", "kind": "gpa", "source_row": 2, "source_file": "invented-sis.csv",
        "values": {"first_name": "Cam", "last_name": "Ash", "student_id": "123"},
    }
    case, _ = service.create_or_update_roster_case(row["key"], [row], "worker-test")
    packet = service.get_case(packet_id).audit[0].detail
    service.attach_packet(case.id, "invented.pdf", service.blobs.get(packet["blob_key"]), "worker-test")
    return service, case.id, row


def test_processing_preserves_missing_identity_fields_from_roster(roster_case):
    service, case_id, row = roster_case
    case = service.process_case(case_id, "worker-test")
    actual = {
        path.removeprefix("fields.student."): field.raw
        for path, field in case.values.items()
        if path.startswith("fields.student.") and field.evidence and field.evidence[0].method == "roster"
    }
    assert actual == row["values"]


def test_processing_retains_roster_link_without_an_auto_match_issue(roster_case):
    service, case_id, row = roster_case
    case = service.process_case(case_id, "worker-test")
    assert (case.roster_id, [issue.kind for issue in case.issues if issue.kind == "ambiguous_match"]) == (
        row["key"], [],
    )


class LedgerDdb:
    """Model the two atomic writes against a DynamoDB partition."""

    def __init__(self):
        self.total = Decimal(0)
        self.calls = {}

    def transact_write_items(self, *, TransactItems, ClientRequestToken):
        total, row = TransactItems
        total_values = total["Update"]["ExpressionAttributeValues"]
        assert total["Update"]["Key"] == {"pk": {"S": "LEDGER"}, "sk": {"S": "TOTAL"}}
        if "Put" in row:
            estimate = Decimal(total_values[":estimate"]["N"])
            if self.total > Decimal(total_values[":available"]["N"]):
                raise ClientError({
                    "Error": {"Code": "TransactionCanceledException"},
                    "CancellationReasons": [{"Code": "ConditionalCheckFailed"}, {"Code": "None"}],
                }, "TransactWriteItems")
            self.put_item(**row["Put"])
            self.total += estimate
        else:
            update = row["Update"]
            item = self.calls[update["Key"]["sk"]["S"]]
            values = update["ExpressionAttributeValues"]
            assert item["state"] == values[":reserved"]
            self.total += Decimal(total_values[":delta"]["N"])
            item.update(cost=values[":actual"], state=values[":settled"])

    def put_item(self, *, TableName, Item, ConditionExpression):
        assert TableName == "test-spend" and Item["pk"] == {"S": "LEDGER"}
        assert Item["sk"]["S"] not in self.calls
        self.calls[Item["sk"]["S"]] = Item

    def get_paginator(self, operation):
        assert operation == "query"
        return self

    def paginate(self, **kwargs):
        assert kwargs["TableName"] == "test-spend" and kwargs["ConsistentRead"]
        assert kwargs["ExpressionAttributeValues"][":ledger"] == {"S": "LEDGER"}
        for item in self.calls.values():
            yield {"Items": [{"cost": item["cost"]}]}


@pytest.fixture
def cloud_ledger(worker_job, monkeypatch):
    ddb = LedgerDdb()
    ledger = DynamoDbSpendLedger("test-spend", client=ddb)
    monkeypatch.setenv("DUALPATH_LEDGER", "dynamodb:test-spend")
    monkeypatch.setattr(runtime, "_dynamodb_ledger", lambda name: ledger)
    return ddb, ledger


def test_cloud_ledger_reserves_before_call_and_settles_actual(cloud_ledger):
    ddb, ledger = cloud_ledger

    def first():
        assert ddb.total == Decimal("7")
        assert ledger.spent_usd() == Decimal("7")
        with pytest.raises(runtime.BudgetExceeded):
            runtime.cached_call("extract", "bedrock", "fictional", {"n": 2}, 4, pytest.fail)
        return {"result": True}, {"cost_usd": 2}

    with runtime.track_job_spend() as spend:
        spend.case_id = "invented-case"
        _, call = runtime.cached_call("extract", "bedrock", "fictional", {"n": 1}, 7, first)
        _, hit = runtime.cached_call("extract", "bedrock", "fictional", {"n": 1}, 7, pytest.fail)

    assert not call.cache_hit and hit.cache_hit
    assert spend.call_count == 1 and spend.cost_usd == 2
    reserved, cached = ddb.calls.values()
    assert reserved["sk"]["S"].split("#", 1)[1] == call.request_sha
    assert reserved["est_cost"] == {"N": "7"} and reserved["cost"] == {"N": "2"}
    assert reserved["case_id"] == {"S": "invented-case"} and reserved["stage"] == {"S": "extract"}
    assert cached["cache_hit"] == {"BOOL": True} and cached["cost"] == {"N": "0"}

    runtime.cached_call("extract", "bedrock", "fictional", {"n": 2}, 8, lambda: ({}, {"cost_usd": 0}))
    assert ddb.total == ledger.spent_usd() == Decimal("2")
    assert runtime.spent_usd() == 0


def test_cloud_ledger_retains_estimate_on_unknown_cost_and_cli_adds_local(cloud_ledger, monkeypatch, capsys):
    ddb, ledger = cloud_ledger

    def fail():
        raise RuntimeError("invented error")

    with pytest.raises(RuntimeError, match="invented error"):
        runtime.cached_call("extract", "bedrock", "fictional", {}, 0.25, fail)
    assert ddb.total == ledger.spent_usd() == Decimal("0.25")
    assert "error" not in next(iter(ddb.calls.values()))

    runtime.LEDGER.parent.mkdir(parents=True, exist_ok=True)
    runtime.LEDGER.write_text('{"cost_usd": 0.125}\n')
    monkeypatch.setattr(sys, "argv", ["dualpath", "spend", "--cloud"])
    cli.main()
    assert capsys.readouterr().out == "Cloud $0.2500 + local $0.1250 = $0.3750 combined\n"


def test_worker_ledger_links_spend_to_case_and_duplicate_creates_no_row(worker_job, cloud_ledger, capsys):
    _, case_id, extractor, deliver = worker_job
    ddb, ledger = cloud_ledger
    assert deliver(1) == deliver(2) == {"batchItemFailures": []}
    assert extractor.calls == 1 and len(ddb.calls) == 1
    assert next(iter(ddb.calls.values()))["case_id"] == {"S": case_id}
    assert ledger.spent_usd() == Decimal("0.02")
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [log["cost_usd"] for log in logs] == [0.02, 0.0]


def test_worker_budget_refusal_is_a_job_failure(worker_job, cloud_ledger, monkeypatch):
    service, case_id, _, deliver = worker_job
    ddb, _ = cloud_ledger
    monkeypatch.setattr(runtime, "BUDGET_USD", 0.01)
    assert deliver(3) == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    assert not ddb.calls
    case = service.get_case(case_id)
    assert case.status == "failed" and case.audit[-1].detail["error"] == "BudgetExceeded"


def test_template_limits_client_writes_and_keeps_managed_login():
    template = Path(__file__).resolve().parents[1] / "deploy" / "app" / "template.yaml"
    resources = yaml.load(template.read_text(), Loader=yaml.BaseLoader)["Resources"]
    client = resources["UserPoolClient"]["Properties"]
    assert client["WriteAttributes"] == ["email"]
    assert "custom:school_id" in client["ReadAttributes"]
    assert client["ExplicitAuthFlows"] == ["ALLOW_REFRESH_TOKEN_AUTH"]
    assert client["AllowedOAuthFlows"] == ["code"]


def test_template_wires_spend_and_redrive_to_the_worker():
    template = Path(__file__).resolve().parents[1] / "deploy" / "app" / "template.yaml"
    resources = yaml.load(template.read_text(), Loader=yaml.BaseLoader)["Resources"]
    worker = resources["WorkerFunction"]["Properties"]
    env = worker["Environment"]["Variables"]
    assert env["DUALPATH_LEDGER"] == "dynamodb:${SpendLedgerTable}"
    assert env["DUALPATH_BUDGET_USD"] == "CloudBudgetUsd"
    assert "DUALPATH_LEDGER" not in resources["ApiFunction"]["Properties"]["Environment"]["Variables"]
    assert worker["Events"]["ProcessJobs"]["Properties"]["FunctionResponseTypes"] == ["ReportBatchItemFailures"]
    assert resources["ProcessQueue"]["Properties"]["RedrivePolicy"] == {
        "deadLetterTargetArn": "ProcessDeadLetterQueue.Arn", "maxReceiveCount": "3",
    }
    dead_letter = resources["ProcessDeadLetterQueue"]["Properties"]
    assert dead_letter["MessageRetentionPeriod"] == "1209600"
    assert dead_letter["SqsManagedSseEnabled"] == "true"


def test_error_label_keeps_exception_names_but_not_message_text():
    from botocore.exceptions import ClientError

    from dualpath.lambda_handler import _error_label
    throttled = ClientError({"Error": {"Code": "ThrottlingException", "Message": "Jane Doe 2010-01-01"}}, "Converse")
    assert _error_label(throttled) == "ClientError (ThrottlingException)"
    wrapped = RuntimeError("nova: step extract (llm_extract): PermissionError: Jane Doe page is not approved")
    assert _error_label(wrapped) == "RuntimeError / PermissionError"
