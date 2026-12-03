"""Offline tests for roster-first cohort management, Numbers import preview/confirm, idempotency,
ambiguous name-only identity confirmation, packet attachment, and 300-student cohort scale."""

from __future__ import annotations

import time
from contextlib import closing
from datetime import datetime

import pymupdf
import pytest
from fastapi.testclient import TestClient

from dualpath import rules, workflow
from dualpath.api import create_app
from dualpath.domain import ExtractionResult, Issue, PageClass, StudentCase
from dualpath.schema import DocumentRecord, FieldSpec, RecordSpec
from dualpath.synth.cohort import cohort_csvs, cohort_students


def _tiny_pdf(text: str = "First Name: Rowan") -> bytes:
    with pymupdf.open() as pdf:
        pdf.new_page(width=200, height=200).insert_text((20, 40), text)
        return pdf.tobytes()


class _StubPacketExtractor:
    name = "stub-real"

    def extract(self, source, pages, label, spec):
        return ExtractionResult(method=self.name, record=DocumentRecord.model_validate({
            "fields": {
                "student.first_name": {"value": "Rowan", "page": 1},
                "student.last_name": {"value": "Vale", "page": 1},
                "transcript.cumulative_gpa": {"value": "3.60", "page": 1},
                "transcript.weighted_gpa": {"value": "4.05", "page": 1},
                "transcript.student_grade_level": {"value": "12", "page": 1},
            },
            "tests": [{
                "test": {"value": "ACT", "page": 1},
                "date": {"value": "September 2026", "page": 1},
                "scores": {"composite": {"value": "25", "page": 1}},
            }],
        }))


def _make_app(tmp_path, monkeypatch):
    spec = RecordSpec(name="invented", fields=[
        FieldSpec(path="student.first_name", type="text", critical=True),
        FieldSpec(path="student.last_name", type="text", critical=True),
        FieldSpec(path="student.date_of_birth", type="date"),
        FieldSpec(path="student.student_id", type="text"),
        FieldSpec(path="application.high_school_name", type="text"),
        FieldSpec(path="application.graduation_year", type="integer"),
        FieldSpec(path="transcript.cumulative_gpa", type="decimal", critical=True),
        FieldSpec(path="transcript.weighted_gpa", type="decimal"),
        FieldSpec(path="transcript.student_grade_level", type="integer"),
    ])
    monkeypatch.setattr(workflow.classify, "classify_pages",
                        lambda pages: [PageClass(page=p.number, label="transcript", confidence=1.0) for p in pages])
    svc = workflow.build_service(tmp_path, spec, [_StubPacketExtractor()],
                                 rules.load_ruleset("examples/rules/synthetic_rules.yaml"), [], mode="real")
    return svc, create_app(svc)


@pytest.mark.parametrize("act_id", ["ACT990001", ""])
def test_stale_historical_preview_cannot_link_act_identity_twice(tmp_path, monkeypatch, act_id):
    service, app = _make_app(tmp_path, monkeypatch)
    sis = (
        'Student Name,Student ID,ADA Grade,Chrono Grade,Script,Average,StudentID\n'
        '"Vale, Rowan",9000111,12,12,Weighted Cumulative GPA,3.91,4111\n'
        '"Vale, Rowan",9000222,12,12,Weighted Cumulative GPA,3.82,4222\n'
    )
    act = f'ACT ID,Last Name,First Name,Test Date,ACT composite score\n{act_id},Vale,Rowan,September 2026,24\n'
    with closing(service.store), TestClient(app) as client:
        cohort = client.post("/cohorts", json={
            "school_id": "sample-high", "school_name": "Sample High", "academic_year": "2026-27",
        }).json()
        base = f"/cohorts/{cohort['id']}/imports"

        def stage(filename, content):
            response = client.post(f"{base}/preview", files={"file": (filename, content, "text/csv")})
            assert response.is_success, response.text
            return response.json()

        def confirm(preview, **body):
            return client.post(f"{base}/{preview['preview_id']}/confirm", json=body)

        assert confirm(stage("sis.csv", sis)).json()["students_created"] == 2
        original = confirm(stage("act.csv", act), create_unmatched=False).json()
        assert original["pending_match_count"] == 1
        first = stage("act.csv", act)
        second = stage("act.csv", act)
        match = first["ambiguous_matches"][0]
        targets = [candidate["case_id"] for candidate in match["candidates"]]
        assert len(targets) == 2

        def link(preview, target):
            return confirm(preview, review_import_id=original["import_id"], link_decisions=[
                {"secondary_key": match["secondary_key"], "case_id": target, "reason": "Verified roster evidence"},
            ])

        assert link(first, targets[0]).json()["pending_match_count"] == 0
        stale = link(second, targets[1])
        assert stale.status_code == 409, stale.text
        assert service.get_case(targets[0]).identity_links[0]["linked_key"] == match["secondary_key"]
        assert not service.get_case(targets[1]).identity_links


