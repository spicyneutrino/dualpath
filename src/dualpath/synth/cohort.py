"""Fictional roster data shared by the cohort scale tests and benchmark."""

from __future__ import annotations

import csv
import io
import random
import string
from dataclasses import dataclass


@dataclass(frozen=True)
class CohortStudent:
    student_id: str
    local_student_id: str
    act_id: str
    first_name: str
    last_name: str
    grade: int
    dob: str
    gpa: str
    act_score: int


def cohort_students(count: int, *, seed: int = 2026) -> tuple[CohortStudent, ...]:
    """Generate stable IDs and a few intentional same-name pairs with distinct DOBs."""
    rng = random.Random(seed)
    students = []
    for i in range(count):
        first_name = f"Avery{i:03d}"
        last_name = "".join(rng.choices(string.ascii_uppercase, k=10))
        if i in (1, 9, 19):
            first_name, last_name = students[-1].first_name, students[-1].last_name
        students.append(CohortStudent(
            student_id=f"800{i:04d}", local_student_id=str(5000 + i), act_id=f"ACT9{i:05d}",
            first_name=first_name, last_name=last_name,
            grade=11 + i % 2, dob=f"{2008 + (i % 2)}-{i % 12 + 1:02d}-{i % 28 + 1:02d}",
            gpa=f"{rng.randint(25, 40) / 10:.4f}", act_score=rng.randint(16, 32),
        ))
    return tuple(students)


def cohort_csvs(students: tuple[CohortStudent, ...]) -> tuple[bytes, bytes]:
    """Write the SIS and ACT formats in memory so callers can upload or save them."""
    sis, act = io.StringIO(newline=""), io.StringIO(newline="")
    sis_writer, act_writer = csv.writer(sis), csv.writer(act)
    sis_writer.writerow(["Bucket", "Student Name", "Student ID", "ADA Grade", "Chrono Grade", "Homeroom",
                         "Script", "Average", "Calc Date", "StudentID"])
    act_writer.writerow(["ACT ID", "Last Name", "First Name", "Test Date", "DOB", "ACT composite score"])
    script = "Weighted Cumulative GPA"
    for student in students:
        sis_writer.writerow([
            script, f"{student.last_name}, {student.first_name}", student.student_id,
            student.grade, student.grade, "HR-A", script, student.gpa,
            "10/22/2026 8:56:53 AM", student.local_student_id,
        ])
        act_writer.writerow([
            student.act_id, student.last_name, student.first_name, "September 2026", student.dob, student.act_score,
        ])
    return sis.getvalue().encode("utf-8"), act.getvalue().encode("utf-8")
