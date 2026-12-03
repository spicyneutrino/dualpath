import io
import shutil

import pytest
from PIL import Image, ImageEnhance

from dualpath.classify import classify_page, classify_pages, group_documents, unknown_page_issues
from dualpath.documents import Page


@pytest.mark.parametrize(("ocr", "label"), [
    ("HIGH SCHOOL TRANSCRIPT\nCourse     Final Mark    Credit\nCumulative GPA\nClass Rank", "transcript"),
    ("Dual-Credit Application\nTerm requested\nRequested courses\nAcademic program", "application_academic"),
    ("Dual Enrollment Application\nCareer and Technical Education\nProgram of study\nCareer interest",
     "application_cte"),
    ("Dual Enrollment Application\nTerm requested\nCareer interest\nSchool Coordinator Approval",
     "application_cte"),
    ("Dual Enrollment Application\nProgram type: Academic / Career & Technical Education\nCourse request",
     "application_academic"),
    ("Dual Enrollment Application\nProgram type: o Acddemic o Career & Technical Education\nCourse request",
     "application_academic"),
    ("Test Date   English   Math   Reading   Science   Composite   Percentile", "act_report"),
    ("Placement Test Results\nQuantitative Reasoning, Algebra, and Statistics\nScaled score 245",
     "accuplacer_report"),
    ("Student Score Report\nAdvanced Algebra and Functions", "accuplacer_report"),
    ("Test Session\nStudent Score Report\n248 Scaled Score\n263 Scaled Score", "accuplacer_report"),
    ("Dear Admissions Committee,\nI highly recommend this student.\nSincerely,\nA Teacher", "recommendation"),
    ("Student Score Report\nTest Date\nEnglish 22\nMathematics 25\nReading 24", "act_report"),
    ("Grade Credit Course\nCumulative GPA 3.82", "transcript"),
    ("Verification of Enrollment\nThe student attends this school.", "supplemental"),
    ("Proof of Residency\nUtility bill", "supplemental"),
])
def test_document_cues(ocr, label):
    result = classify_page(Page(7, b""), ocr)
    assert (result.page, result.label) == (7, label)
    assert 0 < result.confidence <= 1
    assert result.signals


@pytest.mark.parametrize("ocr", [
    "", "| «= Ol ©", "High School\nStudent Name\nDate of Birth\nPage 2 of 3",
    "A transcript and ACT score report are required with this packet.",
    "Student Score Report\nLast Name\nDate of Birth\nTest Date",
    "Dual credit packet\nAttach your ACCUPLACER score report and transcript",
    "English\nMathematics\nReading\nScience",
    "Course Grade Credit",
    "ACT Score Report\nACCUPLACER Individual Score Report",
])
def test_weak_or_conflicting_evidence_falls_back_to_unknown(ocr):
    result = classify_page(Page(1, b""), ocr)
    assert result.label == "unknown"
    assert result.confidence < 0.6
    assert result.signals


def test_grouping_and_warning_evidence():
    texts = [
        "High school transcript\nCourse Grade Credit\nClass Rank",
        "Page 2 of 2\nGrade Credit Course\nCumulative GPA",
        "",
        "Page 4 of 6\nStudent Name",
        "High school transcript\nCourse Grade Credit",
        "Dual Enrollment Application\nCTE coordinator\nProgram of study\nCourse request",
        "Parent / Guardian Information\nStudent signature\nCounselor certification",
    ]
    classes = [classify_page(Page(i, b""), text) for i, text in enumerate(texts, 1)]
    docs = group_documents(classes, "packet.pdf", "0123456789")
    assert [(d.id, d.label, d.pages) for d in docs] == [
        ("01234567-d1", "transcript", [1, 2]),
        ("01234567-d2", "unknown", [3]),
        ("01234567-d3", "unknown", [4]),
        ("01234567-d4", "transcript", [5]),
        ("01234567-d5", "application_cte", [6, 7]),
    ]
    assert all(d.filename == "packet.pdf" and d.sha256 == "0123456789" for d in docs)
    assert docs[-1].page_classes[-1].label == "application_cte"
    assert classes[-1].label == "application_academic"
    warnings = {(i.kind, i.evidence[0].document_id, i.evidence[0].page)
                for i in unknown_page_issues(docs) if i.severity == "warning"}
    assert ("unknown_page", "01234567-d2", 3) in warnings
    assert ("unknown_page", "01234567-d3", 4) in warnings
    assert ("validation", "01234567-d5", 7) in warnings