def _sis_numbers_bytes(tmp_path, rows):
    numbers = pytest.importorskip("numbers_parser")
    doc = numbers.Document()
    tbl = doc.sheets[0].tables[0]
    headers = ["Bucket", "Student Name", "Student ID", "ADA Grade", "Chrono Grade",
               "Homeroom", "Bucket", "Script", "Average", "Calc Date", "StudentID"]
    for c, h in enumerate(headers):
        tbl.write(0, c, h)
    for r_idx, row in enumerate(rows, 1):
        for c, val in enumerate(row):
            tbl.write(r_idx, c, val)
    out = tmp_path / "invented_sis.numbers"
    doc.save(str(out))
    return out.read_bytes()


def _act_numbers_bytes(tmp_path, rows):
    numbers = pytest.importorskip("numbers_parser")
    doc = numbers.Document()
    tbl = doc.sheets[0].tables[0]
    tbl.write(0, 0, "Roster View: The ACT (All Data), FICTIONAL HIGH SCHOOL, 2026-2027")
    tbl.write(1, 0, "Showing students who are College Reportable")
    headers = ["ACT ID", "Last Name", "First Name", "Middle Initial", "Last Updated (CT)", "Test Date", "DOB",
               "ACT composite score", "ACT math score", "ACT science score", "ACT STEM score",
               "ACT English score", "ACT reading score", "State Org Number", "District Org Number", "School Org Number"]
    for c, h in enumerate(headers):
        tbl.write(2, c, h)
    for r_idx, row in enumerate(rows, 3):
        for c, val in enumerate(row):
            tbl.write(r_idx, c, val)
    out = tmp_path / "invented_act.numbers"
    doc.save(str(out))
    return out.read_bytes()


