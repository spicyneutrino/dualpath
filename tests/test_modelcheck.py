"""Model access check with stub AWS clients and invented responses. No network."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from dualpath import modelcheck as mc
from dualpath.extractors import bedrock as bk

OK_AV = {"agreementAvailability": "AVAILABLE", "authorizationStatus": "AUTHORIZED", "entitlementAvailability": "AVAILABLE"}


def denied() -> ClientError:
    return ClientError({"Error": {"Code": "AccessDeniedException", "Message": "invented model is not available"}}, "Converse")


class Stub:
    """One object standing in for all four AWS clients."""

    def __init__(self, availability=None, iam="allowed", quota=1000.0, converse_error=None):
        self.availability = availability or OK_AV
        self.iam_decision, self.quota, self.converse_error = iam, quota, converse_error
        self.converse_calls = []

    def get_caller_identity(self):
        return {"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/tester"}

    def get_foundation_model_availability(self, modelId):
        if isinstance(self.availability, Exception):
            raise self.availability
        return dict(self.availability)

    def list_inference_profiles(self, **kw):
        return {"inferenceProfileSummaries": [{"inferenceProfileId": bk.MODELS[a].model_id} for a in mc.TARGETS]}

    def simulate_principal_policy(self, **kw):
        return {"EvaluationResults": [{"EvalDecision": self.iam_decision}]}

    def get_paginator(self, name):
        names = ["Claude Haiku 5.5 tokens per minute", "Claude Sonnet 5.5 tokens per minute",
                 "Claude Opus 5.5 tokens per minute", "GPT-6 Luna tokens per minute", "Nova Lite requests per minute"]
        pages = [{"Quotas": [{"QuotaCode": f"L-{i}", "QuotaName": n, "Value": self.quota} for i, n in enumerate(names)]}]
        return SimpleNamespace(paginate=lambda **kw: pages)

    def converse(self, stage, m, req, **kw):
        self.converse_calls.append(m.alias)
        if self.converse_error:
            raise self.converse_error
        rec = SimpleNamespace(cost_usd=0.00001, input_tokens=40, output_tokens=12, latency_ms=800.0)
        return {"text": '{"name": "Pat Examplar", "gpa": 3.7}', "tool_input": None, "stop_reason": "end_turn"}, rec


def clients(stub: Stub) -> mc.Clients:
    return mc.Clients(stub, stub, stub, stub, "us-east-1", converse=stub.converse)


def test_blocked_by_zero_quota_makes_no_live_call(tmp_path):
    stub = Stub(quota=0.0)
    rows = mc.run_check(clients(stub), log_path=tmp_path / "log.jsonl")
    assert {r["status"] for r in rows} == {"blocked_read_only"}
    assert stub.converse_calls == []
    assert any("quota" in b for b in rows[0]["blockers"])


def test_agreement_not_available_blocks_luna_only(tmp_path):
    class Mixed(Stub):
        def get_foundation_model_availability(self, modelId):
            return {**OK_AV, "agreementAvailability": "NOT_AVAILABLE"} if "gpt" in modelId else dict(OK_AV)
    stub = Mixed()
    rows = {r["model"]: r for r in mc.run_check(clients(stub), log_path=tmp_path / "log.jsonl")}
    assert rows["gpt-6-luna"]["status"] == "blocked_read_only"
    assert rows["claude-haiku-5.5"]["status"] == "accessible"
    assert "gpt-6-luna" not in stub.converse_calls


def test_accessible_models_get_one_live_call_and_a_log_line(tmp_path):
    stub = Stub()
    log = tmp_path / "log.jsonl"
    rows = mc.run_check(clients(stub), log_path=log)
    assert [r["status"] for r in rows] == ["accessible"] * 4
    assert sorted(stub.converse_calls) == sorted(mc.TARGETS)
    logged = [json.loads(x) for x in log.read_text().splitlines()]
    assert len(logged) == 4 and logged[0]["live"]["cost_usd"] == 0.00001 and logged[0]["live"]["json_valid"]
    assert "ACCESSIBLE" in mc.render(rows) and "Proposed next step" in mc.render(rows)


def test_denied_model_is_not_called_again_until_read_only_picture_changes(tmp_path):
    log = tmp_path / "log.jsonl"
    first = Stub(converse_error=denied())
    assert {r["status"] for r in mc.run_check(clients(first), log_path=log)} == {"denied"}
    assert len(first.converse_calls) == 4
    second = Stub(converse_error=denied())
    rows = mc.run_check(clients(second), log_path=log)
    assert second.converse_calls == []
    assert {r["status"] for r in rows} == {"candidate_probe_withheld"}
    third = Stub(quota=5.0, converse_error=denied())  # quotas changed: the signature differs, so one new probe is allowed
    mc.run_check(clients(third), log_path=log)
    assert len(third.converse_calls) == 4


def test_no_probe_flag_never_calls(tmp_path):
    stub = Stub()
    rows = mc.run_check(clients(stub), probe=False, log_path=tmp_path / "log.jsonl")
    assert {r["status"] for r in rows} == {"candidate_not_probed"} and stub.converse_calls == []


def test_failed_read_only_check_is_a_blocker_not_a_pass(tmp_path):
    stub = Stub(availability=ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "x"))
    rows = mc.run_check(clients(stub), log_path=tmp_path / "log.jsonl")
    assert {r["status"] for r in rows} == {"blocked_read_only"} and stub.converse_calls == []


def test_validation_error_is_not_reported_as_access_denied(tmp_path):
    err = ClientError({"Error": {"Code": "ValidationException", "Message": "bad request shape"}}, "Converse")
    rows = mc.run_check(clients(Stub(converse_error=err)), models=("claude-opus-5.5",), log_path=tmp_path / "log.jsonl")
    assert rows[0]["status"] == "request_rejected" and "bad request shape" in rows[0]["live"]["error"]


def test_probe_estimate_is_far_below_the_cap():
    for alias in mc.TARGETS:
        m = bk.MODELS[alias]
        assert bk.estimate_cost(m, 400, [], mc.PROBE_MAX_TOKENS) < mc.RUN_COST_CAP_USD / 4


def test_wrong_profile_is_refused(monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "someone-else")
    with pytest.raises(SystemExit):
        mc.make_clients()


def test_filter_token_quotas_excludes_mantle_and_wrong_generation():
    quotas = [
        {"code": "L-1", "name": "Cross-region model inference tokens per minute for GPT-5.6 Luna", "value": 0.0},
        {"code": "L-2", "name": "[bedrock-mantle endpoint] Input tokens per minute for GPT-6 Luna", "value": 0.0},
        {"code": "L-3", "name": "Cross-region model inference tokens per minute for GPT-6 Luna", "value": 4_000_000.0},
    ]
    matched = mc.filter_token_quotas(quotas, mc.QUOTA_FRAGMENTS["gpt-6-luna"])
    assert [q["code"] for q in matched] == ["L-3"]

