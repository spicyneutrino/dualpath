from datetime import date, datetime

import pytest
from openpyxl import Workbook

from dualpath.roster import (
    _cell, extract_test_sittings, group_grade_script_rows, normalize_dob, parse_month_year, read_roster, read_table,
)


def test_csv_aliases_source_rows_and_unknown_columns(tmp_path):
    path = tmp_path / "scores.csv"
    path.write_text(
        'Student #,"Last, First",DOB,ACT Composite,Remark\n'
        '\n'
        '001-23,"De la Frost, Elio J.",01/02/2008,21,Keep me\n',
        encoding="utf-8",
    )
    assert read_table(path)[0]["ACT Composite"] == "21"
    roster = read_roster(path)
    assert roster.kind == "act"
    row, = roster.rows
    assert (row.key, row.source_row) == ("00123", 3)
    assert row.values == {
        "student_number": "001-23",
        "full_name": "De la Frost, Elio J.",
        "last_name": "De la Frost",
        "first_name": "Elio J.",
        "date_of_birth": "01/02/2008",
        "act_composite": "21",
        "Remark": "Keep me",
    }
    assert {column.header: column.canonical for column in roster.columns} == {
        "Student #": "student_number",
        "Last, First": "full_name",
        "DOB": "date_of_birth",
        "ACT Composite": "act_composite",
        "Remark": None,
    }


def test_xlsx_reads_all_sheets_skips_merged_title_and_preserves_padded_ids(tmp_path):
    workbook = Workbook()
    grades = workbook.active
    grades.title = "Grades"
    grades.append(["Grade report"])
    grades.merge_cells("A1:D1")
    grades.append([])
    grades.append(["Student ID", "Student Number", "GPA Weighted", "Birthdate"])
    grades.append(["S0001", 12, 3.2, date(2008, 2, 3)])
    grades["B4"].number_format = "00000"
    scores = workbook.create_sheet("Placement")
    scores.append(["Student ID", "Arithmetic", "QAS", "Reading"])
    scores.append(["S0001", 250, 270, 260])
    workbook.create_sheet("Blank")
    path = tmp_path / "roster.xlsx"
    workbook.save(path)

    raw = read_table(path)
    assert raw == [
        {"Student ID": "S0001", "Student Number": "00012", "GPA Weighted": "3.2", "Birthdate": "2008-02-03"},
        {"Student ID": "S0001", "Arithmetic": "250", "QAS": "270", "Reading": "260"},
    ]
    roster = read_roster(path)
    assert roster.kind == "unknown"
    assert [(row.kind, row.key, row.source_row) for row in roster.rows] == [
        ("gpa", "s0001", 4), ("accuplacer", "s0001", 2)
    ]
    assert roster.rows[1].values["accuplacer_reading"] == "260"
    assert {column.table for column in roster.columns} == {"Grades", "Placement"}


def test_unknown_and_duplicate_headers_keep_each_value(tmp_path):
    path = tmp_path / "misc.csv"
    path.write_text("Note,Note,\nfirst,second,third\n", encoding="utf-8")

    roster = read_roster(path)
    assert roster.kind == "unknown"
    assert roster.rows[0].values == {"Note": "first", "Note (2)": "second", "Column 3": "third"}
    assert [column.canonical for column in roster.columns] == [None, None, None]


def test_numbers_reports_actionable_error(tmp_path):
    path = tmp_path / "unreadable.numbers"
    path.write_text("invalid workbook", encoding="utf-8")

    with pytest.raises(ValueError, match=r"Export.*\.xlsx or \.csv"):
        read_roster(path)


def test_numbers_round_trip(tmp_path):
    numbers = pytest.importorskip("numbers_parser")
    doc = numbers.Document()
    table = doc.sheets[0].tables[0]
    for row, values in enumerate((("Student ID", "ACT Composite"), ("S0001", 21))):
        for column, value in enumerate(values):
            table.write(row, column, value)
    path = tmp_path / "scores.numbers"
    doc.save(str(path))

    roster = read_roster(path)
    assert roster.kind == "act"
    assert roster.rows[0].values["act_composite"] == "21"


def _numbers_roster(tmp_path, filename, rows):
    numbers = pytest.importorskip("numbers_parser")
    doc = numbers.Document()
    table = doc.sheets[0].tables[0]
    for index, row in enumerate(rows):
        for column, value in enumerate(row):
            table.write(index, column, value)
    path = tmp_path / filename
    doc.save(str(path))
    return read_roster(path)