def test_roster_first_numbers_import_ambiguity_confirmation_idempotency_and_cross_verify(tmp_path, monkeypatch):
    svc, app = _make_app(tmp_path, monkeypatch)
    sis_bytes = _sis_numbers_bytes(tmp_path, [
        ["Weighted Cumulative GPA", "Vale, Rowan A.", 9000111, 12, 12, "Room 101",
         "Weighted Cumulative GPA", "Weighted Cumulative GPA", 4.1667000000000005, "10/22/2026 8:56:53 AM", 4111],
        ["Weighted Cumulative GPA", "Moss, Juniper B.", 9000222, 11, 12, "Room 102",
         "Weighted Cumulative GPA", "Weighted Cumulative GPA", 3.5, "10/22/2026 8:56:54 AM", 4222],
    ])
    act_bytes = _act_numbers_bytes(tmp_path, [
        ["ACT990001", "Vale", "Rowan", "A", "2026-10-01", "September 2026", datetime(2009, 4, 15),
         24, 25, "--", "--", 23, 24, "99001", "9901", "901"],
    ])

    with closing(svc.store), TestClient(app) as client:
        cohort = client.post("/cohorts", json={
            "school_id": "hs-fictional", "school_name": "Fictional Ridge High",
            "academic_year": "2026-2027", "partner_institution_id": "partner-cc",
        }).json()
        cid = cohort["id"]

        # 1. Preview & confirm SIS Numbers import (2 enrolled students, 0 packets yet).
        prev1 = client.post(f"/cohorts/{cid}/imports/preview",
                            files={"file": ("sis.numbers", sis_bytes, "application/octet-stream")}).json()
        assert prev1["kind"] == "gpa" and len(prev1["new_students"]) == 2
        assert any("ADA Grade (11) differs from Chrono Grade (12)" in w for w in prev1["warnings"])
        rec1 = client.post(f"/cohorts/{cid}/imports/{prev1['preview_id']}/confirm", json={}).json()
        assert (rec1["students_created"], rec1["students_updated"]) == (2, 0)

        students = client.get(f"/cohorts/{cid}/students").json()
        assert len(students) == 2
        assert all(s["status"] == "roster_only" and not s["dual_credit_participating"] for s in students)
        rowan = next(s for s in students if "Rowan" in s["student_name"])
        assert rowan["weighted_gpa"] == "4.1667" and rowan["unweighted_gpa"] is None
        assert rowan["local_student_id"] == "4111"

        # 2. Preview ACT Numbers import: shares name with Rowan but has NO Student ID (SIS has no DOB) -> MUST be ambiguous!
        prev2 = client.post(f"/cohorts/{cid}/imports/preview",
                            files={"file": ("act.numbers", act_bytes, "application/octet-stream")}).json()
        assert prev2["kind"] == "act" and len(prev2["ambiguous_matches"]) == 1
        amb = prev2["ambiguous_matches"][0]
        assert any("name-only" in r for r in amb["reasons"])
        candidate = amb["candidates"][0]
        assert candidate["case_id"] == rowan["case_id"]
        assert candidate["student_name"] == rowan["student_name"]
        assert candidate["identifiers"]["local_student_id"] == "4111"
        assert set(candidate["identifiers"]) <= {"student_id", "local_student_id", "act_id", "grade_level", "date_of_birth"}

        from dualpath.cohorts import Cohort, preview_roster_import

        shell = svc.get_case(rowan["case_id"]).model_copy(update={"merged_into": "active-case"})
        staged = preview_roster_import(Cohort.model_validate(cohort), "act.numbers", act_bytes, [shell])
        assert len(staged.new_students) == 1 and staged.ambiguous_matches == []

        # Preserve the skipped match in history, then re-preview the original file and confirm just the link.
        skipped = client.post(f"/cohorts/{cid}/imports/{prev2['preview_id']}/confirm",
                              json={"create_unmatched": False}).json()
        assert skipped["ambiguous_count"] == 1
        resume = client.post(f"/cohorts/{cid}/imports/preview",
                             files={"file": ("act.numbers", act_bytes, "application/octet-stream")}).json()
        resume_path = f"/cohorts/{cid}/imports/{resume['preview_id']}/confirm"
        decisions = [{"secondary_key": amb["secondary_key"], "case_id": rowan["case_id"],
                      "reason": "Verified Rowan Vale against counselor records"}]
        assert client.post(resume_path, json={"review_import_id": rec1["import_id"],
                                              "link_decisions": decisions}).status_code == 409
        assert client.post(resume_path, json={"review_import_id": skipped["import_id"]}).status_code == 422
        rec2 = client.post(resume_path, json={"review_import_id": skipped["import_id"],
                                             "link_decisions": decisions}).json()
        assert (rec2["students_created"], rec2["students_updated"], rec2["ambiguous_count"]) == (0, 1, 0)

        # 3. Re-importing the exact same ACT file now auto-links via the persisted IdentityLink (0 duplicates, 0 ambiguous!).
        prev3 = client.post(f"/cohorts/{cid}/imports/preview",
                            files={"file": ("act.numbers", act_bytes, "application/octet-stream")}).json()
        assert len(prev3["ambiguous_matches"]) == 0 and len(prev3["updated_students"]) == 1
        rec3 = client.post(f"/cohorts/{cid}/imports/{prev3['preview_id']}/confirm", json={}).json()
        assert (rec3["students_created"], rec3["students_updated"]) == (0, 1)
        assert len(client.get(f"/cohorts/{cid}/students").json()) == 2

        # 4. Attach packet PDF to Rowan -> process -> cross-verify detects ACT composite conflict (25 vs 24) and weighted GPA conflict (4.05 vs 4.1667)!
        attached = client.post(f"/cases/{rowan['case_id']}/attach",
                               files={"file": ("rowan-packet.pdf", _tiny_pdf(), "application/pdf")})
        assert attached.is_success and attached.json()["dual_credit_participating"] is True
        proc = client.post(f"/cases/{rowan['case_id']}/process")
        assert proc.is_success
        summary = client.get(f"/cases/{rowan['case_id']}").json()
        conflict_paths = {i["path"] for i in summary["open_issues"] if i["kind"] == "conflict"}
        assert "fields.transcript.weighted_gpa" in conflict_paths
        assert any(p and "scores.composite" in p for p in conflict_paths)

        # 5. Counselor correction survives subsequent roster re-import!
        corr = client.post(f"/cases/{rowan['case_id']}/corrections", json={
            "path": "fields.transcript.weighted_gpa", "new_raw": "4.1667", "reason": "Matches official SIS script",
        })
        assert corr.is_success
        prev4 = client.post(f"/cohorts/{cid}/imports/preview",
                            files={"file": ("sis.numbers", sis_bytes, "application/octet-stream")}).json()
        receipt = client.post(f"/cohorts/{cid}/imports/{prev4['preview_id']}/confirm", json={}).json()
        assert receipt["students_with_conflicts"] == 2
        after_reimport = client.get(f"/cases/{rowan['case_id']}").json()
        assert after_reimport["values"]["fields.transcript.weighted_gpa"]["corrected"] is True
        assert after_reimport["values"]["fields.transcript.weighted_gpa"]["raw"] == "4.1667"
        refreshed = next(student for student in client.get(f"/cohorts/{cid}/students").json()
                         if student["case_id"] == rowan["case_id"])
        assert refreshed["program_rules"] == [{"title": rule["title"], "outcome": rule["outcome"]}
                                              for rule in after_reimport["rules"]]
        assert refreshed["program_rules"]

        # A revised ACT export that agrees with the packet clears the prior roster conflict.
        matching_act = _act_numbers_bytes(tmp_path, [
            ["ACT990001", "Vale", "Rowan", "A", "2026-10-03", "September 2026", datetime(2009, 4, 15),
             25, 25, "--", "--", 23, 24, "99001", "9901", "901"],
        ])
        revised = client.post(f"/cohorts/{cid}/imports/preview",
                              files={"file": ("act.numbers", matching_act, "application/octet-stream")}).json()
        assert client.post(f"/cohorts/{cid}/imports/{revised['preview_id']}/confirm", json={}).is_success
        current = client.get(f"/cases/{rowan['case_id']}").json()
        assert not any(issue["kind"] == "conflict" and (issue["path"] or "").endswith(".scores.composite")
                       for issue in current["open_issues"])
        assert next(value for path, value in current["values"].items() if path.endswith(".scores.composite"))["state"] == "present"

        # A confirmed import can update other cases while preserving an approved review.
        case_path = f"/cases/{rowan['case_id']}"
        assert client.post(f"{case_path}/approve", json={"override": True, "note": "Reviewed fictional roster"}).is_success
        approved = client.get(case_path).json()
        replay = client.post(f"/cohorts/{cid}/imports/preview",
                             files={"file": ("sis.numbers", sis_bytes, "application/octet-stream")}).json()
        receipt = client.post(f"/cohorts/{cid}/imports/{replay['preview_id']}/confirm", json={}).json()
        assert receipt["students_skipped_approved"] == 1
        assert client.get(case_path).json() == approved


