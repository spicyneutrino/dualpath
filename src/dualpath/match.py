"""Explainable, deterministic matching of extracted identities against local rosters."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import datetime
from difflib import SequenceMatcher
from typing import Literal

from pydantic import BaseModel

from .domain import Issue
from .normalize import normalize
from .roster import RosterRow, normalize_id, split_name


class StudentIdentity(BaseModel):
    first_name: str | None = None
    last_name: str | None = None
    full_name: str | None = None
    date_of_birth: str | None = None
    student_id: str | None = None
    local_student_id: str | None = None
    student_number: str | None = None
    act_id: str | None = None
    middle_name: str | None = None
    high_school: str | None = None
    grade_level: str | int | None = None
    graduation_year: str | int | None = None


class IdentityLink(BaseModel):
    student_key: str
    linked_key: str
    source_kind: str = ""
    actor: str = ""
    reason: str = ""
    ts: str = ""


class MatchCandidate(BaseModel):
    key: str
    score: float
    reasons: list[str]


class MatchResult(BaseModel):
    status: Literal["matched", "ambiguous", "none"]
    candidates: list[MatchCandidate]
    matched_key: str | None = None


def _name(value: str | None) -> str:
    text = unicodedata.normalize("NFKD", (value or "").casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = re.sub(r"['’ʼ.\-‐‑–—]", "", text)
    words = re.findall(r"[^\W_]+", text)
    if len(words) > 1 and words[-1] in {"jr", "sr", "ii", "iii", "iv", "v"}:
        words.pop()
    return " ".join(words)


def normalize_identity(identity: StudentIdentity) -> StudentIdentity:
    """Canonicalize identity values while retaining every digit of the student ID."""
    first, last = identity.first_name or "", identity.last_name or ""
    if identity.full_name:
        full_first, full_last = split_name(identity.full_name)
        first, last = first or full_first, last or full_last
    elif "," in first and not last:
        first, last = split_name(first)
    elif "," in last and not first:
        first, last = split_name(last)
    given = _name(first).split()
    dob = normalize(identity.date_of_birth, "date")
    if not dob and identity.date_of_birth:
        try:
            dob = datetime.fromisoformat(identity.date_of_birth).date().isoformat()
        except ValueError:
            pass
    return StudentIdentity(
        first_name=given[0] if given else None,
        last_name=_name(last).replace(" ", "") or None,
        date_of_birth=dob,
        student_id=normalize_id(identity.student_id) or None,
        local_student_id=normalize_id(identity.local_student_id) or None,
        student_number=normalize_id(identity.student_number) or None,
        act_id=normalize_id(identity.act_id) or None,
        middle_name=_name(identity.middle_name) or (
            " ".join(given[1:]) if identity.full_name and any(len(word) > 1 for word in given[1:]) else None
        ),
        high_school=_name(identity.high_school) or None,
        grade_level=normalize(str(identity.grade_level), "integer"),
        graduation_year=normalize(str(identity.graduation_year), "integer"),
    )


_MIN_NAME_SIMILARITY = 0.75


def _name_score(left: str | None, right: str | None, label: str, reasons: list[str]) -> float:
    if not left or not right:
        return 0
    if left == right:
        reasons.append(f"{label} exact")
        return 1
    ratio = SequenceMatcher(None, left, right).ratio()
    if ratio >= _MIN_NAME_SIMILARITY:
        reasons.append(f"{label} fuzzy {ratio:.2f}")
        return ratio
    reasons.append(f"{label} mismatch")
    return 0


_ID_FIELDS = ("student_id", "local_student_id", "student_number", "act_id")


def _score(
    identity: StudentIdentity, key: str, other: StudentIdentity, *, link_sources: bool
) -> tuple[MatchCandidate, bool] | None:
    reasons = []
    exact_id = id_mismatch = loose_id = False
    for field in _ID_FIELDS:
        left, right = getattr(identity, field), getattr(other, field)
        if field == "student_id" and not link_sources and left and left == other.student_number:
            right = other.student_number
            reasons.append("student_number exact")
        if not left or not right:
            continue
        if left == right:
            reasons.append(f"{field} exact")
            exact_id = True
        elif field == "student_id" and left.isdecimal() and right.isdecimal() and (
            left.lstrip("0") == right.lstrip("0")
        ):
            reasons.append("student_id differs in leading zeros")
            loose_id = True
        else:
            reasons.append(f"{field} mismatch")
            id_mismatch = True
    score = 100 if exact_id else 65 if loose_id else 0

    first = _name_score(identity.first_name, other.first_name, "first name", reasons)
    last = _name_score(identity.last_name, other.last_name, "last name", reasons)
    exact_names = first == last == 1
    plausible_names = first > 0 and last > 0
    if not (exact_id or loose_id or plausible_names):
        return None
    score += 20 * first + 20 * last

    dob_exact = dob_mismatch = False
    if identity.date_of_birth and other.date_of_birth:
        left, right = identity.date_of_birth, other.date_of_birth
        dob_exact = left == right and len(left) == 10
        dob_mismatch = not (left.startswith(right) or right.startswith(left))
        if dob_exact:
            score += 30
            reasons.append("dob exact")
        elif dob_mismatch:
            score -= 15
            reasons.append("dob mismatch")
    for field in ("high_school", "grade_level", "graduation_year"):
        value = getattr(identity, field)
        if value is not None and value == getattr(other, field):
            score += 2
            reasons.append(f"{field} exact")
    agrees = (exact_names and (exact_id or dob_exact)) or (link_sources and exact_id)
    can_match = agrees and not (dob_mismatch or id_mismatch or (loose_id and not exact_id))
    return MatchCandidate(key=key, score=round(score, 2), reasons=reasons), can_match


def match_student(
    identity: StudentIdentity,
    roster: list[RosterRow],
    confirmed_links: list[IdentityLink] | None = None,
    *,
    identity_key: str | None = None,
) -> MatchResult:
    """Match a packet identity, using its stable key to resolve counselor links when supplied."""
    roster_keys = {row.key for row in roster}
    confirmed = set()
    for link in confirmed_links or []:
        if identity_key == link.linked_key and link.student_key in roster_keys:
            confirmed.add(link.student_key)
        elif identity_key == link.student_key and link.linked_key in roster_keys:
            confirmed.add(link.linked_key)
    candidates = ((row.key, normalize_identity(StudentIdentity.model_validate(row.values))) for row in roster)
    return _match(normalize_identity(identity), candidates, confirmed, link_sources=False)


def _match(
    identity: StudentIdentity,
    roster: Iterable[tuple[str, StudentIdentity]],
    confirmed: set[str],
    *,
    link_sources: bool,
) -> MatchResult:
    """Rank one candidate per roster key and require corroboration for an automatic match."""
    if confirmed:
        candidates = [
            MatchCandidate(key=key, score=100, reasons=["confirmed_identity_link"])
            for key in sorted(confirmed)
        ]
        if len(candidates) == 1:
            return MatchResult(status="matched", candidates=candidates, matched_key=candidates[0].key)
        return MatchResult(status="ambiguous", candidates=candidates)

    best: dict[str, tuple[MatchCandidate, bool]] = {}
    for key, other in roster:
        result = _score(identity, key, other, link_sources=link_sources)
        if result is None:
            continue
        old = best.get(key)
        if old is None or (result[0].score, result[0].reasons) > (old[0].score, old[0].reasons):
            best[key] = result
    ranked = sorted(best.values(), key=lambda result: (-result[0].score, result[0].key))
    candidates = [candidate for candidate, _ in ranked]
    if not ranked:
        return MatchResult(status="none", candidates=[])
    top, can_match = ranked[0]
    if len(ranked) > 1 and top.score - ranked[1][0].score <= 8:
        can_match = False
    if can_match:
        return MatchResult(status="matched", candidates=candidates, matched_key=top.key)
    return MatchResult(status="ambiguous", candidates=candidates)


def _id_keys(identity: StudentIdentity) -> Iterable[tuple[str, str]]:
    for field in _ID_FIELDS:
        if value := getattr(identity, field):
            yield field, value
    if identity.student_id and identity.student_id.isdecimal():
        yield "loose_student_id", identity.student_id.lstrip("0")


class _RosterCandidateIndex:
    def __init__(self, rows: list[RosterRow]) -> None:
        self.rows = [(row.key, normalize_identity(StudentIdentity.model_validate(row.values))) for row in rows]
        self.by_id: dict[tuple[str, str], set[int]] = defaultdict(set)
        self.by_surname: dict[str, set[int]] = defaultdict(set)
        self.surnames_by_char: dict[str, list[tuple[str, int]]] = defaultdict(list)
        self.plausible_surnames: dict[str, set[int]] = {}
        for index, (_, identity) in enumerate(self.rows):
            for key in _id_keys(identity):
                self.by_id[key].add(index)
            if identity.first_name and identity.last_name:
                self.by_surname[identity.last_name].add(index)
        for surname in self.by_surname:
            for char, count in Counter(surname).items():
                self.surnames_by_char[char].append((surname, count))

    def candidates(self, identity: StudentIdentity) -> Iterable[tuple[str, StudentIdentity]]:
        # DOB affects ranking and corroboration, but cannot qualify a candidate on its own.
        indices: set[int] = set()
        for key in _id_keys(identity):
            indices.update(self.by_id.get(key, ()))
        if identity.first_name and identity.last_name:
            indices.update(self._surname_candidates(identity.last_name))
        # Keep roster order for ties between rows with the same key, score and reasons.
        return (self.rows[index] for index in sorted(indices))

    def _surname_candidates(self, name: str) -> set[int]:
        if name not in self.plausible_surnames:
            shared: dict[str, int] = defaultdict(int)
            for char, count in Counter(name).items():
                for surname, other_count in self.surnames_by_char.get(char, ()):
                    shared[surname] += min(count, other_count)
            # SequenceMatcher can pair at most the shared character count. Keep every
            # surname whose upper bound, 2 * shared / total length, can reach the threshold.
            self.plausible_surnames[name] = {
                index for surname, count in shared.items()
                if 2 * count >= _MIN_NAME_SIMILARITY * (len(name) + len(surname))
                for index in self.by_surname[surname]
            }
        return self.plausible_surnames[name]


def link_roster_sources(
    primary_rows: list[RosterRow],
    secondary_rows: list[RosterRow],
    confirmed_links: list[IdentityLink] | None = None,
) -> dict:
    groups = {"auto_linked": [], "ambiguous": [], "unmatched": []}
    statuses = {"matched": "auto_linked", "ambiguous": "ambiguous", "none": "unmatched"}
    candidates = _RosterCandidateIndex(primary_rows)
    roster_keys = {row.key for row in primary_rows}
    linked_keys: dict[str, set[str]] = defaultdict(set)
    for link in confirmed_links or []:
        if link.student_key in roster_keys:
            linked_keys[link.linked_key].add(link.student_key)
        if link.linked_key in roster_keys:
            linked_keys[link.student_key].add(link.linked_key)
    for row in secondary_rows:
        identity = normalize_identity(StudentIdentity.model_validate(row.values))
        confirmed = linked_keys.get(row.key, set())
        result = _match(
            identity, () if confirmed else candidates.candidates(identity), confirmed, link_sources=True,
        )
        status = statuses[result.status]
        reasons = result.candidates[0].reasons.copy() if result.candidates else []
        if status == "ambiguous" and "first name exact" in reasons and "last name exact" in reasons:
            if not any(reason.endswith(" exact") and reason.split()[0] in {
                "student_id", "local_student_id", "student_number", "act_id", "dob"
            } for reason in reasons):
                reasons.append("name-only match requires counselor confirmation")
        groups[status].append({
            "secondary_key": row.key,
            "primary_key": result.matched_key,
            "candidates": [candidate.model_dump() for candidate in result.candidates],
            "reasons": reasons,
            "status": status,
        })
    return groups


def match_issues(result: MatchResult, case_id: str) -> list[Issue]:
    if result.status == "matched":
        return []
    message = "No plausible roster candidate" if result.status == "none" else "Roster match requires review"
    return [Issue(kind="ambiguous_match", severity="blocking", message=f"{message} for case {case_id}.")]
