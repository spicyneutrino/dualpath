import pytest

from dualpath.match import (
    IdentityLink, StudentIdentity, link_roster_sources, match_issues, match_student,
    normalize_identity,
)
from dualpath.roster import RosterRow


def row(key, kind="gpa", **values):
    return RosterRow(key=key, kind=kind, source_row=2, values=values)


def test_normalizes_compound_name_date_and_id_without_removing_leading_zeros():
    actual = normalize_identity(StudentIdentity(
        full_name="D’Ávila‑Snow III, Élise M. Jr.",
        date_of_birth="02/03/2008",
        student_id=" 00-123 ",
        grade_level="11th",
        graduation_year="2027",
    ))
    assert actual == StudentIdentity(
        first_name="elise", last_name="davilasnow", date_of_birth="2008-02-03",
        student_id="00123", grade_level=11, graduation_year=2027,
    )


def test_exact_id_and_name_match_school_id_and_group_repeated_roster_keys():
    identity = StudentIdentity(first_name="Lina", last_name="De la Frost", student_id="0-123")
    roster = [
        row("s1", student_id="s1", student_number="0123", first_name="Lína P.", last_name="De-la Frost"),
        row("s1", "act", student_id="s1", first_name="Lina", last_name="De la Frost"),
    ]
    result = match_student(identity, roster)
    assert result.status == "matched"
    assert result.matched_key == "s1"
    candidate, = result.candidates
    assert "student_id exact" in candidate.reasons
    assert match_issues(result, "case-1") == []


def test_full_name_and_dob_match():
    identity = StudentIdentity(first_name="Lina", last_name="Frost", date_of_birth="02/03/2008")
    roster = [row("s1", first_name="Lina", last_name="Frost", date_of_birth="2008-02-03")]

    result = match_student(identity, roster)
    assert result.status == "matched"
    assert result.candidates[0].reasons == ["first name exact", "last name exact", "dob exact"]


def test_near_duplicate_siblings_and_name_only_require_review():
    identity = StudentIdentity(first_name="Mara", last_name="Frost")
    roster = [
        row("s2", first_name="Maria", last_name="Frost"),
        row("s1", first_name="Mara", last_name="Frost"),
    ]

    result = match_student(identity, roster)
    assert result.status == "ambiguous"
    assert [candidate.key for candidate in result.candidates] == ["s1", "s2"]
    assert match_student(identity, roster[1:]).status == "ambiguous"
    issue, = match_issues(result, "case-2")
    assert (issue.kind, issue.severity) == ("ambiguous_match", "blocking")


def test_single_exact_dob_beats_sibling_but_two_close_dob_candidates_require_review():
    identity = StudentIdentity(first_name="Mara", last_name="Frost", date_of_birth="2008-02-03")
    roster = [
        row("s1", first_name="Mara", last_name="Frost", date_of_birth="2008-02-03"),
        row("s2", first_name="Maria", last_name="Frost", date_of_birth="2009-03-02"),
    ]
    result = match_student(identity, roster)
    assert result.status == "matched"
    assert "dob mismatch" in result.candidates[1].reasons
    roster[1].values["date_of_birth"] = "2008-02-03"
    assert match_student(identity, roster).status == "ambiguous"


@pytest.mark.parametrize(("identity_data", "reason"), [
    ({"student_id": "123", "first_name": "Lniara"}, "first name fuzzy"),
    ({"student_id": "123", "first_name": "Erin"}, "first name mismatch"),
    ({"student_id": "00123", "first_name": "Liara"}, "student_id differs in leading zeros"),
    ({"student_id": "123", "first_name": "Liara", "date_of_birth": "2009-02-03"}, "dob mismatch"),
])
def test_conflicting_or_fuzzy_identity_stays_visible_for_review(identity_data, reason):
    identity = StudentIdentity(last_name="Frost", **identity_data)
    roster = [row("s1", student_id="123", first_name="Liara", last_name="Frost", date_of_birth="2008-02-03")]

    result = match_student(identity, roster)
    assert result.status == "ambiguous"
    assert result.matched_key is None
    assert any(item.startswith(reason) for item in result.candidates[0].reasons)


def test_unrelated_record_has_no_candidate_and_blocks():
    result = match_student(StudentIdentity(first_name="Juniper", last_name="Moss"), [
        row("s1", first_name="Lina", last_name="Frost"),
    ])
    assert result.status == "none"
    assert result.candidates == []
    assert match_issues(result, "case-none")[0].severity == "blocking"


def test_full_middle_name_and_distinct_act_namespace():
    identity = StudentIdentity(full_name="Frost, Lina Emily", act_id="00-123")
    assert normalize_identity(identity).middle_name == "emily"
    names = {"first_name": "Lina", "last_name": "Frost"}
    assert match_student(identity, [row("sis", student_id="00123", **names)]).status == "ambiguous"
    result = match_student(identity, [row("act", act_id="00123", **names)])
    assert result.matched_key == "act"
    assert "act_id exact" in result.candidates[0].reasons


@pytest.mark.parametrize("identifier", ["student_id", "local_student_id", "student_number", "act_id"])
def test_roster_links_by_trusted_identifier_even_without_names(identifier):
    result = link_roster_sources(
        [row("primary", **{identifier: "00-42"})],
        [row("secondary", "act", **{identifier: "0042"})],
    )
    linked, = result["auto_linked"]
    assert linked["primary_key"] == "primary"
    assert linked["secondary_key"] == "secondary"
    assert linked["reasons"] == [f"{identifier} exact"]


def test_roster_link_preview_and_confirmed_override():
    primary = [row("sis", full_name="Frost, Lina", date_of_birth="2008-02-03")]
    secondary = [
        row("name-only", "act", full_name="Lina Frost"),
        row("dob", "act", full_name="Lina Frost", date_of_birth="02/03/2008"),
        row("unknown", "act", full_name="Juniper Moss"),
    ]
    preview = link_roster_sources(primary, secondary)
    assert preview["auto_linked"][0]["secondary_key"] == "dob"
    assert preview["unmatched"][0]["secondary_key"] == "unknown"
    assert "name-only match requires counselor confirmation" in preview["ambiguous"][0]["reasons"]
    links = [IdentityLink(student_key="sis", linked_key="name-only", actor="counselor")]
    linked = link_roster_sources(primary, secondary, links)
    assert linked["auto_linked"][0]["reasons"] == ["confirmed_identity_link"]
    assert match_student(StudentIdentity(), primary, links, identity_key="name-only").matched_key == "sis"
    assert match_student(StudentIdentity(), primary, links, identity_key="other").status == "none"