def test_300_student_synthetic_cohort_scale_and_filtering(tmp_path, monkeypatch):
    svc, app = _make_app(tmp_path, monkeypatch)
    sis_csv, _ = cohort_csvs(cohort_students(300))

    with closing(svc.store), TestClient(app) as client:
        cohort = client.post("/cohorts", json={
            "school_id": "hs-scale", "school_name": "Scale Test High",
            "academic_year": "2026-2027", "partner_institution_id": "partner-cc",
        }).json()
        cid = cohort["id"]

        t0 = time.perf_counter()
        prev = client.post(f"/cohorts/{cid}/imports/preview",
                           files={"file": ("sis_300.csv", sis_csv, "text/csv")}).json()
        assert prev["student_count"] == 300 and len(prev["new_students"]) == 300
        rec = client.post(f"/cohorts/{cid}/imports/{prev['preview_id']}/confirm", json={}).json()
        import_s = time.perf_counter() - t0
        assert rec["students_created"] == 300 and import_s < 15.0

        # Re-import idempotency check (300 updated, 0 created).
        t1 = time.perf_counter()
        prev_re = client.post(f"/cohorts/{cid}/imports/preview",
                              files={"file": ("sis_300.csv", sis_csv, "text/csv")}).json()
        assert len(prev_re["updated_students"]) == 300 and len(prev_re["new_students"]) == 0
        rec_re = client.post(f"/cohorts/{cid}/imports/{prev_re['preview_id']}/confirm", json={}).json()
        reimport_s = time.perf_counter() - t1
        assert (rec_re["students_created"], rec_re["students_updated"]) == (0, 300)

        # Mark 25 students as participating in dual credit, attach packets to 10 of them.
        all_students = client.get(f"/cohorts/{cid}/students").json()
        assert len(all_students) == 300
        for s in all_students[:25]:
            assert client.post(f"/cases/{s['case_id']}/participating",
                               json={"participating": True, "reason": "Counselor flagged for dual credit"}).is_success
        for s in all_students[:10]:
            assert client.post(f"/cases/{s['case_id']}/attach",
                               files={"file": (f"{s['roster_id']}.pdf", _tiny_pdf(), "application/pdf")}).is_success

        t2 = time.perf_counter()
        dc_only = client.get(f"/cohorts/{cid}/students", params={"participating": "true"}).json()
        with_pkt = client.get(f"/cohorts/{cid}/students", params={"has_packet": "true"}).json()
        searched = client.get(f"/cohorts/{cid}/students", params={"q": "8000142"}).json()
        query_s = time.perf_counter() - t2

        assert len(dc_only) == 25 and len(with_pkt) == 10 and len(searched) == 1
        assert searched[0]["student_id"] == "8000142"
        assert query_s < 5.0
        # Verify cohort summary counts distinguish enrolled (300) vs participating (25) vs packets (10).
        summary = next(c for c in client.get("/cohorts").json() if c["id"] == cid)
        assert (summary["student_count"], summary["participating_count"], summary["packet_count"]) == (300, 25, 10)


