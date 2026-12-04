import json
import sqlite3
import sys
from contextlib import closing

import pymupdf
import pytest
import uvicorn
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

from dualpath import cli, rules, workflow
from dualpath.api import create_app
from dualpath.domain import ExtractionResult, PageClass
from dualpath.extractors import adapters
from dualpath.schema import DocumentRecord, FieldSpec, RecordSpec

FIRST = "fields.student.first_name"
GPA = "fields.transcript.cumulative_gpa"


class ReaderStub:
    name = "native-labelled"

    def __init__(self, transcript_failure=None):
        self.transcript_failure = transcript_failure
        self.pages_read = []

    def extract(self, source, pages, label, spec):
        self.pages_read.extend(pages)
        if label == "transcript":
            if isinstance(self.transcript_failure, Exception):
                raise self.transcript_failure
            return ExtractionResult(
                method=self.name,
                record=DocumentRecord(),
                notes={"error": self.transcript_failure} if self.transcript_failure else {},
            )
        return ExtractionResult(method=self.name, record=DocumentRecord.model_validate({
            "fields": {"student.first_name": {"value": "Rowan", "page": pages[0]}},
        }))


class FixtureStub(adapters.FixtureExtractor):
    def extract(self, source, pages, label, spec):
        return ExtractionResult(method=self.name, record=DocumentRecord.model_validate({
            "fields": {"student.first_name": {"value": "Aster", "page": pages[0]}},
        }), notes={"fixture": True})


@pytest.fixture
def spec():
    return RecordSpec(name="invented", fields=[
        FieldSpec(path="student.first_name", type="text"),
        FieldSpec(path="transcript.cumulative_gpa", type="decimal"),
    ])


@pytest.fixture
def packet(tmp_path, monkeypatch):
    labels = ("application_academic", "transcript")
    pages = tmp_path / "packets" / "invented-dev" / "pages"
    pages.mkdir(parents=True)
    for page in (1, 2):
        with Image.new("RGB", (200, 200), "white") as image:
            image.save(pages / f"p{page:02}.png")
    monkeypatch.setattr(workflow.classify, "classify_pages", lambda pages: [
        PageClass(page=page.number, label=label, confidence=1)
        for page, label in zip(pages, labels, strict=True)
    ])
    return workflow.demo_upload(tmp_path, "invented-dev")


def test_build_service_requires_an_explicit_mode(tmp_path, spec):
    with pytest.raises(TypeError, match="mode"):
        workflow.build_service(tmp_path, spec, [ReaderStub()])


def test_real_mode_rejects_fixture_extractor_and_its_name(tmp_path, spec):
    renamed_fixture = FixtureStub()
    renamed_fixture.name = "renamed"
    fixture_name = ReaderStub()
    fixture_name.name = "fixture"
    for extractor in (FixtureStub(), renamed_fixture, fixture_name):
        with pytest.raises(ValueError, match="fixture"):
            workflow.build_service(tmp_path, spec, [ReaderStub(), extractor], mode="real")


def test_fixture_mode_requires_one_fixture_extractor(tmp_path, spec):
    for extractors in ([], [ReaderStub()], [FixtureStub(), ReaderStub()], [FixtureStub(), FixtureStub()]):
        with pytest.raises(ValueError, match="fixture"):
            workflow.build_service(tmp_path, spec, extractors, mode="fixture")


@pytest.mark.parametrize("failure, message", [
    ("OCR failed on page 2", "OCR failed on page 2"),
    (RuntimeError("PDF text could not be read"), "PDF text could not be read"),
    (None, "No readings"),
])
def test_real_mode_reads_a_stamped_upload_and_surfaces_document_failure(
    tmp_path, spec, packet, monkeypatch, failure, message,
):
    def unexpected_fixture(*args, **kwargs):
        pytest.fail("real mode called the fixture extractor")

    monkeypatch.setattr(adapters.FixtureExtractor, "extract", unexpected_fixture)
    reader = ReaderStub(failure)
    service = workflow.build_service(tmp_path, spec, [reader], mode="real")
    with closing(service.store):
        case = service.create_case("invented.pdf", packet, "reviewer")
        case = service.process_case(case.id, "reviewer")
        assert case.status == "processed"
        assert reader.pages_read == [1, 2]
        assert case.values[FIRST].raw == "Rowan"
        assert case.values[FIRST].evidence[0].method == reader.name
        assert GPA not in case.values
        [issue] = [issue for issue in case.issues if issue.kind == "unreadable"]
        assert issue.severity == "blocking"
        assert message in issue.message
        assert [(e.document_id, e.page) for e in issue.evidence] == [(case.documents[1].id, 2)]
        with pytest.raises(ValueError, match="unresolved blocking"):
            service.approve(case.id, "reviewer", "")