def test_grade_script_numbers_retains_each_reading_and_identifier(tmp_path):
    roster = _numbers_roster(tmp_path, "grade-script.numbers", [
        ("Bucket", "Student Name", "Student ID", "ADA Grade", "Chrono Grade",
         "Homeroom", "Bucket", "Script", "Average", "Calc Date", "StudentID"),
        ("Fictional Cohort", "Pebble, Indigo", "STATE-009", 12.0, 11.0, "Moonbase",
         "Bucket B", "Weighted Cumulative GPA", 4.1667, "2026-09-01", "LOCAL-18"),
        ("Fictional Cohort", "Pebble, Indigo", "STATE-009", 12, 11, "Moonbase",
         "Bucket B", "WEIGHTED GPA", 4.1, "2026-10-01", "LOCAL-18"),
        ("Fictional Cohort", "Pebble, Indigo", "STATE-009", 12, 11, "Moonbase",
         "Bucket B", "Unweighted GPA", 3.3793, "2026-10-01", "LOCAL-18"),
        ("Fictional Cohort", "Pebble, Indigo", "STATE-009", 12, 11, "Moonbase",
         "Bucket B", "Custom Points", 3.2, "2026-10-01", "LOCAL-18"),
    ])

    assert roster.kind == "gpa"
    first, second, third, unknown = roster.rows
    assert first.values == {
        "bucket": "Fictional Cohort", "full_name": "Pebble, Indigo", "first_name": "Indigo",
        "last_name": "Pebble", "student_id": "STATE-009", "local_student_id": "LOCAL-18",
        "ada_grade": "12", "chrono_grade": "11", "homeroom": "Moonbase", "Bucket": "Bucket B",
        "script": "Weighted Cumulative GPA", "average": "4.1667", "calc_date": "2026-09-01",
        "weighted_gpa": "4.1667",
    }
    assert second.values["weighted_gpa"] == "4.1"
    assert third.values["unweighted_gpa"] == "3.3793"
    assert set(unknown.values).isdisjoint({"weighted_gpa", "unweighted_gpa"})
    readings = group_grade_script_rows(roster.rows)
    assert list(readings) == ["state009"]
    assert [(r.script, r.canonical_field, r.value, r.calc_date, r.source_row) for r in readings["state009"]] == [
        ("Weighted Cumulative GPA", "weighted_gpa", "4.1667", "2026-09-01", 2),
        ("WEIGHTED GPA", "weighted_gpa", "4.1", "2026-10-01", 3),
        ("Unweighted GPA", "unweighted_gpa", "3.3793", "2026-10-01", 4),
        ("Custom Points", None, "3.2", "2026-10-01", 5),
    ]
    assert all(r.source_file == "grade-script.numbers" for r in readings["state009"])


def test_act_numbers_preserves_banners_row_offsets_and_individual_sittings(tmp_path):
    roster = _numbers_roster(tmp_path, "act-roster.numbers", [
        ("Roster View for Fictional Academy",),
        ("Showing students in Fictional Academy",),
        ("ACT ID", "Last Name", "First Name", "Middle Initial", "Last Updated (CT)", "Test Date", "DOB",
         "ACT composite score", "ACT math score", "ACT science score", "ACT STEM score",
         "ACT English score", "ACT reading score", "State Org Number", "District Org Number", "School Org Number"),
        ("FAKE-01", "Pebble", "Indigo", "J", "2026-10-05", "September 2026", datetime(2008, 2, 3),
         32, 31, "--", "Not Taken", 33, 32, "000", "001", "002"),
        ("FAKE-01", "Pebble", "Indigo", "J", "2026-11-05", "Oct 2026", "02/03/2008",
         28, 35, 26, 30, "N/A", 27, "000", "001", "002"),
    ])

    assert roster.kind == "act"
    first, second = roster.rows
    assert first.key == second.key == "act:fake01"
    assert first.values["act_id"] == "FAKE-01"
    assert set(first.values).isdisjoint({"student_id", "local_student_id"})
    assert first.values["last_updated"] == "2026-10-05"
    assert [first.values[f"{org}_org_number"] for org in ("state", "district", "school")] == ["000", "001", "002"]
    assert first.values["date_of_birth"] == "2008-02-03"
    assert second.values["date_of_birth"] == "02/03/2008"
    assert normalize_dob(second.values["date_of_birth"]) == first.values["date_of_birth"]

    earlier, later = extract_test_sittings(roster.rows)
    assert earlier.model_dump() == {
        "test": "act", "test_date_raw": "September 2026", "test_date_ym": "2026-09", "act_id": "FAKE-01",
        "scores": {"act_composite": "32", "act_math": "31", "act_english": "33", "act_reading": "32"},
        "nonnumeric_scores": {"act_science": "--", "act_stem": "Not Taken"},
        "source_file": "act-roster.numbers", "source_row": 4,
    }
    assert (later.test_date_ym, later.source_row) == ("2026-10", 5)
    assert later.scores == {
        "act_composite": "28", "act_math": "35", "act_science": "26", "act_stem": "30", "act_reading": "27",
    }
    assert later.nonnumeric_scores == {"act_english": "N/A"}


def test_bucket_average_detects_gpa_and_uses_local_id_before_packet_number(tmp_path):
    path = tmp_path / "buckets.csv"
    path.write_text("Bucket,Average,StudentID,Student Number\nSample,3.2,LOCAL-18,PACKET-12\n", encoding="utf-8")
    row, = read_roster(path).rows
    assert row.kind == "gpa"
    assert row.key == "local18"
    assert row.values["student_number"] == "PACKET-12"


@pytest.mark.parametrize(("raw", "expected"), [
    ("09/2026", "2026-09"), ("2026-09", "2026-09"), ("2026-09-19", "2026-09"),
    ("2026-09-19T12:30:00", "2026-09"), ("2026-13", None), ("2026-09-31", None), (None, None),
])
def test_parse_month_year(raw, expected):
    assert parse_month_year(raw) == expected


@pytest.mark.parametrize("raw", [date(2008, 2, 3), datetime(2008, 2, 3, 10), "2008-02-03", "02/03/2008"])
def test_normalize_dob(raw):
    assert normalize_dob(raw) == "2008-02-03"


def test_absent_and_out_of_range_act_scores(tmp_path):
    path = tmp_path / "act.csv"
    path.write_text("ACT ID,ACT Composite,ACT Math,ACT STEM\nFAKE-01,36,37,\n", encoding="utf-8")
    sitting, = extract_test_sittings(read_roster(path).rows)
    assert sitting.scores == {"act_composite": "36"}
    assert sitting.nonnumeric_scores == {"act_math": "37"}
    assert sitting.test_date_raw is sitting.test_date_ym is None


@pytest.mark.parametrize(("value", "expected"), [
    (4.1667000000000005, "4.1667"), (3.2, "3.2"), (3.3793, "3.3793"), (12.0, "12"),
    (3.12345678, "3.12345678"),
])
def test_cell_removes_float_noise_and_preserves_precision(value, expected):
    assert _cell(value) == expected