def test_dashboard_cursor_and_identity_filters(tmp_path, monkeypatch):
    svc, app = _make_app(tmp_path, monkeypatch)
    with closing(svc.store), TestClient(app) as client:
        for cid in ("first", "second"):
            assert client.post("/cohorts", json={
                "id": cid, "school_id": "fictional", "school_name": "Fictional High",
                "academic_year": "2026-2027",
            }).is_success
        for i in range(4):
            svc.store.save(StudentCase(
                id=f"case-{i}", school_id="fictional", cohort_id="first",
                roster_records=[{"values": {"student_id": f"S{i}", "grade_level": str(11 + i % 2)}}],
                issues=[Issue(kind="ambiguous_match", message="Fictional ambiguity", resolved=i == 2)]
                if i in (0, 2) else [],
            ), expected_version=None)
        path = "/cohorts/first/students"
        first = client.get(path, params={"limit": 2})
        cursor = first.headers["X-Next-Cursor"]
        last = client.get(path, params={"limit": 2, "cursor": cursor})
        assert "X-Next-Cursor" not in last.headers
        assert [row["student_id"] for row in first.json() + last.json()] == ["S0", "S1", "S2", "S3"]
        assert client.get("/cohorts/second/students", params={"cursor": cursor}).status_code == 400
        assert client.get(path, params={"cursor": cursor, "school_id": "another"}).status_code == 400
        assert client.get(path, params={"cursor": "invalid"}).status_code == 400
        assert client.get(path, params={"limit": 201}).status_code == 422
        ambiguous = client.get(path, params={"grade_level": "11", "ambiguous_identity": "true"})
        assert [row["student_id"] for row in ambiguous.json()] == ["S0"]
        clear = client.get(path, params={"grade_level": "11", "ambiguous_identity": "false"})
        assert [row["student_id"] for row in clear.json()] == ["S2"]