@pytest.mark.parametrize("mode, extractor, label, expected_first", [
    ("fixture", FixtureStub, "Sample extraction", "Aster"),
    ("real", ReaderStub, None, "Rowan"),
])
def test_mode_survives_restart_and_appears_in_api_and_pdfs(
    tmp_path, spec, packet, mode, extractor, label, expected_first,
):
    reader = extractor()
    ruleset = rules.load_ruleset("examples/rules/synthetic_rules.yaml")
    service = workflow.build_service(tmp_path, spec, [reader], ruleset, mode=mode)
    with closing(service.store), TestClient(create_app(service)) as client:
        assert client.get("/settings").json()["extraction_mode"] == mode
        uploaded = client.post("/cases", files={"file": ("invented.pdf", packet, "application/pdf")}).json()
        assert uploaded["extraction_mode"] == uploaded["audit"][0]["detail"]["extraction_mode"] == mode
        case_url = f"/cases/{uploaded['id']}"
        result = client.post(f"{case_url}/process")
        assert result.status_code == 200
        assert result.json()["values"][FIRST]["raw"] == expected_first

    other_mode, other_reader = ("real", ReaderStub()) if mode == "fixture" else ("fixture", FixtureStub())
    reopened = workflow.build_service(tmp_path, spec, [other_reader], mode=other_mode)
    with closing(reopened.store), TestClient(create_app(reopened)) as client:
        case = reopened.get_case(uploaded["id"])
        with pytest.raises(ValidationError, match="frozen"):
            case.extraction_mode = other_mode
        summary = client.get(case_url).json()
        assert summary["extraction_mode"] == mode
        assert summary["dev_auth_insecure"] is True
        assert summary["rules_source_name"] == rules.ruleset_label(ruleset)
        assert client.post(f"{case_url}/process").status_code == 409
        for export in ("summary.pdf", "packet.pdf"):
            response = client.get(f"{case_url}/{export}")
            assert response.status_code == 200
            with pymupdf.open(stream=response.content) as pdf:
                body = pdf[0].get_text()
                assert ("Sample extraction" in body) == (label is not None)
                assert rules.ruleset_label(ruleset) in " ".join(" ".join(page.get_text() for page in pdf).split())


def test_legacy_rows_have_unknown_mode(tmp_path, spec, packet):
    service = workflow.build_service(tmp_path, spec, [ReaderStub()], mode="real")
    with closing(service.store):
        case = service.create_case("legacy.pdf", packet, "reviewer")
        snapshot = case.model_dump(mode="json", exclude={"extraction_mode"})
        del snapshot["audit"][0]["detail"]["extraction_mode"]
        with closing(sqlite3.connect(tmp_path / "cases.db")) as db, db:
            db.execute("UPDATE cases SET snapshot = ? WHERE id = ?", (json.dumps(snapshot), case.id))
        assert service.get_case(case.id).extraction_mode == "unknown"
        assert service.review_summary(case.id).extraction_mode == "unknown"
        with pytest.raises(ValueError, match="mode is unknown"):
            service.process_case(case.id, "reviewer")


@pytest.mark.parametrize("args, message", [
    ([], "--mode"),
    (["--mode", "real", "--host", "0.0.0.0"], "loopback"),
    (["--mode", "fixture", "--host", "192.0.2.1"], "loopback"),
])
def test_serve_refuses_implicit_mode_and_non_loopback_hosts(monkeypatch, capsys, tmp_path, args, message):
    monkeypatch.setattr(sys, "argv", ["dualpath", "serve", "--data-dir", str(tmp_path), *args])

    def unexpected_server(*args, **kwargs):
        pytest.fail("invalid serve command reached uvicorn")

    monkeypatch.setattr(uvicorn, "run", unexpected_server)
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("mode, host, flags, name", [
    ("fixture", "localhost", [], "fixture"),
    ("real", "127.0.0.1", [], "tesseract-labelled"),
    ("real", "::1", ["--extractor", "native-labelled"], "native-labelled"),
])
def test_serve_chooses_and_announces_an_extractor(monkeypatch, capsys, tmp_path, mode, host, flags, name):
    def get_stub(requested):
        assert requested == name
        return FixtureStub() if requested == "fixture" else ReaderStub()

    def check_server(app, **kwargs):
        assert kwargs["host"] == host
        with TestClient(app) as client:
            assert client.get("/settings").json()["extraction_mode"] == mode

    monkeypatch.setattr(adapters, "get_extractor", get_stub)
    monkeypatch.setattr(uvicorn, "run", check_server)
    monkeypatch.setattr(sys, "argv", ["dualpath", "serve", "--mode", mode, "--host", host,
                                    "--data-dir", str(tmp_path), *flags])
    cli.main()
    startup = capsys.readouterr().out
    assert f"mode={mode}" in startup
    assert f"extractors={[name]}" in startup
    assert "rules=examples/rules/synthetic_rules.yaml" in startup
    assert "INSECURE development authentication (X-Actor header), local only" in startup


@pytest.mark.parametrize("mode, name", [("real", "fixture"), ("fixture", "native-labelled")])
def test_serve_validates_extractor_override(monkeypatch, capsys, tmp_path, mode, name):
    monkeypatch.setattr(adapters, "get_extractor", lambda n: FixtureStub() if n == "fixture" else ReaderStub())
    monkeypatch.setattr(sys, "argv", ["dualpath", "serve", "--mode", mode, "--extractor", name,
                                    "--data-dir", str(tmp_path)])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 2
    assert "fixture" in capsys.readouterr().err
