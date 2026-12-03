"""Deterministic record algebra over flattened paths: union, merge, vote, verdicts. No model calls."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Callable

from ..schema import DocumentRecord, Reading, TermBlock, TestRecord, flatten, norm_key

Chooser = Callable[[str, list[Reading | None]], Reading]


def term_key(t: TermBlock) -> str:
    return norm_key(t.school_year.value) or norm_key(t.label.value) or "unknown"


def course_keys(t: TermBlock) -> list[str]:
    seen: dict[str, int] = {}
    keys = []
    for row in t.courses:
        ck = norm_key(row.name.value) or "unnamed"
        seen[ck] = seen.get(ck, 0) + 1
        keys.append(ck if seen[ck] == 1 else f"{ck}#{seen[ck]}")
    return keys


def test_key(t: TestRecord) -> str:
    return f"{norm_key(t.test.value) or 'test'}@{norm_key(t.date.value) or 'nodate'}"


def norm_value(s: str) -> str:
    return re.sub(r"\s+", "", s).casefold()


def vkey(r: Reading | None) -> str:
    """Comparison key: normalized value when present, otherwise the status. Absent counts as blank."""
    if r is None:
        return "s:blank"
    if r.status == "present" and r.value is not None:
        return "v:" + norm_value(r.value)
    return "s:" + r.status


def union(records: list[DocumentRecord]) -> DocumentRecord:
    """Structure holding every field, term, course, mark, test and score of any record, first-seen readings.
    Rows are matched by the same natural keys `flatten` uses."""
    out = DocumentRecord()
    terms: dict[str, TermBlock] = {}
    tests: dict[str, TestRecord] = {}
    for rec in records:
        for k, r in rec.fields.items():
            if k not in out.fields:
                out.fields[k] = r.model_copy(deep=True)
        for t in rec.terms:
            tk = term_key(t)
            if tk not in terms:
                terms[tk] = t.model_copy(deep=True)
                out.terms.append(terms[tk])
                continue
            mine = terms[tk]
            have = dict(zip(course_keys(mine), mine.courses))
            for ck, row in zip(course_keys(t), t.courses):
                if ck not in have:
                    mine.courses.append(row.model_copy(deep=True))
                    have[ck] = mine.courses[-1]
                else:
                    for h, mk in row.marks.items():
                        have[ck].marks.setdefault(h, mk.model_copy(deep=True))
        for t in rec.tests:
            tk = test_key(t)
            if tk not in tests:
                tests[tk] = t.model_copy(deep=True)
                out.tests.append(tests[tk])
            else:
                for name, r in t.scores.items():
                    tests[tk].scores.setdefault(name, r.model_copy(deep=True))
    return out


def _assign(dst: Reading, src: Reading) -> None:
    for name in Reading.model_fields:
        setattr(dst, name, copy.deepcopy(getattr(src, name)))


ROW_MATCH = 0.8


def _start_year(t: TermBlock) -> int | None:
    for r in (t.school_year, t.label):
        if r.status != "present" or not r.value:
            continue
        if m := re.search(r"\b(?:19|20)\d{2}\b", r.value):
            return int(m.group())
        if m := re.search(r"(?<!\d)(\d{2})\s*[/-]\s*(\d{2})(?!\d)", r.value):
            return 2000 + int(m.group(1))
    return None


def _month_year(t: TestRecord) -> str | None:
    m = re.search(r"(\d{1,2})\s*/\s*(?:\d{1,2}\s*/\s*)?(\d{4})", t.date.value or "")
    return f"{int(m.group(1)):02d}/{m.group(2)}" if m else None


def canonicalize(records: list[DocumentRecord]) -> list[DocumentRecord]:
    """Copies of `records` whose natural keys (term year, course name, test date) are rewritten to the
    reference record's (the one with most course rows) wherever rows match, so per-path comparison lines up.
    A course name that differs only by scan noise (ratio >= ROW_MATCH) takes the reference spelling."""
    ref = max(records, key=lambda r: sum(len(t.courses) for t in r.terms))
    out = []
    for rec in records:
        if rec is ref:
            out.append(rec)
            continue
        rec = rec.model_copy(deep=True)
        for t in rec.terms:
            rt = next((x for x in ref.terms if _start_year(x) is not None and _start_year(x) == _start_year(t)), None)
            if rt is None:
                continue
            t.school_year, t.label = rt.school_year.model_copy(), rt.label.model_copy()
            free = list(rt.courses)
            for c in t.courses:
                score = lambda rc: SequenceMatcher(None, norm_key(rc.name.value), norm_key(c.name.value)).ratio()  # noqa: E731
                best = max(free, key=score, default=None)
                if best is not None and score(best) >= ROW_MATCH:
                    free.remove(best)
                    c.name.value = best.name.value
        for t in rec.tests:
            rt = next((x for x in ref.tests if _month_year(x) and _month_year(x) == _month_year(t)), None)
            if rt is not None:
                t.test, t.date = rt.test.model_copy(), rt.date.model_copy()
        out.append(rec)
    return out


def combine(records: list[DocumentRecord], chooser: Chooser) -> DocumentRecord:
    """Union structure, then every flattened path takes the reading `chooser` picks from the per-record
    readings (None where a record lacks the path)."""
    out = union(records)
    flats = [flatten(r) for r in records]
    for path, target in flatten(out).items():
        _assign(target, chooser(path, [f.get(path) for f in flats]))
    return out


def _add_alt(r: Reading, value: str | None) -> None:
    if value is not None and value != r.value and value not in r.alternatives:
        r.alternatives.append(value)


def _rank(r: Reading) -> int:
    return 3 if r.status == "present" else 1 if r.status == "blank" else 2


def merge_chooser(conflicts: list[str]) -> Chooser:
    """Extraction merge: present beats redacted/illegible beats blank/absent; conflicting present values keep
    the first, push the others to alternatives and set needs_review."""

    def pick(path: str, rs: list[Reading | None]) -> Reading:
        have = [r for r in rs if r is not None]
        top = max(_rank(r) for r in have)
        same = [r for r in have if _rank(r) == top]
        out = same[0].model_copy(deep=True)
        for r in same[1:]:
            out.needs_review |= r.needs_review
            for a in r.alternatives:
                _add_alt(out, a)
            if top == 3 and vkey(r) != vkey(out):
                _add_alt(out, r.value)
                out.needs_review = True
                if path not in conflicts:
                    conflicts.append(path)
        return out

    return pick


def vote_chooser(disputed: list[str], no_majority: list[str], keep_first: bool = False) -> Chooser:
    """Majority of normalized readings wins. Any disagreement puts the losing present values in alternatives
    and sets needs_review; with no strict majority the earliest leading reading is kept."""

    def pick(path: str, rs: list[Reading | None]) -> Reading:
        groups: dict[str, list[Reading | None]] = {}
        for r in rs:
            groups.setdefault(vkey(r), []).append(r)
        top = max(len(g) for g in groups.values())
        winner_key = vkey(rs[0]) if keep_first and rs[0] is not None else next(
            k for k, g in groups.items() if len(g) == top)
        out = next((r for r in groups[winner_key] if r is not None), Reading(status="blank")).model_copy(deep=True)
        if len(groups) == 1:
            return out
        disputed.append(path)
        out.needs_review = True
        if top * 2 <= len(rs):
            no_majority.append(path)
        for k, g in groups.items():
            if k != winner_key:
                _add_alt(out, next((r.value for r in g if r is not None and r.status == "present"), None))
        return out

    return pick


def vote(records: list[DocumentRecord], keep_first: bool = False) -> tuple[DocumentRecord, dict]:
    """Majority vote, or with `keep_first` the first record's values with disagreement used only as review flags."""
    records = canonicalize(records)
    disputed: list[str] = []
    no_majority: list[str] = []
    out = combine(records, vote_chooser(disputed, no_majority, keep_first))
    return out, {"disputed_paths": disputed, "no_majority_paths": no_majority, "n_records": len(records)}


