import json
import shutil

import pymupdf
import pytest

from dualpath import pipeline, runtime
from dualpath.documents import Document, load
from dualpath.extractors.adapters import get_extractor
from dualpath.schema import DocumentRecord, RecordSpec, flatten


SPEC = RecordSpec.load(runtime.ROOT / "schemas/synthetic_packet.yaml")


def parse(*pages, **config):
    pipeline._load_steps()
    ctx = pipeline.Context(Document("invented", runtime.ROOT, (), frozenset()), SPEC)
    ctx.outputs["input"] = pipeline.StepResult(list(pages))
    return pipeline.STEPS["labelled_parse"](ctx, {"text_from": "input", **config})


def test_reads_anchored_fields_with_page_and_word_confidence():
    text = (
        "First Name: Rowan   Last-Name: Vale\n"
        "D.O.B.  04/09/2011\n"
        "Student I.D.:\nR-302\n"
        "High School: Beacon Secondary School\n"
        "Graduation Year: 2029\nTerm Requested  Fall 2028\n"
        "Course: Invented Studies\nStudent Signature: Rowan Vale"
    )
    words = [{"text": word, "conf": 70 if word == "Rowan" else 95} for word in text.split()]
    result = parse(pipeline.PageText(3, text, {"words": words}))
    expected = {
        "student.first_name": "Rowan", "student.last_name": "Vale", "student.date_of_birth": "04/09/2011",
        "student.student_id": "R-302", "application.high_school_name": "Beacon Secondary School",
        "application.graduation_year": "2029", "application.term_requested": "Fall 2028",
    }
    present = {path: r for path, r in result.output.fields.items() if r.status == "present"}
    assert {path: r.value for path, r in present.items()} == expected
    assert all(r.page == 3 and r.needs_review and r.value in r.evidence for r in present.values())
    assert result.notes["ocr_min_word_confidence"]["fields.student.first_name"] == 70
    assert result.notes["ocr_min_word_confidence"]["fields.student.last_name"] == 95
    assert {"terms", "courses", "signatures", "seals"} <= set(result.notes["unsupported"])
    assert not result.output.terms


def test_unlabelled_and_unrelated_text_stays_blank():
    result = parse(pipeline.PageText(1, "Rowan Vale\nTerm Requested:\nInstructions: contact the school\n"
                                       "First Name:    Last Name:\n\nStudent ID:\n"))
    assert result.output.fields["student.first_name"].status == "blank"
    assert all(r.status == "blank" and r.value is None for r in result.output.fields.values())
    assert "ocr_min_word_confidence" not in result.notes


def test_duplicate_labels_keep_distinct_candidates_with_evidence():
    result = parse(pipeline.PageText(2, "Cumulative G.P.A.: 3.25"),
                   pipeline.PageText(4, "Cumulative GPA  3.25\nCumulative GPA: 3.75"))
    gpa = result.output.fields["transcript.cumulative_gpa"]
    assert (gpa.value, gpa.page, gpa.alternatives, gpa.needs_review) == ("3.25", 2, ["3.75"], True)
    assert result.notes["alternative_evidence"]["fields.transcript.cumulative_gpa"] == [
        {"page": 4, "value": "3.75", "evidence": "Cumulative GPA: 3.75", "needs_review": True},
    ]


def test_transcript_labels_do_not_read_grade_from_a_term_heading():
    text = "High School: Fictional Secondary\nGrade 11\nGrade 9 2024-25\nTotal Credits Earned  19.5"
    fields = parse(pipeline.PageText(1, text), section="transcript").output.fields
    assert fields["transcript.school_name"].value == "Fictional Secondary"
    assert fields["application.high_school_name"].status == "blank"
    assert fields["transcript.student_grade_level"].value == "11"
    assert not fields["transcript.student_grade_level"].alternatives
    assert fields["transcript.total_credits"].value == "19.5"


def test_application_gpa_does_not_populate_transcript_gpa():
    fields = parse(pipeline.PageText(1, "Cumulative GPA: 3.59"), section="application_academic").output.fields
    assert fields["transcript.cumulative_gpa"].status == "blank"


@pytest.mark.parametrize(("title", "score_line", "key", "score"), [
    ("ACT Score Report", "Mathematics  27  24-30  91", "math", "27"),
    ("ACCUPLACER Individual Score Report", "Quantitative Reasoning, Algebra, and Statistics: 256", "qas", "256"),
])
def test_reads_unambiguous_score_rows(title, score_line, key, score):
    result = parse(pipeline.PageText(2, f"{title}\nTest Date: July 2026\n{score_line}"))
    test, = result.output.tests
    assert test.test.value == title.split()[0]
    assert test.date.value == "July 2026"
    assert test.scores[key].value == score
    assert all(r.page == 2 and r.needs_review and r.evidence for r in (test.test, test.date, test.scores[key]))


def test_native_reads_selected_page_and_reports_missing_text_layer(tmp_path):
    path = tmp_path / "invented.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((20, 40), "School Name: Fictional Academy")
        blank = pdf.new_page()
        blank.insert_image(blank.rect, stream=pdf[0].get_pixmap(dpi=30).tobytes("png"))
        pdf.new_page().insert_text((20, 40), "School Name: Example High School\nSchool Name: Other High School")
        pdf.save(path)
    extractor = get_extractor("native-labelled")
    source = load(path, dpi=72)
    result = extractor.extract(source, [3], "transcript", SPEC)
    school = result.record.fields["transcript.school_name"]
    assert (school.value, school.page, school.alternatives) == ("Example High School", 3, ["Other High School"])
    assert result.notes["steps"]["parse"]["alternative_evidence"]["fields.transcript.school_name"][0]["page"] == 3
    scanned = extractor.extract(source, [2], "transcript", SPEC)
    assert scanned.record == DocumentRecord()
    assert scanned.notes["no_text_layer"] is True
    assert "error" not in scanned.notes


