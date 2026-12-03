import json
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pymupdf
import pytest

from dualpath import runtime
from dualpath.documents import load
from dualpath.domain import SourceRecord
from dualpath.extractors import bedrock, textract
from dualpath.extractors.adapters import get_extractor
from dualpath.reconcile import reconcile
from dualpath.schema import DocumentRecord, RecordSpec


SPEC = RecordSpec.load(runtime.ROOT / "schemas/dual_credit_packet.yaml")


@pytest.fixture
def upload(tmp_path, monkeypatch):
    for key, subpath in (("CACHE_DIR", "cache"), ("RESULTS_DIR", "results"), ("LEDGER", "ledger.jsonl")):
        monkeypatch.setattr(runtime, key, tmp_path / subpath)
    for attr in ("client", "Session"):
        monkeypatch.setattr(boto3, attr, Mock(side_effect=AssertionError(f"unexpected boto3.{attr}")))
    path = tmp_path / "invented.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page(width=160, height=90).insert_text((15, 30), "First Name: Rowan")
        pdf.save(path)
    return path


@pytest.mark.parametrize("name", ["nova-lite-images", "textract-nova-hybrid"])
def test_mock_cloud_output_reconciles_states(upload, monkeypatch, name):
    doc = load(upload, dpi=72)
    (upload.parent / "cloud-approved.json").write_text(json.dumps({
        "page_sha256": [doc.page(1).sha256], "services": ["bedrock", "textract"],
    }))
    raw = {"fields": {
        "student.first_name": {"value": "Rowan", "page": 1, "evidence": "First Name: Rowan"},
        "student.last_name": {"value": "Vale", "alternatives": ["Vail"], "evidence": "Last Name: Vale"},
        "student.student_id": {"status": "blank"},
        "student.date_of_birth": {"status": "redacted", "evidence": "Date of Birth: [redacted]"},
        "transcript.cumulative_gpa": {"status": "illegible", "needs_review": True, "evidence": "Cumulative GPA: ?"},
    }}
    nova = Mock(return_value={
        "output": {"message": {"content": [{"text": json.dumps(raw)}]}}, "stopReason": "end_turn",
    })
    ocr = Mock(return_value={"Blocks": [{"Id": "line1", "BlockType": "LINE", "Text": "First Name: Rowan"}]})
    monkeypatch.setattr(bedrock, "get_client", lambda: SimpleNamespace(converse=nova))
    monkeypatch.setattr(textract, "_client", lambda: SimpleNamespace(analyze_document=ocr))

    result = get_extractor(name).extract(load(upload, dpi=72), [1], "transcript", SPEC)
    assert "error" not in result.notes
    assert isinstance(result.record, DocumentRecord)
    nova.assert_called_once()
    content = nova.call_args.kwargs["messages"][0]["content"]
    if name == "textract-nova-hybrid":
        ocr.assert_called_once()
        assert any("First Name: Rowan" in block.get("text", "") for block in content)
    else:
        ocr.assert_not_called()
        assert any("image" in block for block in content)
    boto3.client.assert_not_called()
    boto3.Session.assert_not_called()

    readings, issues = reconcile([SourceRecord(document_id="invented", label="transcript", method=result.method,
                                                record=result.record)], SPEC)
    assert {path: reading.state for path, reading in readings.items()} == {
        "fields.student.first_name": "present", "fields.student.last_name": "conflicting",
        "fields.student.student_id": "missing", "fields.student.date_of_birth": "redacted",
        "fields.transcript.cumulative_gpa": "unreadable",
    }
    first = readings["fields.student.first_name"]
    assert first.raw == "Rowan" and first.evidence[0].page == 1 and first.evidence[0].method == name
    assert first.evidence[0].snippet == "First Name: Rowan"
    conflict = readings["fields.student.last_name"]
    assert conflict.needs_review and [candidate.raw for candidate in conflict.candidates] == ["Vale", "Vail"]
    assert [issue.path for issue in issues if issue.kind == "conflict"] == ["fields.student.last_name"]