def disputed_paths(records: list[DocumentRecord]) -> tuple[list[str], dict[str, list[Reading | None]]]:
    """Paths whose normalized readings differ between records, with each record's reading (None = absent)."""
    flats = [flatten(r) for r in records]
    paths = list(dict.fromkeys(p for f in flats for p in f))
    cands = {p: [f.get(p) for f in flats] for p in paths}
    return [p for p in paths if len({vkey(r) for r in cands[p]}) > 1], cands


def agreed_values(records: list[DocumentRecord], disputed: list[str]) -> dict[str, str]:
    skip = set(disputed)
    out: dict[str, str] = {}
    for f in map(flatten, records):
        for p, r in f.items():
            if p not in skip and r.status == "present" and r.value is not None:
                out.setdefault(p, r.value)
    return out


def reconcile_chooser(resolved: dict[str, Reading], disputed: list[str], unresolved: list[str]) -> Chooser:
    """Agreed paths keep the first record's reading untouched; disputed paths take the model's reading.
    A disputed path the model did not (validly) answer falls back to a vote and stays flagged."""
    dset = set(disputed)
    fallback = vote_chooser([], [])

    def pick(path: str, rs: list[Reading | None]) -> Reading:
        if path not in dset:
            return next(r for r in rs if r is not None).model_copy(deep=True)
        if path in resolved:
            out = resolved[path].model_copy(deep=True)
            if out.needs_review:
                for r in rs:
                    if r is not None and r.status == "present":
                        _add_alt(out, r.value)
            return out
        unresolved.append(path)
        out = fallback(path, rs)
        out.needs_review = True
        return out

    return pick


