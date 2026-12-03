"""Offline tests for the Bedrock LLM steps. Invented data and a stub Converse client only."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from PIL import Image

from dualpath import runtime
from dualpath.documents import Document, Page, sha256
from dualpath.extractors import bedrock as bk
from dualpath.extractors import llm
from dualpath.extractors import merge as mg
from dualpath.pipeline import Context, PageText, StepResult
from dualpath.runtime import BudgetExceeded
from dualpath.schema import DocumentRecord, Reading, RecordSpec, flatten

SPEC = RecordSpec.load(Path(__file__).resolve().parents[1] / "schemas" / "dual_credit_packet.yaml")


def png(w: int = 600, h: int = 800, shade: int = 200) -> bytes:
    buf = io.BytesIO()
    Image.new("L", (w, h), shade).save(buf, "PNG")
    return buf.getvalue()


def make_doc(n: int = 2, approved: bool = True) -> Document:
    pages = tuple(Page(i + 1, png(shade=100 + i)) for i in range(n))
    return Document("invented", Path("invented"), pages,
                    frozenset(p.sha256 for p in pages) if approved else frozenset(), frozenset({"bedrock"}))


def rd(value: str | None, status: str = "present", **kw) -> Reading:
    return Reading(value=value, status=status, **kw)


def rec(fields: dict | None = None, terms: list | None = None, tests: list | None = None) -> DocumentRecord:
    return DocumentRecord.model_validate({"fields": fields or {}, "terms": terms or [], "tests": tests or []})


def term(year: str, courses: list[tuple[str, dict]], gpa: str | None = None) -> dict:
    return {"school_year": year, "label": f"Year {year}", "gpa": gpa,
            "courses": [{"name": n, "marks": m, "final": m.get("F")} for n, m in courses]}


def first_page(kw: dict) -> int | None:
    for b in kw["messages"][0]["content"]:
        if b.get("text", "").startswith("Page "):
            return int(b["text"].split()[1])
    return None


class Stub:
    """Converse stub. `replies` are consumed in order (an Exception is raised); `by_page` answers by the
    first page label in the request, since groups run concurrently."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.by_page: dict[int, dict] = {}
        self.calls: list[dict] = []

    def converse(self, **kw):
        self.calls.append(kw)
        r = self.by_page[first_page(kw)] if self.by_page else (self.replies.pop(0) if len(self.replies) > 1 else self.replies[0])
        if isinstance(r, Exception):
            raise r
        return r


def text_reply(obj, inp: int = 1000, out: int = 200, stop: str = "end_turn") -> dict:
    text = obj if isinstance(obj, str) else json.dumps(obj)
    return {"output": {"message": {"role": "assistant", "content": [{"text": text}]}}, "stopReason": stop,
            "usage": {"inputTokens": inp, "outputTokens": out, "totalTokens": inp + out}}


