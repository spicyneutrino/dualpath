## Tests

Return a "tests" array for standardized-test score labels or score reports. One object per label or report:
{"test": cell, "date": cell, "location": cell, "scores": {"<score name>": cell}}

- test: the exam's name as printed (for example ACT, SAT, ACCUPLACER), never the report or page title. date: the date box, verbatim. location: verbatim.
- scores: use only these keys, and only for scores that are printed: {{SCORE_KEYS}}.
- A cell is a bare JSON string, null when empty, or a reading object without page and evidence when the status is not "present" or you are unsure.
- Labels may be small, upside down or sideways. Read each one in its own orientation and digit by digit.