@pytest.mark.parametrize("name", ["nova-lite-images", "textract-nova-hybrid"])
def test_unapproved_upload_refuses_before_client_or_ledger_write(upload, monkeypatch, name):
    ledger_before = b'{"cost_usd": 0.01}\n'
    runtime.LEDGER.write_bytes(ledger_before)
    cached_call = Mock(side_effect=AssertionError("unexpected cached_call"))
    monkeypatch.setattr(bedrock, "cached_call", cached_call)
    monkeypatch.setattr(textract, "cached_call", cached_call)

    result = get_extractor(name).extract(load(upload, dpi=72), [1], "transcript", SPEC)

    boto3.client.assert_not_called()
    boto3.Session.assert_not_called()
    cached_call.assert_not_called()
    assert "PermissionError" in result.notes["error"]
    assert "not approved for bedrock" in result.notes["error"]
    assert result.notes["call_count"] == 0 and result.cost_usd == 0
    assert result.record == DocumentRecord()
    assert runtime.LEDGER.read_bytes() == ledger_before


@pytest.mark.parametrize("model", ["nova-lite", "claude-haiku-5.5", "claude-sonnet-5.5", "claude-opus-5.5", "gpt-6-luna"])
@pytest.mark.parametrize("strategy", ["tiled-images", "textract-tiled-hybrid"])
def test_model_independent_llm_extractor_factory(upload, monkeypatch, model, strategy):
    doc = load(upload, dpi=72)
    (upload.parent / "cloud-approved.json").write_text(json.dumps({
        "page_sha256": [doc.page(1).sha256], "services": ["bedrock", "textract"],
    }))
    raw = {"fields": {"student.first_name": {"value": "Rowan", "page": 1, "evidence": "First Name: Rowan"}}}
    nova = Mock(return_value={"output": {"message": {"content": [{"text": json.dumps(raw)}]}}, "stopReason": "end_turn"})
    ocr = Mock(return_value={"Blocks": [{"Id": "l1", "BlockType": "LINE", "Text": "First Name: Rowan"}]})
    monkeypatch.setattr(bedrock, "get_client", lambda: SimpleNamespace(converse=nova))
    monkeypatch.setattr(textract, "_client", lambda: SimpleNamespace(analyze_document=ocr))

    from dualpath.extractors.adapters import llm_extractor
    ex = llm_extractor(model, strategy=strategy, reasoning="low" if model != "nova-lite" else None, max_tokens=2000)
    result = ex.extract(load(upload, dpi=72), [1], "transcript", SPEC)
    assert "error" not in result.notes
    assert result.record.fields["student.first_name"].value == "Rowan"
    content = nova.call_args.kwargs["messages"][0]["content"]
    # 2x2 tiled-images sends 4 tiles per page.
    assert sum("image" in block for block in content) == 4
    if strategy == "textract-tiled-hybrid":
        ocr.assert_called_once()
        assert any("First Name: Rowan" in block.get("text", "") for block in content)
    else:
        ocr.assert_not_called()


def test_per_page_approval_manifests_refuse_unapproved_service(tmp_path, monkeypatch):
    for key, subpath in (("CACHE_DIR", "cache"), ("RESULTS_DIR", "results"), ("LEDGER", "ledger.jsonl")):
        monkeypatch.setattr(runtime, key, tmp_path / subpath)
    path = tmp_path / "two-page.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page(width=160, height=90).insert_text((15, 30), "Page One")
        pdf.new_page(width=160, height=90).insert_text((15, 30), "Page Two")
        pdf.save(path)
    raw_doc = load(path, dpi=72)
    m1 = tmp_path / "m1.json"
    m2 = tmp_path / "m2.json"
    m1.write_text(json.dumps({"page_sha256": [raw_doc.page(1).sha256], "services": ["bedrock", "textract"]}))
    m2.write_text(json.dumps({"page_sha256": [raw_doc.page(2).sha256], "services": ["bedrock"]}))

    loaded = load(path, dpi=72, approval_manifests=[m1, m2])
    loaded.assert_cloud_ok(loaded.page(1), service="textract")
    loaded.assert_cloud_ok(loaded.page(2), service="bedrock")
    with pytest.raises(PermissionError, match="page 2 is not approved for textract"):
        loaded.assert_cloud_ok(loaded.page(2), service="textract")