def tool_reply(obj: dict) -> dict:
    return {"output": {"message": {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t", "name": "record", "input": obj}}]}},
            "stopReason": "tool_use", "usage": {"inputTokens": 900, "outputTokens": 100}}


def throttle() -> ClientError:
    return ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "Converse")


@pytest.fixture
def stub(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "LEDGER", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(runtime, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(runtime, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(bk, "_sleep", lambda s: None)
    s = Stub(text_reply({}))
    bk.set_client(s)
    yield s
    bk.set_client(None)


def ctx_of(doc: Document | None = None, **kw) -> Context:
    return Context(document=doc or make_doc(), spec=SPEC, **kw)


def keys(r: DocumentRecord) -> set[str]:
    return set(flatten(r))


# ---------------------------------------------------------------- JSON extraction and validation

@pytest.mark.parametrize("text", [
    '{"fields": {"a.b": "x"}}',
    '```json\n{"fields": {"a.b": "x"}}\n```',
    'Here is the result:\n{"fields": {"a.b": "x"},}\nHope that helps.',
    'noise {"fields": {"a.b": "x"}} {"other": 1}',
])
def test_parse_json_object_tolerates_fences_prose_and_trailing_commas(text):
    obj, err = bk.parse_json_object(text)
    assert err is None and obj == {"fields": {"a.b": "x"}}


def test_parse_json_object_braces_inside_strings():
    obj, err = bk.parse_json_object('{"v": "a } b { \\" c"} trailing')
    assert err is None and obj == {"v": 'a } b { " c'}


@pytest.mark.parametrize("text,frag", [
    ("no json at all", "no JSON"),
    ('{"fields": {"a": "x"', "unterminated"),
    ('{"a": nope}', "invalid JSON"),
    ('[1, 2]', "no JSON"),
])
def test_parse_json_object_errors_not_repairs(text, frag):
    obj, err = bk.parse_json_object(text)
    assert obj is None and frag in err


def test_parse_record_accepts_shorthand_numbers_and_prunes():
    obj = {"fields": {"student.zip": "12345", "application.graduation_year": {"value": 2030, "status": "present"},
                      "student.ssn": {"value": "XXX", "status": "redacted"}, "student.phone": None,
                      "bogus.path": "x"},
           "tests": [{"test": "T1", "date": "01/2000", "scores": {" ENGLISH ": "20"}}],
           "terms": [{"school_year": "2000-2001", "courses": [{"name": "Art", "marks": {"S1": "90", "S2": None}}]}]}
    r, errs, dropped = llm.parse_record(obj, {f"fields.{f.path}" for f in SPEC.fields})
    assert errs == [] and dropped == ["bogus.path"]
    assert r.fields["application.graduation_year"].value == "2030"
    assert r.fields["student.ssn"].value is None and r.fields["student.ssn"].status == "redacted"
    assert r.fields["student.phone"].status == "blank"
    assert list(r.tests[0].scores) == ["english"]
    assert list(r.terms[0].courses[0].marks) == ["S1"]


def test_parse_record_unwraps_and_flat_paths():
    r, errs, _ = llm.parse_record({"record": {"fields": {"student.zip": "1"}}}, None)
    assert not errs and r.fields["student.zip"].value == "1"
    r, errs, _ = llm.parse_record({"student.zip": "1", "student.city": "X"}, None)
    assert not errs and set(r.fields) == {"student.zip", "student.city"}


def test_parse_record_schema_error_gives_empty_record():
    r, errs, _ = llm.parse_record({"fields": {"a.b": {"status": "maybe"}}}, None)
    assert r == DocumentRecord() and errs and errs[0].startswith("schema")
    r, errs, _ = llm.parse_record(None, None)
    assert r == DocumentRecord() and errs == []


# ---------------------------------------------------------------- merge rule

def test_merge_present_beats_blank_and_absent():
    a = rec({"x.a": rd(None, "blank"), "x.b": rd("kept"), "x.c": rd("same")})
    b = rec({"x.a": rd("filled"), "x.d": rd("only-b"), "x.c": rd("same")})
    out = mg.combine([a, b], mg.merge_chooser([]))
    assert out.fields["x.a"].value == "filled" and out.fields["x.a"].status == "present"
    assert out.fields["x.b"].value == "kept" and out.fields["x.d"].value == "only-b"
    assert not out.fields["x.c"].needs_review


def test_merge_conflict_keeps_first_and_flags():
    conflicts: list[str] = []
    a = rec({"x.a": rd("One")})
    b = rec({"x.a": rd("Two", alternatives=["Zwei"])})
    c = rec({"x.a": rd(" one ")})
    out = mg.combine([a, b, c], mg.merge_chooser(conflicts))
    r = out.fields["x.a"]
    assert r.value == "One" and r.needs_review and r.alternatives == ["Zwei", "Two"]
    assert conflicts == ["fields.x.a"]


def test_merge_status_rank_present_over_redacted_over_blank():
    a = rec({"x.a": rd(None, "blank"), "x.b": rd(None, "redacted")})
    b = rec({"x.a": rd(None, "redacted"), "x.b": rd("v")})
    out = mg.combine([a, b], mg.merge_chooser([]))
    assert out.fields["x.a"].status == "redacted" and out.fields["x.b"].value == "v"


def test_merge_concatenates_disjoint_terms_and_tests_and_unions_overlap():
    a = rec(terms=[term("2020-2021", [("Art", {"S1": "90"})])],
            tests=[{"test": "T", "date": "01/2000", "scores": {"english": "20"}}])
    b = rec(terms=[term("2021-2022", [("Bio", {"S1": "80"})]), term("2020-2021", [("Art", {"S2": "91"}), ("Gym", {"S1": "99"})])],
            tests=[{"test": "T", "date": "02/2001", "scores": {"math": "21"}}, {"test": "T", "date": "01/2000", "scores": {"math": "22"}}])
    out = mg.combine([a, b], mg.merge_chooser([]))
    assert [t.school_year.value for t in out.terms] == ["2020-2021", "2021-2022"]
    art = out.terms[0].courses[0]
    assert set(art.marks) == {"S1", "S2"} and [c.name.value for c in out.terms[0].courses] == ["Art", "Gym"]
    assert len(out.tests) == 2 and set(out.tests[0].scores) == {"english", "math"}


def test_union_paths_equal_union_of_flatten_paths():
    a = rec({"x.a": rd("1")}, [term("2020-2021", [("Art", {"S1": "9"}), ("Art", {"S1": "8"})])],
            [{"test": "T", "date": "01/2000", "scores": {"english": "20"}}])
    b = rec({"x.b": rd("2")}, [term("2020-2021", [("Gym", {"S2": "7"}), ("Art", {"S2": "6"})]), {"label": "No Year"}],
            [{"test": "T", "date": "01/2000", "scores": {"math": "2"}}, {"scores": {"math": "3"}}])
    assert keys(mg.union([a, b])) == keys(a) | keys(b)


# ---------------------------------------------------------------- vote

def test_vote_majority_normalized_with_alternatives_and_notes():
    r1 = rec({"x.name": rd("Pat  Example"), "x.zip": rd("11111"), "x.same": rd("s")})
    r2 = rec({"x.name": rd("pat example"), "x.zip": rd("11111"), "x.same": rd("s")})
    r3 = rec({"x.name": rd("Pat Exemplar"), "x.zip": rd("22222"), "x.same": rd("S")})
    out, notes = mg.vote([r1, r2, r3])
    assert out.fields["x.name"].value == "Pat  Example"  # winner keeps first verbatim spelling
    assert out.fields["x.name"].alternatives == ["Pat Exemplar"] and out.fields["x.name"].needs_review
    assert out.fields["x.zip"].value == "11111" and out.fields["x.zip"].alternatives == ["22222"]
    assert not out.fields["x.same"].needs_review
    assert notes["disputed_paths"] == ["fields.x.name", "fields.x.zip"] and notes["no_majority_paths"] == []


def test_vote_tie_keeps_first_and_flags_and_blank_counts_as_vote():
    r1 = rec({"x.a": rd("A"), "x.b": rd("B")})
    r2 = rec({"x.a": rd("Z"), "x.b": rd(None, "blank")})
    out, notes = mg.vote([r1, r2])
    assert out.fields["x.a"].value == "A" and out.fields["x.a"].needs_review and out.fields["x.a"].alternatives == ["Z"]
    assert set(notes["no_majority_paths"]) == {"fields.x.a", "fields.x.b"}
    r3 = rec({"x.b": rd(None, "blank")})
    out, notes = mg.vote([r1, r2, r3])  # blank x2 beats B; absent in r3 counts as blank
    assert out.fields["x.b"].status == "blank" and out.fields["x.b"].alternatives == ["B"] and out.fields["x.b"].needs_review


def test_vote_rows_matched_by_natural_key():
    mk = lambda f: rec(terms=[term("2020-2021", [("Art", {"F": f})])])
    out, notes = mg.vote([mk("90"), mk("90"), mk("85")])
    row = out.terms[0].courses[0]
    assert row.marks["F"].value == "90" and row.marks["F"].alternatives == ["85"]
    assert any("marks.F" in p for p in notes["disputed_paths"])


# ---------------------------------------------------------------- verdicts

def test_apply_verdicts_ok_wrong_unreadable():
    r = rec({"x.a": rd("1", needs_review=True), "x.b": rd("2"), "x.c": rd("3"), "x.d": rd("4")})
    v = {"fields.x.a": mg.Verdict("ok"), "fields.x.b": mg.Verdict("wrong", "20"),
         "fields.x.c": mg.Verdict("unreadable"), "fields.nope": mg.Verdict("ok")}
    done = mg.apply_verdicts(r, v, clear_review=False)
    assert r.fields["x.a"].value == "1" and r.fields["x.a"].needs_review  # plain verify keeps flags on ok
    assert r.fields["x.b"].value == "20" and r.fields["x.b"].alternatives == ["2"]
    assert r.fields["x.c"].value == "3" and r.fields["x.c"].needs_review
    assert not r.fields["x.d"].needs_review
    assert done["unknown_path"] == ["fields.nope"] and done["wrong"] == ["fields.x.b"]


def test_apply_verdicts_wrong_to_blank_redacted_and_same_value():
    r = rec({"x.a": rd("1"), "x.b": rd("2"), "x.c": rd("Same Value")})
    mg.apply_verdicts(r, {"fields.x.a": mg.Verdict("wrong", None),
                          "fields.x.b": mg.Verdict("wrong", None, "redacted"),
                          "fields.x.c": mg.Verdict("wrong", "same value")}, clear_review=False)
    assert r.fields["x.a"].status == "blank" and r.fields["x.a"].value is None and r.fields["x.a"].alternatives == ["1"]
    assert r.fields["x.b"].status == "redacted"
    assert r.fields["x.c"].value == "Same Value" and r.fields["x.c"].alternatives == []


def test_apply_verdicts_escalation_clears_review():
    r = rec({"x.a": rd("1", needs_review=True), "x.b": rd("2", needs_review=True), "x.c": rd("3", needs_review=True)})
    mg.apply_verdicts(r, {"fields.x.a": mg.Verdict("ok"), "fields.x.b": mg.Verdict("wrong", "9"),
                          "fields.x.c": mg.Verdict("unreadable")}, clear_review=True)
    assert [r.fields[f"x.{k}"].needs_review for k in "abc"] == [False, False, True]


def test_parse_verdict_shapes():
    assert mg.parse_verdict("OK").kind == "ok"
    assert mg.parse_verdict({"verdict": "wrong", "value": 12}).value == "12"
    assert mg.parse_verdict({"verdict": "wrong"}).value is None
    assert mg.parse_verdict({"verdict": "dunno"}) is None and mg.parse_verdict(5) is None


# ---------------------------------------------------------------- reconcile merge

def test_reconcile_merge_agreed_untouched_disputed_from_model_fallback_flagged():
    a = rec({"x.same": rd("s", evidence="keep me"), "x.m": rd("A"), "x.n": rd("N1"), "x.o": rd("O1")})
    b = rec({"x.same": rd("S"), "x.m": rd("B"), "x.n": rd("N2"), "x.o": rd("O2")})
    disputed, cands = mg.disputed_paths([a, b])
    assert disputed == ["fields.x.m", "fields.x.n", "fields.x.o"]
    assert mg.agreed_values([a, b], disputed) == {"fields.x.same": "s"}
    resolved = {"fields.x.m": rd("C"), "fields.x.n": rd("N2", needs_review=True)}
    unresolved: list[str] = []
    out = mg.combine([a, b], mg.reconcile_chooser(resolved, disputed, unresolved))
    assert out.fields["x.same"].value == "s" and out.fields["x.same"].evidence == "keep me"
    assert out.fields["x.m"].value == "C" and not out.fields["x.m"].needs_review and out.fields["x.m"].alternatives == []
    assert out.fields["x.n"].needs_review and out.fields["x.n"].alternatives == ["N1"]
    assert out.fields["x.o"].value == "O1" and out.fields["x.o"].needs_review and out.fields["x.o"].alternatives == ["O2"]
    assert unresolved == ["fields.x.o"]


# ---------------------------------------------------------------- requests and cost

def test_cost_estimate_counts_images_chars_and_all_output_tokens():
    sizes = [(1000, 500)]
    nova = bk.MODELS["nova-lite"]
    assert bk.estimate_input_tokens(nova, 300, sizes) == 100 + 1000
    assert bk.estimate_cost(nova, 300, sizes, 1000) == pytest.approx((1100 * 0.06 + 1000 * 0.24) / 1e6)
    sonnet = bk.MODELS["claude-sonnet-5.5"]  # 750 px/token; price via the us. profile's base id
    assert bk.estimate_cost(sonnet, 0, sizes, 100) == pytest.approx((667 * 2.2 + 100 * 11) / 1e6, rel=1e-2)


def test_unpriced_model_refuses_before_any_call(stub):
    m = bk.resolve_model("us.anthropic.claude-unknown-9")
    with pytest.raises(BudgetExceeded):
        bk.estimate_cost(m, 10, [], 10)


def test_check_images_limits():
    nova = bk.MODELS["nova-lite"]
    jpg = lambda w, h: (lambda b: (Image.new("L", (w, h)).save(b, "JPEG"), b.getvalue())[1])(io.BytesIO())
    assert bk.check_images(nova, [jpg(10, 20)]) == [(10, 20)]
    with pytest.raises(ValueError, match="20-image"):
        bk.check_images(nova, [jpg(8, 8)] * 21)
    with pytest.raises(ValueError, match="8000px"):
        bk.check_images(nova, [jpg(8001, 8)])
    with pytest.raises(ValueError, match="3750000"):
        bk.check_images(nova, [b"\xff\xd8" + b"0" * 3_750_001])


def test_request_adapters_per_family():
    content = [{"text": "hi"}]
    n = bk.build_request(bk.MODELS["nova-lite"], "sys", content, max_tokens=500, temperature=0.0, top_p=0.9, reasoning="high")
    assert n["inferenceConfig"] == {"maxTokens": 500, "temperature": 0.0, "topP": 0.9}
    assert "additionalModelRequestFields" not in n and n["modelId"] == "amazon.nova-lite-v1:0"

    h = bk.build_request(bk.MODELS["claude-haiku-5.5"], "s", content, max_tokens=5, temperature=0.0, reasoning=None)
    assert h["additionalModelRequestFields"] == {"thinking": {"type": "disabled"}} and h["inferenceConfig"]["temperature"] == 0.0
    s = bk.build_request(bk.MODELS["claude-sonnet-5.5"], "s", content, max_tokens=5, temperature=0.0, reasoning="medium")
    assert s["additionalModelRequestFields"] == {"thinking": {"type": "adaptive"}, "output_config": {"effort": "medium"}}
    assert "temperature" not in s["inferenceConfig"]
    s0 = bk.build_request(bk.MODELS["claude-sonnet-5.5"], "s", content, max_tokens=5, temperature=0.0)
    assert s0["additionalModelRequestFields"] == {"thinking": {"type": "between_tools"}}
    o = bk.build_request(bk.MODELS["claude-opus-5.5"], "s", content, max_tokens=5, temperature=0.0)
    assert "additionalModelRequestFields" not in o

    g = bk.build_request(bk.MODELS["gpt-6-luna"], "s", content, max_tokens=5, temperature=0.0, reasoning="low")
    assert g["additionalModelRequestFields"] == {"reasoning": {"effort": "low"}}
    assert bk.build_request(bk.MODELS["gpt-6-luna"], "s", content, max_tokens=5, temperature=None)["additionalModelRequestFields"] == {"reasoning": {"effort": "none"}}

    with pytest.raises(ValueError, match="output limit"):
        bk.build_request(bk.MODELS["nova-lite"], "s", content, max_tokens=10_001, temperature=0)
    with pytest.raises(ValueError, match="reasoning"):
        bk.build_request(bk.MODELS["nova-lite"], "s", content, max_tokens=5, temperature=0, reasoning="extreme")


def test_claude_4x_requests_follow_the_4x_api():
    """4.x: thinking is off unless asked (temperature and forced tool kept); 4.6 thinks adaptively; 4.5 refuses reasoning."""
    schema = {"type": "object", "properties": {}}
    for alias in ("claude-haiku-4.5", "claude-sonnet-4.5", "claude-opus-4.5", "claude-sonnet-4.6", "claude-opus-4.6"):
        r = bk.build_request(bk.MODELS[alias], "s", [{"text": "x"}], max_tokens=5, temperature=0.0, tool=schema)
        assert "additionalModelRequestFields" not in r and r["inferenceConfig"]["temperature"] == 0.0
        assert r["toolConfig"]["toolChoice"] == {"tool": {"name": "record"}} and r["modelId"].startswith("us.")
    t = bk.build_request(bk.MODELS["claude-sonnet-4.6"], "s", [{"text": "x"}], max_tokens=5, temperature=0.0, reasoning="low")
    assert t["additionalModelRequestFields"] == {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
    assert "temperature" not in t["inferenceConfig"]
    with pytest.raises(ValueError, match="4.5"):
        bk.build_request(bk.MODELS["claude-sonnet-4.5"], "s", [{"text": "x"}], max_tokens=5, temperature=0.0, reasoning="low")
    from dualpath.runtime import bedrock_cost
    assert bedrock_cost(bk.MODELS["claude-haiku-4.5"].model_id, 1_000_000, 1_000_000) == pytest.approx(6.6)  # us. = Regional price


def test_tool_mode_forces_tool_except_with_thinking():
    schema = {"type": "object", "properties": {}}
    n = bk.build_request(bk.MODELS["nova-lite"], "s", [{"text": "x"}], max_tokens=5, temperature=0, tool=schema)
    assert n["toolConfig"]["toolChoice"] == {"tool": {"name": "record"}}
    assert n["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"] == {"json": schema}
    c = bk.build_request(bk.MODELS["claude-sonnet-5.5"], "s", [{"text": "x"}], max_tokens=5, temperature=0, reasoning="low", tool=schema)
    assert c["toolConfig"]["toolChoice"] == {"auto": {}}


def test_model_alias_and_raw_id_resolution():
    assert bk.resolve_model("nova-lite").model_id == "amazon.nova-lite-v1:0"
    m = bk.resolve_model("us.amazon.nova-lite-v1:0")
    assert m.family == "nova" and m.pricing_key == "amazon.nova-lite-v1:0"
    assert bk.resolve_model("global.anthropic.claude-haiku-5-5").family == "anthropic"
    with pytest.raises(ValueError):
        bk.resolve_model("mystery")


def test_pdf_block_is_a_pdf():
    jpg = io.BytesIO()
    Image.new("L", (40, 40)).save(jpg, "JPEG")
    blk = bk.pdf_block([jpg.getvalue(), jpg.getvalue()])
    assert blk["document"]["format"] == "pdf" and blk["document"]["source"]["bytes"].startswith(b"%PDF")


# ---------------------------------------------------------------- client behavior

def req_of(text: str = "hello") -> dict:
    return bk.build_request(bk.MODELS["nova-lite"], "sys", [{"text": text}], max_tokens=100, temperature=0)


def converse_once(**kw):
    return bk.converse("t", bk.MODELS["nova-lite"], req_of(), est_cost_usd=0.001, bypass_cache=kw.get("bypass", False),
                       params={}, prompt_sha="abc")


def test_throttling_retries_are_bounded_at_two(stub):
    stub.replies = [throttle(), throttle(), text_reply({"ok": 1}, inp=1000, out=500)]
    resp, rec_ = converse_once()
    assert resp["text"] == '{"ok": 1}' and rec_.retries == 2 and len(stub.calls) == 3
    assert rec_.cost_usd == pytest.approx((1000 * 0.06 + 500 * 0.24) / 1e6) and rec_.prompt_sha == "abc"
    assert (rec_.input_tokens, rec_.output_tokens, rec_.stop_reason) == (1000, 500, "end_turn")


def test_throttling_gives_up_after_two_retries(stub):
    stub.replies = [throttle()]
    with pytest.raises(ClientError):
        converse_once()
    assert len(stub.calls) == 3


def test_non_throttle_error_is_not_retried(stub):
    stub.replies = [ClientError({"Error": {"Code": "ValidationException", "Message": "bad"}}, "Converse")]
    with pytest.raises(ClientError):
        converse_once()
    assert len(stub.calls) == 1


def test_cache_hit_skips_call_and_bypass_forces_it(stub):
    stub.replies = [text_reply({"a": 1})]
    _, first = converse_once()
    _, second = converse_once()
    assert not first.cache_hit and second.cache_hit and len(stub.calls) == 1
    converse_once(bypass=True)
    assert len(stub.calls) == 2


def test_images_in_request_key_by_digest_not_bytes():
    req = bk.build_request(bk.MODELS["nova-lite"], "s", [bk.image_block(b"\xff\xd8abc")], max_tokens=5, temperature=0)
    view = bk.cache_view(req)
    json.dumps(view)
    assert view["messages"][0]["content"][0]["image"]["source"]["bytes"]["sha256"] == sha256(b"\xff\xd8abc")


# ---------------------------------------------------------------- steps with the stub

GOOD_P1 = {"fields": {"student.zip": {"value": "12345", "status": "present", "page": 1, "evidence": "top"},
                      "application.course_1_name": "Intro Widgets"}}
GOOD_P2 = {"fields": {"certification.reported_gpa": "3.50", "student.zip": {"value": "54321"}},
           "terms": [term("2020-2021", [("Art", {"S1": "90"})])]}


def extract_cfg(**kw) -> dict:
    return {"id": "ex", "kind": "llm_extract", "model": "nova-lite", **kw}


def test_extract_groups_merge_and_notes(stub):
    stub.by_page = {1: text_reply(GOOD_P1, 3000, 400), 2: text_reply(GOOD_P2, 3100, 500)}
    ctx = ctx_of()
    res = llm.llm_extract(ctx, extract_cfg(page_groups=[[1], [2]]))
    z = res.output.fields["student.zip"]
    assert z.value == "12345" and z.alternatives == ["54321"] and z.needs_review
    assert res.output.fields["certification.reported_gpa"].value == "3.50" and len(res.output.terms) == 1
    assert res.output.fields["application.course_1_name"].page == 1  # filled from single-page group
    assert res.notes["json_valid"] and res.notes["schema_valid"] and not res.notes["truncated"]
    assert res.notes["merge_conflicts"] == ["fields.student.zip"] and len(res.calls) == 2
    assert all(c.prompt_sha and len(c.prompt_sha) == 64 and c.provider == "bedrock" for c in res.calls)
    assert {tuple(g["pages"]) for g in res.notes["groups"]} == {(1,), (2,)}
    sent = next(c for c in stub.calls if first_page(c) == 1)
    blocks = sent["messages"][0]["content"]
    assert blocks[0] == {"text": "Page 1"} and blocks[1]["image"]["format"] == "jpeg"
    assert "{{" not in sent["system"][0]["text"] and "student.zip" in sent["system"][0]["text"]


def test_extract_bad_group_becomes_empty_record_others_merge(stub):
    stub.by_page = {1: text_reply("I cannot read this."), 2: text_reply(GOOD_P2)}
    res = llm.llm_extract(ctx_of(), extract_cfg(page_groups=[[1], [2]]))
    assert res.notes["json_valid"] is False and res.notes["schema_valid"] is False
    assert res.output.fields["certification.reported_gpa"].value == "3.50"
    assert res.notes["parse_errors"] and res.notes["parse_errors"][0].startswith("g0: no JSON")


def test_extract_schema_invalid_and_truncated_flags(stub):
    stub.by_page = {1: text_reply({"fields": {"student.zip": {"status": "maybe"}}}),
                    2: text_reply('{"fields": {"student.city": {"value": "X"', stop="max_tokens")}
    res = llm.llm_extract(ctx_of(), extract_cfg(page_groups=[[1], [2]]))
    assert res.output == DocumentRecord()
    g0, g1 = res.notes["groups"]
    assert g0["json_valid"] and not g0["schema_valid"] and not g0["truncated"]
    assert not g1["json_valid"] and g1["truncated"] and "truncated at max_tokens" in g1["errors"][0]
    assert res.notes["truncated"] is True


def test_extract_refuses_unapproved_pages_before_calling(stub):
    with pytest.raises(PermissionError):
        llm.llm_extract(ctx_of(make_doc(approved=False)), extract_cfg())
    assert stub.calls == []


def test_extract_text_only_uses_page_text_not_images(stub):
    stub.replies = [text_reply(GOOD_P1)]
    ctx = ctx_of()
    ctx.outputs["ocr"] = StepResult([PageText(1, "Invented application text"), PageText(2, "page two text")])
    res = llm.llm_extract(ctx, extract_cfg(images=False, text_from="ocr", page_groups=[[1]]))
    blocks = stub.calls[0]["messages"][0]["content"]
    assert not any("image" in b for b in blocks) and any("Invented application text" in b.get("text", "") for b in blocks)
    assert not any("page two text" in b.get("text", "") for b in blocks)
    assert res.output.fields["student.zip"].value == "12345"
    with pytest.raises(ValueError):
        llm.llm_extract(ctx, extract_cfg(images=False))


def test_extract_tool_mode_reads_tool_input(stub):
    stub.replies = [tool_reply(GOOD_P1)]
    res = llm.llm_extract(ctx_of(), extract_cfg(page_groups=[[1]], output_mode="tool", scope=[["student", "application"]]))
    tool = stub.calls[0]["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]
    assert set(tool["properties"]) == {"fields"} and "student.zip" in tool["properties"]["fields"]["properties"]
    assert "certification.reported_gpa" not in tool["properties"]["fields"]["properties"]
    assert res.output.fields["student.zip"].value == "12345" and res.notes["json_valid"]


def test_extract_scope_limits_requested_fields_and_drops_extras(stub):
    stub.replies = [text_reply({"fields": {"student.zip": "1", "certification.reported_gpa": "3"}})]
    res = llm.llm_extract(ctx_of(), extract_cfg(page_groups=[[1]], scope=[["student"]]))
    system = stub.calls[0]["system"][0]["text"]
    assert "student.zip" in system and "certification.reported_gpa" not in system and "## Terms" not in system
    assert set(res.output.fields) == {"student.zip"} and res.notes["groups"][0]["dropped_paths"] == ["certification.reported_gpa"]


def test_extract_pdf_mode_only_for_nova(stub):
    stub.replies = [text_reply(GOOD_P1)]
    llm.llm_extract(ctx_of(), extract_cfg(page_groups=[[1, 2]], images="pdf"))
    blocks = stub.calls[0]["messages"][0]["content"]
    assert blocks[1]["document"]["format"] == "pdf" and any("text" in b for b in blocks)
    with pytest.raises(ValueError, match="Nova"):
        llm.llm_extract(ctx_of(), extract_cfg(model="gpt-6-luna", images="pdf"))


def test_extract_estimate_reserved_in_ledger_and_settled(stub):
    stub.replies = [text_reply(GOOD_P1, 2000, 300)]
    res = llm.llm_extract(ctx_of(), extract_cfg(page_groups=[[1]]))
    c = res.calls[0]
    assert c.est_cost_usd > c.cost_usd > 0
    lines = (runtime.LEDGER).read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["cost_usd"] == pytest.approx(c.cost_usd)


def test_verify_applies_verdicts_and_never_regenerates(stub):
    base = rec({"x.a": rd("1", page=1), "x.b": rd("2", page=1), "x.c": rd("3", page=2), "x.blank": rd(None, "blank", page=1)})
    stub.by_page = {1: text_reply({"verdicts": {"fields.x.a": {"verdict": "ok"}, "fields.x.b": {"verdict": "wrong", "value": "22"}}}),
                    2: text_reply({"verdicts": {"fields.x.c": "unreadable"}})}
    ctx = ctx_of()
    ctx.outputs["r"] = StepResult(base)
    res = llm.llm_verify(ctx, {"id": "v", "kind": "llm_verify", "model": "nova-lite", "record_from": "r"})
    out = res.output
    assert out.fields["x.b"].value == "22" and out.fields["x.b"].alternatives == ["2"]
    assert out.fields["x.c"].needs_review and out.fields["x.a"].value == "1" and out.fields["x.blank"].status == "blank"
    assert base.fields["x.b"].value == "2"  # input untouched
    assert res.notes["checked"] == 3 and res.notes["wrong"] == ["fields.x.b"] and res.notes["unreadable"] == ["fields.x.c"]
    assert len(stub.calls) == 2  # one call per page set
    first = next(c for c in stub.calls if first_page(c) == 1)
    sent = "\n".join(b["text"] for b in first["messages"][0]["content"] if "text" in b)
    assert "x.a" in sent and "x.blank" not in sent
    assert sum("image" in b for b in first["messages"][0]["content"]) == 1


def test_verify_paths_from_vote_notes_and_missing_verdicts(stub):
    ctx = ctx_of()
    ctx.outputs["a"] = StepResult(rec({"x.a": rd("1"), "x.b": rd("2")}))
    ctx.outputs["b"] = StepResult(rec({"x.a": rd("9"), "x.b": rd("2")}))
    ctx.outputs["v"] = llm.vote(ctx, {"records_from": ["a", "b"]})
    assert ctx.outputs["v"].notes["disputed_paths"] == ["fields.x.a"]
    stub.replies = [text_reply({"verdicts": {}})]
    res = llm.llm_verify(ctx, {"model": "nova-lite", "record_from": "a", "paths_from": "v"})
    assert res.notes["checked"] == 1 and res.notes["missing"] == ["fields.x.a"] and res.output.fields["x.a"].value == "1"


def test_escalate_targets_only_needs_review(stub):
    base = rec({"x.a": rd("1", needs_review=True, alternatives=["7"], page=1), "x.b": rd("2", page=1)})
    stub.replies = [text_reply({"verdicts": {"fields.x.a": {"verdict": "wrong", "value": "7"}}})]
    ctx = ctx_of()
    ctx.outputs["v"] = StepResult(base)
    res = llm.escalate(ctx, {"model": "nova-lite", "record_from": "v"})
    assert res.notes["checked"] == 1 and res.output.fields["x.a"].value == "7" and not res.output.fields["x.a"].needs_review
    assert res.output.fields["x.a"].alternatives == ["1"]
    sent = "\n".join(b["text"] for b in stub.calls[0]["messages"][0]["content"] if "text" in b)
    assert "other candidates" in sent and "x.b" not in sent
    assert "other readers" in stub.calls[0]["system"][0]["text"]


def test_escalate_without_review_paths_makes_no_call(stub):
    ctx = ctx_of()
    ctx.outputs["v"] = StepResult(rec({"x.a": rd("1")}))
    res = llm.escalate(ctx, {"model": "nova-lite", "record_from": "v"})
    assert stub.calls == [] and res.calls == [] and res.output.fields["x.a"].value == "1"


def test_reconcile_step_sends_only_disputed_and_merges(stub):
    ctx = ctx_of()
    ctx.outputs["a"] = StepResult(rec({"x.same": rd("s"), "x.m": rd("A", page=1)}))
    ctx.outputs["b"] = StepResult(rec({"x.same": rd("s"), "x.m": rd("B", page=1)}))
    ctx.outputs["ocr"] = StepResult([PageText(1, "invented ocr text")])
    stub.replies = [text_reply({"resolved": {"fields.x.m": {"value": "C", "status": "present"}, "fields.x.same": "HACK"}})]
    res = llm.llm_reconcile(ctx, {"model": "nova-lite", "records_from": ["a", "b", "ocr"]})
    assert res.output.fields["x.m"].value == "C" and res.output.fields["x.same"].value == "s"
    sent = "\n".join(b["text"] for b in stub.calls[0]["messages"][0]["content"] if "text" in b)
    assert 'fields.x.m: a="A" | b="B"' in sent and "fields.x.same = \"s\"" in sent and "invented ocr text" in sent
    assert res.notes["disputed_paths"] == ["fields.x.m"] and res.notes["resolved_paths"] == ["fields.x.m"]


def test_reconcile_bad_model_output_leaves_conflict_flagged(stub):
    ctx = ctx_of()
    ctx.outputs["a"] = StepResult(rec({"x.m": rd("A")}))
    ctx.outputs["b"] = StepResult(rec({"x.m": rd("B")}))
    stub.replies = [text_reply("sorry, no")]
    res = llm.llm_reconcile(ctx, {"model": "nova-lite", "records_from": ["a", "b"]})
    r = res.output.fields["x.m"]
    assert r.value == "A" and r.needs_review and r.alternatives == ["B"]
    assert res.notes["json_valid"] is False and res.notes["unresolved_paths"] == ["fields.x.m"]


def test_reconcile_without_disputes_makes_no_call(stub):
    ctx = ctx_of()
    ctx.outputs["a"] = StepResult(rec({"x.m": rd("A")}))
    ctx.outputs["b"] = StepResult(rec({"x.m": rd(" a ")}))
    res = llm.llm_reconcile(ctx, {"model": "nova-lite", "records_from": ["a", "b"]})
    assert stub.calls == [] and res.output.fields["x.m"].value == "A"


def test_vote_step_requires_two_records():
    ctx = ctx_of()
    ctx.outputs["a"] = StepResult(rec({"x.m": rd("A")}))
    with pytest.raises(ValueError):
        llm.vote(ctx, {"records_from": ["a"]})


def test_plan_batches_groups_by_pages_and_splits():
    items = [("a", (1,)), ("b", (1,)), ("c", (1,)), ("d", (2, 3))]
    assert llm.plan_batches(items, 2) == [([1], ["a", "b"]), ([1], ["c"]), ([2, 3], ["d"])]


def test_steps_registered_and_prompts_have_no_leftover_placeholders():
    from dualpath.pipeline import STEPS, _load_steps
    _load_steps()
    assert {"llm_extract", "llm_reconcile", "llm_verify", "vote", "escalate"} <= set(STEPS)
    for scope in (None, ["tests"], ["student", "terms"]):
        _, system, sha, *_ = llm._sections(SPEC, scope)
        assert "{{" not in system and len(sha) == 64


def test_tiles_cover_page_with_overlap():
    from dualpath.extractors.llm import Opts, _boxes
    o = Opts.of({"model": "nova-lite", "tiles": {4: [2, 2]}}, 1000)
    boxes = _boxes(o, 4)
    assert len(boxes) == 4
    assert boxes[0][:2] == [0.0, 0.0] and boxes[-1][2:] == [1.0, 1.0]
    assert boxes[0][2] > boxes[1][0]  # neighbours overlap
    assert _boxes(o, 1) == [None]


def test_vote_aligns_keys_that_differ_only_by_scan_noise():
    from dualpath.extractors.merge import vote
    from dualpath.schema import DocumentRecord, flatten

    def rec(year, name, final):
        return DocumentRecord.model_validate({"terms": [{"school_year": year, "courses": [
            {"name": name, "final": final}, {"name": "Geometry", "final": "85/B"}]}]})

    out, notes = vote([rec("2029-2030", "Pottery I", "90/A"), rec("29/30", "PotteryI", "90/A"),
                       rec("2029-2030", "Potteryl", "88/B")])
    flat = flatten(out)
    assert flat["terms[20292030].courses[potteryi].final"].value == "90/A"
    assert len(out.terms) == 1 and len(out.terms[0].courses) == 2
    assert notes["no_majority_paths"] == []


def test_vote_keep_first_flags_without_overriding():
    from dualpath.extractors.merge import vote
    from dualpath.schema import DocumentRecord

    recs = [DocumentRecord.model_validate({"fields": {"a.b": v}}) for v in ("3.52", "3.25", "3.25")]
    out, _ = vote(recs, keep_first=True)
    r = out.fields["a.b"]
    assert r.value == "3.52" and r.needs_review and r.alternatives == ["3.25"]


def test_text_map_appends_tables_and_key_values():
    from dualpath.extractors.llm import _page_text
    from dualpath.pipeline import PageText
    p = PageText(1, "Camp form", {"tables_md": ["| a | b |\n| --- | --- |\n| 1 | 2 |"],
                                  "kv": [{"key": "Camper", "value": "Pat Doe", "confidence": 99}]})
    out = _page_text(p)
    assert out.startswith("Camp form") and "Table 1:\n| a | b |" in out and "Camper: Pat Doe" in out
    assert _page_text(PageText(2, "plain")) == "plain"


def test_merge_step_unions_scoped_records_and_flags_conflicts():
    from types import SimpleNamespace
    from dualpath.extractors.llm import merge
    from dualpath.schema import DocumentRecord, Reading
    a = DocumentRecord(fields={"camp.name": Reading(value="Lakeview"), "camper.age": Reading(value="11")})
    b = DocumentRecord(fields={"camper.age": Reading(value="12"), "camper.cabin": Reading(value="Birch")})
    outs = {"a": SimpleNamespace(output=a), "b": SimpleNamespace(output=b)}
    ctx = SimpleNamespace(get=outs.__getitem__)
    res = merge(ctx, {"records_from": ["a", "b"]})
    f = res.output.fields
    assert f["camp.name"].value == "Lakeview" and f["camper.cabin"].value == "Birch"
    assert f["camper.age"].value == "11" and f["camper.age"].needs_review and "12" in f["camper.age"].alternatives
    assert res.notes["merge_conflicts"] == ["fields.camper.age"]


def test_parse_record_hoists_nested_terms_and_tests_and_collapses_candidate_lists():
    raw = {
        "fields": {
            "student.first_name": [
                {"value": "Rowan", "status": "present", "page": 1},
                {"value": "Rohan", "status": "present", "page": 2},
            ],
            "terms": [{"school_year": {"value": "2025-2026"}, "courses": [{"name": {"value": "Algebra I"}}]}],
            "tests": [{"test": {"value": "ACT"}, "scores": {"composite": {"value": "24"}}}],
        }
    }
    rec, errs, _ = llm.parse_record(raw, None)
    assert errs == []
    assert rec.fields["student.first_name"].value == "Rowan"
    assert rec.fields["student.first_name"].alternatives == ["Rohan"]
    assert rec.fields["student.first_name"].needs_review is True
    assert len(rec.terms) == 1 and rec.terms[0].courses[0].name.value == "Algebra I"
    assert len(rec.tests) == 1 and rec.tests[0].scores["composite"].value == "24"



def test_parse_record_clears_template_values_and_keeps_primary_provenance():
    rec, errors, _ = llm.parse_record({
        "fields": {
            "student.first_name": "Rowan",
            "student.birth_date": [{"value": "MM/DD/YYYY", "page": 2, "evidence": "birth date box"},
                                   {"value": "YYYY-MM-DD", "page": 1}],
            "student.last_name": [{"value": "Lake", "evidence": "name box"},
                                  {"value": "Lane", "page": 2}],
        },
        "terms": [{"school_year": "YYYY-YYYY", "courses": [{"name": "Art",
                   "marks": {"S1": "<column header exactly as printed>"}}]}],
    }, None)
    assert not errors
    first = rec.fields["student.first_name"]
    assert (first.value, first.status, first.needs_review) == ("Rowan", "present", True)
    birth = rec.fields["student.birth_date"]
    assert (birth.value, birth.status, birth.needs_review, birth.alternatives) == (None, "blank", True, [])
    last = rec.fields["student.last_name"]
    assert last.page is None and last.alternatives == ["Lane"]
    llm.fill_page(rec, 1)
    assert (last.page, last.evidence) == (1, "name box")
    assert (birth.page, birth.evidence) == (2, "birth date box")
    term = rec.terms[0]
    assert term.school_year.value is None and term.school_year.needs_review
    assert term.courses[0].marks["S1"].value is None


def test_extract_multi_page_keeps_primary_provenance_without_guessing_page(stub):
    stub.by_page = {1: text_reply({
        "fields": {"student.zip": [{"value": "12345", "evidence": "mailing address"},
                                   {"value": "54321", "page": 2}]},
        "tests": [{"test": {"value": "ACT", "page": 2},
                   "date": {"value": "YYYY-MM-DD", "page": 2, "evidence": "score label"}}],
    })}
    res = llm.llm_extract(ctx_of(), extract_cfg(page_groups=[[1, 2]]))
    zip_code = res.output.fields["student.zip"]
    assert (zip_code.page, zip_code.evidence, zip_code.alternatives) == (None, "mailing address", ["54321"])
    score_date = res.output.tests[0].date
    assert (score_date.status, score_date.value, score_date.needs_review) == ("blank", None, True)
    assert (score_date.page, score_date.evidence) == (2, "score label")


def test_parse_record_accepts_empty_object_sections():
    from dualpath.extractors.llm import parse_record
    obj = {"fields": {"student.first_name": {"value": "Ada", "page": 1}}, "terms": {}, "tests": {}}
    rec, errors, _ = parse_record(obj, None)
    assert errors == [] and rec.fields["student.first_name"].value == "Ada"
    assert rec.terms == [] and rec.tests == []


def test_parse_record_wraps_a_single_test_object_and_still_rejects_unkeyed_field_lists():
    from dualpath.extractors.llm import parse_record
    rec, errors, _ = parse_record({"tests": {"test": "ACT", "scores": {"composite": "25"}}}, None)
    assert errors == [] and rec.tests[0].scores["composite"].value == "25"
    rec, errors, _ = parse_record({"fields": [{"value": "Ada", "page": 1}]}, None)
    assert errors and not rec.fields  # readings without a field path cannot be placed, so nothing is guessed


def test_pathless_field_list_is_dropped_and_tests_survive():
    """Real packet page 4: tests correct, plus `fields` as a list of readings with no path. Keep the tests."""
    from dualpath.extractors.llm import parse_record
    obj = {"tests": [{"test": "ACT", "date": "02/2026", "scores": {"Composite": "22"}}],
           "fields": [{"value": "07", "status": "present", "page": 4, "evidence": "Grade field"},
                      {"path": "student.last_name", "value": "Doe", "status": "present"}]}
    rec, errors, dropped = parse_record(obj, None)
    assert errors == [] and rec.tests[0].scores["composite"].value == "22"
    assert rec.fields["student.last_name"].value == "Doe"
    assert dropped == ["fields[1 reading without a path]"]
    assert parse_record({"fields": []}, None)[1] == []  # an empty list still means "no fields"