def test_same_label_with_a_page_number_gap_is_separate():
    classes = [classify_page(Page(i, b""), "High school transcript") for i in (1, 3)]
    assert [d.pages for d in group_documents(classes, "packet.pdf", "0123456789")] == [[1], [3]]
    assert classify_pages([]) == []


@pytest.mark.skipif(not shutil.which("tesseract"), reason="local Tesseract is unavailable")
def test_rotated_synthetic_page_uses_disk_cache(tmp_path, monkeypatch):
    import pymupdf

    from dualpath.synth.records import make_student
    from dualpath.synth.templates import render

    monkeypatch.chdir(tmp_path)
    doc = render("R3-accuplacer-isr", make_student(5, 2026), seed=2)
    with pymupdf.open(stream=doc.finish()) as pdf:
        raster = pdf[0].get_pixmap(dpi=145, colorspace=pymupdf.csGRAY)
    image = Image.frombytes("L", (raster.width, raster.height), raster.samples)
    image = ImageEnhance.Contrast(image.rotate(90, expand=True)).enhance(0.65)
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    page = Page(1, stream.getvalue())
    [result] = classify_pages([page])
    assert result.label == "accuplacer_report"
    assert list((tmp_path / ".cache").rglob(f"{page.sha256}.txt"))
    monkeypatch.setenv("PATH", str(tmp_path))
    assert classify_page(page) == result


@pytest.mark.skipif(not shutil.which("tesseract"), reason="local Tesseract is unavailable")
def test_blank_image_is_unknown(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    image = io.BytesIO()
    Image.new("L", (300, 500), color=255).save(image, format="PNG")
    result = classify_page(Page(1, image.getvalue()))
    assert result.label == "unknown"
    assert "No readable text" in result.signals



@pytest.mark.parametrize(("first", "expected", "retried"), [
    ("Student Name", "transcript", True),
    ("ACT Score Report\nACCUPLACER Individual Score Report", "unknown", False),
])
def test_ocr_retry_recovers_missing_text_without_overriding_conflicts(monkeypatch, first, expected, retried):
    calls = []

    def read_text(page, *, retry=False):
        calls.append(retry)
        return "Official Transcript\nCourse Grade Credit\nCumulative GPA" if retry else first

    monkeypatch.setattr("dualpath.classify._ocr_text", read_text)
    result = classify_page(Page(1, b""))
    assert result.label == expected
    assert result.confidence < 0.80
    assert calls == ([False, True] if retried else [False])


def test_academic_certification_continuation():
    first = classify_page(Page(1, b""), "Dual Credit Application\nRequested Courses\nStreet Address")
    continuation = classify_page(Page(2, b""), (
        "PARENT / GUARDIAN INFORMATION\n"
        "I certify that the information on thes application ts complete and correct.\n"
        "PARENT (GU ARDEAN SIGMATUBE\nDATE SIGNED"
    ))
    assert continuation.label == "application_academic"
    assert continuation.confidence < 0.80
    [application] = group_documents([first, continuation], "packet.pdf", "0123456789")
    assert application.pages == [1, 2]


@pytest.mark.parametrize("text", [
    "I consent to the visit.",
    "I certify the trip application is complete and correct.",
    "I certify that the information on this trip application is complete and correct.",
])
def test_guardian_consent_does_not_merge_with_academic_application(text):
    first = classify_page(Page(1, b""), "Dual Credit Application\nRequested Courses\nStreet Address")
    page = classify_page(Page(2, b""), "PARENT / GUARDIAN INFORMATION\nDATE SIGNED\n" + text)
    assert page.label == "unknown"
    assert [doc.pages for doc in group_documents([first, page], "packet.pdf", "0123456789")] == [[1], [2]]