def test_sqlite_import_preview_persists_and_confirms_once(tmp_path):
    from dualpath.cohorts import SqliteImportPreviewStore, StagedImport

    path = tmp_path / "preview.sqlite"
    staged = StagedImport(cohort_id="cohort", filename="invented.csv", sha256="a" * 64,
                          kind="unknown", row_count=1, student_count=1,
                          grouped_rows={"invented": [{"student_id": "fictional"}]})
    scope = {"cohort_id": "cohort", "school_id": "school", "actor": "counselor"}
    with closing(SqliteImportPreviewStore(path)) as store:
        store.put(staged, school_id="school", actor="counselor")
    with closing(SqliteImportPreviewStore(path)) as store:
        assert store.get(staged.preview_id, **scope)[0] == staged
        for field in scope:
            denied = {**scope, field: "other"}
            with pytest.raises(PermissionError):
                store.get(staged.preview_id, **denied)
            with pytest.raises(PermissionError):
                store.mark_confirmed(staged.preview_id, **denied, expected_sha256=staged.sha256, result={})
        with pytest.raises(ValueError, match="SHA-256"):
            store.mark_confirmed(staged.preview_id, **scope, expected_sha256="b" * 64, result={})
        result = {"created": 1}
        assert store.mark_confirmed(staged.preview_id, **scope, expected_sha256=staged.sha256, result=result) == result
        assert store.mark_confirmed(staged.preview_id, **scope, expected_sha256=staged.sha256, result={}) == result
        payload, meta = store.get(staged.preview_id, **{**scope, "school_id": None})
        assert payload.grouped_rows == {}
        assert meta["confirmed_at"] and meta["confirm_result"] == result


@pytest.mark.parametrize("operation", ["get", "mark_confirmed", "purge_expired"])
def test_sqlite_preview_expiry_removes_row(tmp_path, monkeypatch, operation):
    from dualpath.cohorts import SqliteImportPreviewStore, StagedImport

    staged = StagedImport(cohort_id="cohort", filename="invented.csv", sha256="a" * 64,
                          kind="unknown", row_count=0, student_count=0)
    scope = {"cohort_id": "cohort", "school_id": "school", "actor": "counselor"}
    monkeypatch.setattr(time, "time", lambda: 100)
    with closing(SqliteImportPreviewStore(tmp_path / "preview.sqlite")) as store:
        store.put(staged, school_id="school", actor="counselor", ttl_seconds=10)
        monkeypatch.setattr(time, "time", lambda: 110)
        if operation == "purge_expired":
            assert store.purge_expired() == 1
        else:
            kwargs = {"expected_sha256": staged.sha256, "result": {}} if operation == "mark_confirmed" else {}
            with pytest.raises(ValueError, match="Import preview has expired"):
                getattr(store, operation)(staged.preview_id, **scope, **kwargs)
        with pytest.raises(KeyError):
            store.get(staged.preview_id, **scope)