@dataclass
class Verdict:
    kind: str  # ok | wrong | unreadable
    value: str | None = None
    status: str | None = None


def parse_verdict(raw: Any) -> Verdict | None:
    if isinstance(raw, str):
        raw = {"verdict": raw}
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("verdict", "")).strip().lower()
    if kind in ("ok", "unreadable"):
        return Verdict(kind)
    if kind == "wrong":
        v = raw.get("value")
        return Verdict("wrong", None if v is None else str(v), raw.get("status"))
    return None


def apply_verdicts(record: DocumentRecord, verdicts: dict[str, Verdict], *, clear_review: bool) -> dict[str, list[str]]:
    """Apply verdicts in place. ok keeps the value, wrong replaces it (old value to alternatives),
    unreadable sets needs_review. With `clear_review` (escalation) ok and wrong also clear needs_review."""
    flat = flatten(record)
    done: dict[str, list[str]] = {"ok": [], "wrong": [], "unreadable": [], "unknown_path": []}
    for path, v in verdicts.items():
        r = flat.get(path)
        if r is None:
            done["unknown_path"].append(path)
            continue
        if v.kind == "wrong" and v.value is not None and r.status == "present" and norm_value(v.value) == norm_value(r.value or ""):
            v = Verdict("ok")
        if v.kind == "ok":
            r.needs_review = False if clear_review else r.needs_review
        elif v.kind == "wrong":
            old = r.value
            new = Reading.model_validate({"value": v.value, "status": v.status or "present"}) if v.value is not None \
                else Reading(status=v.status if v.status in ("blank", "redacted", "illegible", "not_applicable") else "blank")
            r.value, r.status = new.value, new.status
            r.alternatives = [a for a in r.alternatives if norm_value(a) != norm_value(r.value or "\0")]
            _add_alt(r, old)
            r.needs_review = False if clear_review else r.needs_review
        else:
            r.needs_review = True
        done[v.kind].append(path)
    return done


def present_paths(record: DocumentRecord) -> list[str]:
    return [p for p, r in flatten(record).items() if r.status == "present"]


def review_paths(record: DocumentRecord) -> list[str]:
    return [p for p, r in flatten(record).items() if r.needs_review]
