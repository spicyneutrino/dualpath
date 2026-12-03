"""Regression checks for bulk roster preview matching and reads."""

import json
from contextlib import closing

from fastapi.testclient import TestClient

from dualpath.api import create_app
from dualpath.aws_store import DynamoDbCaseStore
from dualpath.documents import sha256
from dualpath.domain import StudentCase
from dualpath.extractors.adapters import FixtureExtractor
from dualpath.match import link_roster_sources
from dualpath.roster import RosterRow, read_roster
from dualpath.schema import RecordSpec
from dualpath.synth.cohort import cohort_csvs, cohort_students
from dualpath.workflow import build_service

from test_aws_store import FakeDdb


class CountingDdb(FakeDdb):
    def __init__(self):
        super().__init__()
        self.reads = {"query": 0, "scan": 0, "get": 0}

    def query(self, **kwargs):
        self.reads["query"] += 1
        # Simulate a DynamoDB response that reaches the page size limit.
        return super().query(**kwargs, Limit=200)

    def scan(self, **kwargs):
        self.reads["scan"] += 1
        return super().scan(**kwargs)

    def get_item(self, **kwargs):
        self.reads["get"] += 1
        return super().get_item(**kwargs)


def _seed_cohort(client, store, tmp_path):
    students = cohort_students(300)
    sis, _ = cohort_csvs(students)
    path = tmp_path / "sis.csv"
    path.write_bytes(sis)
    cohort_response = client.post("/cohorts", json={
        "school_id": "perf-school", "school_name": "Fictional Performance High", "academic_year": "2026-2027",
    })
    assert cohort_response.status_code == 200
    cohort = cohort_response.json()
    for row in read_roster(path).rows:
        store.save(StudentCase(
            id=row.key, roster_id=row.key, cohort_id=cohort["id"], school_id=cohort["school_id"],
            status="roster_only", roster_records=[row.model_dump()],
        ), expected_version=None)
    return cohort["id"], students


def _preview(client, cohort_id, students):
    _, act = cohort_csvs(students)
    response = client.post(f"/cohorts/{cohort_id}/imports/preview", files={"file": ("act.csv", act, "text/csv")})
    assert response.status_code == 200, response.text
    return response.json()


def test_300_student_preview_matches_exhaustive_baseline(tmp_path):
    service = build_service(tmp_path, RecordSpec(name="preview", fields=[]), [FixtureExtractor()], mode="fixture")
    with closing(service.store), TestClient(create_app(service)) as client:
        cohort_id, students = _seed_cohort(client, service.store, tmp_path)
        preview = _preview(client, cohort_id, students)

    assert len(preview["ambiguous_matches"]) == 300
    assert preview["updated_students"] == preview["new_students"] == []
    # Freeze ordered candidates, scores, reasons, identifiers, and result groups.
    groups = {key: preview[key] for key in ("ambiguous_matches", "updated_students", "new_students")}
    assert sha256(json.dumps(groups, sort_keys=True).encode()) == "94886507267c4df4f247586c64dfd9678a1d727a6c4b2437eb6c3cf71beec354"


def test_preview_reads_depend_on_cohort_pages_not_act_rows(tmp_path):
    ddb = CountingDdb()
    store = DynamoDbCaseStore("cases", client=ddb)
    service = build_service(tmp_path, RecordSpec(name="preview", fields=[]), [FixtureExtractor()], mode="fixture")
    sqlite = service.store
    service.store = store
    with closing(sqlite), TestClient(create_app(service)) as client:
        cohort_id, students = _seed_cohort(client, store, tmp_path)
        for size in (1, 300):
            ddb.reads = dict.fromkeys(ddb.reads, 0)
            preview = _preview(client, cohort_id, students[:size])
            assert len(preview["ambiguous_matches"]) == size
            assert ddb.reads == {"query": 2, "scan": 0, "get": 0}

        match = preview["ambiguous_matches"][0]
        case, version = store.get(match["candidates"][0]["case_id"])
        case.identity_links.append({"linked_key": match["secondary_key"], "source_kind": "act"})
        store.save(case, expected_version=version)
        ddb.reads = dict.fromkeys(ddb.reads, 0)
        replay = _preview(client, cohort_id, students[:1])
        assert replay["ambiguous_matches"] == []
        updated, = replay["updated_students"]
        assert updated["case_id"] == case.id
        assert updated["reasons"] == ["confirmed_identity_link"]
        assert ddb.reads == {"query": 2, "scan": 0, "get": 0}


def test_candidate_filter_preserves_fuzzy_surname_boundary_and_leading_zeros():
    primary = [
        RosterRow(key="fuzzy", kind="gpa", source_row=1, values={"first_name": "Lina", "last_name": "West"}),
        RosterRow(key="zeros", kind="gpa", source_row=2, values={"student_id": "0042"}),
        RosterRow(key="same-dob", kind="gpa", source_row=3, values={"date_of_birth": "2008-02-03"}),
    ]
    incoming = RosterRow(key="incoming", kind="act", source_row=1, values={
        "first_name": "Lina", "last_name": "Wess", "student_id": "42", "date_of_birth": "2008-02-03",
    })
    result = link_roster_sources(primary, [incoming])
    assert result["auto_linked"] == result["unmatched"] == []
    ambiguous, = result["ambiguous"]
    assert ambiguous["candidates"] == [
        {"key": "zeros", "score": 65, "reasons": ["student_id differs in leading zeros"]},
        {"key": "fuzzy", "score": 35, "reasons": ["first name exact", "last name fuzzy 0.75"]},
    ]