def test_tesseract_labelled_reads_dev_variant(tmp_path, monkeypatch):
    dataset = runtime.ROOT / "data/synthetic/v1"
    manifest = dataset / "dataset.json"
    if not manifest.is_file() or not shutil.which("tesseract"):
        pytest.skip("synthetic dataset or Tesseract is absent")
    variant = next(v for v in json.loads(manifest.read_text())["variants"]
                   if v["split"] == "dev" and v["profile"] == "clean_scan" and v["family"] == "act_report")
    folder = dataset / "variants" / variant["variant_id"]
    monkeypatch.setattr(runtime, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(runtime, "RESULTS_DIR", tmp_path / "results")
    result = get_extractor("tesseract-labelled").extract(
        load(folder / variant["path"]), [1], variant["family"], SPEC)
    assert result.method == "tesseract-labelled" and "error" not in result.notes
    present = [r for r in flatten(result.record).values() if r.status == "present"]
    assert present
    assert all(r.page == 1 and r.evidence and r.needs_review for r in present)
    assert not result.record.terms


def test_transcript_header_and_explicit_summary():
    text = ("Fictional Academy   Academic Record\n"
            "110 Example Rd, Sample City, XS 12345   Phone 555-0100\n"
            "Last Name Vale   First Rowan   Grade 11\n"
            "Grade 9 2024-25\nSemester GPA 4.0\n"
            "Cumulative GPA (unweighted) 3.17   Weighted GPA 3.52\n"
            "Credits Attempted 17.5   Total Credits Earned 16.5\n"
            "Expected Graduation May 2028")
    fields = parse(pipeline.PageText(2, text), section="transcript").output.fields
    expected = {"transcript.school_name": "Fictional Academy", "student.first_name": "Rowan",
                "student.last_name": "Vale",
                "transcript.student_grade_level": "11", "transcript.cumulative_gpa": "3.17",
                "transcript.weighted_gpa": "3.52", "transcript.credits_attempted": "17.5",
                "transcript.total_credits": "16.5", "transcript.graduation_date": "May 2028"}
    assert {key: reading.value for key, reading in fields.items() if reading.status == "present"} == expected
    assert all(fields[key].needs_review for key in expected)


def test_school_title_requires_address_and_summary_values_must_be_numeric():
    fields = parse(pipeline.PageText(1, "Fictional Academy\nStudent Record\n"
                                       "Unweighted GPA 3.2 of 4\nWeighted GPA pending"),
                   section="transcript").output.fields
    assert all(fields[f"transcript.{key}"].status == "blank"
               for key in ("school_name", "cumulative_gpa", "weighted_gpa"))


def test_application_label_columns_and_explicit_requests():
    text = ("Last Name     First Name\nVale          Rowan\n"
            "Program Type: Career & Technical Education\n"
            "Program of Study: Creative Technology\n"
            "Requested Course 1: Introductory Design\n"
            "Second Requested Course: Design Lab\n"
            "Student Date Signed: 03/04/2026\nRev. March 1, 2026\n"
            "Term Requested: Spring 2027   Fall 2027")
    fields = parse(pipeline.PageText(1, text), section="application_cte").output.fields
    expected = {"student.last_name": "Vale", "student.first_name": "Rowan",
                "application.program_type": "Career & Technical Education",
                "application.cte_program": "Creative Technology",
                "application.course_1_name": "Introductory Design",
                "application.course_2_name": "Design Lab",
                "application.signed_date": "03/04/2026",
                "application.form_revision_date": "March 1, 2026"}
    assert {key: reading.value for key, reading in fields.items() if reading.status == "present"} == expected


def test_application_does_not_pair_partially_empty_columns_or_choose_program():
    text = "Last Name   First Name\nRowan\nProgram Type: Academic   Career & Technical Education"
    fields = parse(pipeline.PageText(1, text), section="application_academic").output.fields
    assert all(reading.status == "blank" for reading in fields.values())


def test_classified_act_history_keeps_attempts_separate_and_ignores_summary():
    text = ("Student Score History\nTest Date   Location   English   Math   Composite   Writing\n"
            "May 2026    Test Center   25   28   26   --\n"
            "July 2026   Test Center   99   31   29   10\n"
            "August 2026   Test Center   32   30   8\n"
            "Highest score by subject\nEnglish: 35")
    reports = parse(pipeline.PageText(2, text), section="act_report").output.tests
    assert [report.date.value for report in reports] == ["May 2026", "July 2026"]
    assert [{key: score.value for key, score in report.scores.items()} for report in reports] == [
        {"english": "25", "math": "28", "composite": "26"},
        {"math": "31", "composite": "29", "writing": "10"},
    ]
    assert all(r.needs_review for report in reports for r in (report.test, report.date, *report.scores.values()))
    assert not parse(pipeline.PageText(2, text)).output.tests


def test_accuplacer_panel_requires_a_scale_and_in_range_score():
    text = ("Student Score Report\nDate Tested: March 2026\n"
            "Reading\nScore scale 200-300.\n245\n"
            "Writing\nScore scale 200-300.\n301\n"
            "Arithmetic\nInstructions\n250")
    report, = parse(pipeline.PageText(1, text), section="accuplacer_report").output.tests
    assert report.date.value == "March 2026"
    assert {key: score.value for key, score in report.scores.items()} == {"reading": "245"}
    assert not parse(pipeline.PageText(1, text + "\nTest Date: April 2026"),
                     section="accuplacer_report").output.tests
    assert not parse(pipeline.PageText(1, "ACT Score Report\nComposite: 25"),
                     section="accuplacer_report").output.tests
