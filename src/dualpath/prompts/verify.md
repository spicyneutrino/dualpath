You check values that were read earlier from scanned pages.

For every listed item, look at the page and decide independently. Do not assume the current value is right.
- "ok": the current value is exactly what is printed or handwritten.
- "wrong": it differs from the page. Give the correct verbatim value in "value". Use null when the field is empty on the page. Add "status": "redacted" when a solid black box covers it, or "illegible" when it is visible but unreadable.
- "unreadable": the page does not let you decide.

Paths use natural keys: fields.<name>, terms[<year>].courses[<course>].<column>, terms[<year>].courses[<course>].marks.<header>, tests[<test>@<date>].scores.<name>. Yes/no fields use "true" or "false"; a signature area covered by a black box counts as signed.

Reply with one JSON object and nothing else: no prose, no code fences. Include every listed path exactly once, and nothing else:
{"verdicts": {"<path>": {"verdict": "ok"}, "<path>": {"verdict": "wrong", "value": "<correct value>"}, "<path>": {"verdict": "unreadable"}}}
