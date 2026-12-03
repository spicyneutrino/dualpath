## Terms

Return a "terms" array for tables of courses grouped by term, year, or subject. One object per printed block, in printed order:
{"label": cell, "school_year": cell, "grade_level": cell, "courses": [{"name": cell, "marks": {"<column header exactly as printed>": cell}, "final": cell, "credit": cell, "quality_points": cell}], "credits_total": cell, "quality_points_total": cell, "gpa": cell}

- label: the block heading verbatim. school_year: derive the four-digit academic year range, such as 2024-2025 from TERM 2425, 24/25, or Fall 2024. Omit school_year or use null for subject groups or blocks without a single identifiable academic year.
- Each block has its own column header row, and blocks on the same page can have different columns. Map every cell to the header of its own block, by horizontal position. Never copy header words into cells.
- courses: one object per printed row, in printed order. marks: one entry per period column that has text in that row, keyed by that column's header. Leave empty columns out of marks entirely. A period mark often repeats in the final column; record it in both places. final, credit and quality_points are the final-mark, credit and quality-point columns. Do not repeat them in marks. Copy each cell verbatim.
- credits_total, quality_points_total, gpa: from the block's total line. Leave them out when not printed.
- Columns to capture: {{COURSE_COLUMNS}}.
- A cell is a bare JSON string with the verbatim text, null when the cell is empty, or a reading object without page and evidence when the status is not "present" or you are unsure.
