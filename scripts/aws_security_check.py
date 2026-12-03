#!/usr/bin/env python3
"""Check school isolation using disposable, fictional records in two dev tenants."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import time
from dataclasses import dataclass, field, fields
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4

DENIED = (403, 404)
PACKET = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aVxkAAAAASUVORK5CYII="
)
DIGEST = hashlib.sha256(PACKET).hexdigest()
REASON = "DualPath school isolation check"
COHORT = "/cohorts/{cohort_id}"
PREVIEW = COHORT + "/imports/preview"
CONFIRM = COHORT + "/imports/{preview_id}/confirm"
STUDENTS = COHORT + "/students"
CASE = "/cases/{case_id}"
PUBLIC_ROUTES = {("GET", "/auth/config"), ("MOUNT", "")}
GATEWAY_ONLY = {"bad-signature", "changed-payload"}
OPTIONAL_SIGNED_TOKENS = {"no-school", "expired"}


@dataclass
class School:
    school_id: str
    actor: str
    name: str
    cohort: str = ""
    roster: str = ""
    uploaded: str = ""
    packet: str = ""
    preview: str = ""
    confirmed_preview: str = ""
    roster_key: str = ""
    preview_key: str = ""
    upload_key: str = ""
    filename: str = ""
    student_label: str = ""

    @classmethod
    def placeholders(cls, school: str) -> School:
        return cls(**{f.name: f"{{{school}_{f.name}}}" for f in fields(cls)})


@dataclass
class Probe:
    name: str
    method: str
    route: str
    path: str
    expected: tuple[int, ...]
    actor: str
    request: dict = field(default_factory=dict)
    present: tuple[str, ...] = ()

    def describe(self) -> dict:
        query = self.request.get("params")
        return {
            "name": self.name, "method": self.method,
            "path": self.path + ("?" + urlencode(query) if query else ""),
            "expected": list(self.expected), "principal": self.actor,
        }

    def result(self, status: int | None, body: bytes = b"", *, private: tuple[str, ...] = ()) -> dict:
        passed = (status in self.expected and all(value.encode() in body for value in self.present)
                  and not any(value.encode() in body for value in private if value))
        return {**self.describe(), "got": status, "pass": passed}


def _path(route: str, **ids: str | int) -> str:
    return route.format(**{key: quote(str(value), safe="{}") for key, value in ids.items()})


def _packet_file(filename: str) -> dict:
    return {"file": (filename, PACKET, "image/png")}


def _roster_file(filename: str, csv: bytes) -> dict:
    return {"file": (filename, csv, "text/csv")}


def _presign(filename: str) -> dict:
    return {"sha256": DIGEST, "content_type": "image/png", "filename": filename}


def school_upload_key(school_id: str) -> str:
    school_namespace = hashlib.sha256(school_id.encode()).hexdigest()
    return f"schools/{school_namespace}/sha256/{DIGEST}"


def probes(a: School, b: School) -> list[Probe]:
    out = []

    def add(name, method, route, path=None, *, expected=DENIED, actor="b", present=(), **request):
        out.append(Probe(name, method, route, path or route, expected, actor, request, present))

    def case(name, method="POST", suffix="", *, case_id=a.uploaded, **request):
        route = CASE + suffix
        add(name, method, route, _path(route, case_id=case_id, index=0, n=1), **request)

    sample_roster = _roster_file(
        "scope-probe.csv", b"Student ID,Student Name\n991234,Thistle Scopeprobe\n",
    )
    probe_packet = _packet_file("scope-probe.png")
    a_blob = {"blob_key": a.upload_key, "filename": "scope-probe.png"}
    body = {"reason": REASON}

    add("public auth configuration", "GET", "/auth/config", expected=(200,), actor="none")
    add("public review UI", "GET", "", "/", expected=(200,), actor="none")
    add("verified actor and school", "GET", "/settings", expected=(200,), present=(b.actor, b.school_id),
        headers={"X-Actor": a.actor})
    add("cohort list rejects foreign school", "GET", "/cohorts", params={"school_id": a.school_id})
    add("cohort list is scoped", "GET", "/cohorts", expected=(200,), present=(b.cohort,))
    add("cohort create rejects foreign school", "POST", "/cohorts",
        json={"school_id": a.school_id, "school_name": "Scope Probe", "academic_year": "probe"})
    add("cohort create rejects foreign ID with own school", "POST", "/cohorts",
        json={"id": a.cohort, "school_id": b.school_id, "school_name": "Scope Probe", "academic_year": "probe"})
    add("foreign cohort roster import", "POST", PREVIEW, _path(PREVIEW, cohort_id=a.cohort), files=sample_roster)
    add("foreign cohort and preview", "POST", CONFIRM,
        _path(CONFIRM, cohort_id=a.cohort, preview_id=a.preview), json={})
    add("foreign preview on own cohort", "POST", CONFIRM,
        _path(CONFIRM, cohort_id=b.cohort, preview_id=a.preview), json={})
    add("import link decision targets foreign case", "POST", CONFIRM,
        _path(CONFIRM, cohort_id=b.cohort, preview_id=b.preview),
        json={"link_decisions": [{"secondary_key": b.preview_key, "case_id": a.roster, **body}]})
    add("confirmed import replay rejects foreign link target", "POST", CONFIRM,
        _path(CONFIRM, cohort_id=b.cohort, preview_id=b.confirmed_preview),
        json={"link_decisions": [{"secondary_key": b.roster_key, "case_id": a.roster, **body}]})
    add("foreign cohort students", "GET", STUDENTS, _path(STUDENTS, cohort_id=a.cohort))
    add("own cohort students rejects foreign school", "GET", STUDENTS, _path(STUDENTS, cohort_id=b.cohort),
        params={"school_id": a.school_id})
    add("cohort students is scoped", "GET", STUDENTS, _path(STUDENTS, cohort_id=b.cohort),
        expected=(200,), present=(b.roster, b.uploaded))
    add("unmatched list rejects foreign school", "GET", "/packets/unmatched", params={"school_id": a.school_id})
    add("unmatched list rejects foreign cohort", "GET", "/packets/unmatched", params={"cohort_id": a.cohort})
    add("unmatched list is scoped", "GET", "/packets/unmatched", expected=(200,), present=(b.packet,))
    add("presign uses principal's school namespace", "POST", "/uploads/presign", expected=(200,),
        present=(school_upload_key(b.school_id),), json=_presign("scope-probe.png"))
    add("from-s3 rejects foreign upload key", "POST", "/cases/from-s3", json=a_blob)
    add("from-s3 rejects foreign cohort", "POST", "/cases/from-s3",
        json={**a_blob, "blob_key": b.upload_key, "cohort_id": a.cohort})
    add("from-s3 rejects foreign school", "POST", "/cases/from-s3",
        json={**a_blob, "blob_key": b.upload_key, "school_id": a.school_id})
    add("from-s3 rejects unscoped internal key", "POST", "/cases/from-s3",
        json={**a_blob, "blob_key": f"sha256/{DIGEST}"})
    add("direct upload rejects foreign cohort", "POST", "/cases", data={"cohort_id": a.cohort}, files=probe_packet)
    add("direct upload rejects foreign school", "POST", "/cases", data={"school_id": a.school_id}, files=probe_packet)
    add("case list rejects foreign cohort", "GET", "/cases", params={"cohort_id": a.cohort})
    add("case list rejects foreign school", "GET", "/cases", params={"school_id": a.school_id})
    add("case list is scoped", "GET", "/cases", expected=(200,), present=(b.roster, b.uploaded, b.packet))
    case("foreign case detail", "GET", headers={"X-Actor": a.actor})
    case("foreign roster-only case detail", "GET", case_id=a.roster)
    case("foreign course eligibility", "GET", "/courses")
    case("reevaluate rules on foreign case", "POST", "/rules/reevaluate", json={})
    case("foreign roster-only course eligibility", "GET", "/courses", case_id=a.roster)
    case("foreign document", "GET", "/source")
    case("foreign page image", "GET", "/pages/{n}.png")
    case("foreign page classification", "POST", "/pages/{n}/classify",
         json={"label": "transcript", "upload_sha256": DIGEST, "reason": "Scope probe"})
    case("foreign audit", "GET", "/audit")
    case("foreign summary PDF", "GET", "/summary.pdf")
    case("foreign packet PDF", "GET", "/packet.pdf")
    case("foreign packet candidates", "GET", "/candidates", case_id=a.packet)
    case("own packet candidates rejects foreign cohort", "GET", "/candidates", case_id=b.packet,
         params={"cohort_id": a.cohort})
    case("own packet candidates is scoped", "GET", "/candidates", case_id=b.packet, expected=(200,),
         present=(b.roster, b.uploaded))
    case("assign foreign packet", suffix="/assign", case_id=a.packet, json={"target_case_id": b.roster, **body})
    case("assign own packet to foreign target", suffix="/assign", case_id=b.packet,
         json={"target_case_id": a.roster, **body})
    case("attach to foreign case", suffix="/attach", case_id=a.roster, files=probe_packet)
    case("attach-s3 to foreign case", suffix="/attach-s3", case_id=a.roster,
         json={**a_blob, "blob_key": b.upload_key})
    case("attach-s3 from foreign upload key", suffix="/attach-s3", case_id=b.roster, json=a_blob)
    case("attach-s3 from unscoped internal key", suffix="/attach-s3", case_id=b.roster,
         json={**a_blob, "blob_key": f"sha256/{DIGEST}"})
    case("link identity on foreign case", suffix="/link-identity", case_id=a.roster,
         json={"linked_key": "scope-probe-id", **body})
    case("set participating on foreign case", suffix="/participating", case_id=a.roster,
         json={"participating": True, **body})
    case("participating write uses verified actor", suffix="/participating", case_id=b.roster, expected=(200,),
         present=(b.actor,), json={"participating": True, **body}, headers={"X-Actor": a.actor})
    case("record foreign course participation", suffix="/participations",
         json={"course_id": "scope-probe-course", "status": "applied", **body})
    case("correct foreign case", suffix="/corrections",
         json={"path": "fields.student.first_name", "new_raw": "Fictional", **body})
    case("resolve issue on foreign case", suffix="/issues/{index}/resolve", json={"note": REASON})
    case("approve foreign case", suffix="/approve", json={"note": REASON})
    case("reopen foreign case", suffix="/reopen", json=body)
    case("set follow-up on foreign case", suffix="/follow-up",
         json={"kind": "snooze", "due_at": "2026-12-02T00:00:00+00:00"})
    case("clear follow-up on foreign case", "DELETE", suffix="/follow-up")
    case("match foreign case", suffix="/match", json={"roster_id": a.roster_key, **body})
    case("match own case to foreign roster ID", suffix="/match", case_id=b.uploaded,
         json={"roster_id": a.roster_key, **body})
    case("update foreign case context", suffix="/context", json={"cohort_id": b.cohort, **body})
    case("move own case to foreign cohort", suffix="/context", case_id=b.roster,
         json={"cohort_id": a.cohort, **body})
    # A roster-only case is rejected by workflow even if authorization regresses, so no extraction is queued.
    case("process foreign case", suffix="/process", case_id=a.roster)

    seen = set()
    for probe in list(out):
        route = (probe.method, probe.route)
        if probe.actor != "none" and route not in seen:
            seen.add(route)
            add(f"unauthenticated {probe.method} {probe.route}", probe.method, probe.route,
                probe.path, expected=(401,), actor="none", **probe.request)
    for label, actor, expected in [
        ("signed token lacks school claim", "no-school", (403,)),
        ("signed token expired", "expired", (401,)),
        ("token signature altered", "bad-signature", (401,)),
        ("token payload altered", "changed-payload", (401,)),
    ]:
        add(label, "GET", "/settings", expected=expected, actor=actor)
    return out


def private_markers(a: School) -> tuple[str, ...]:
    return (a.actor, a.name, a.cohort, a.roster, a.uploaded, a.packet, a.preview, a.confirmed_preview, a.roster_key,
            a.upload_key, a.filename, a.student_label, json.dumps(a.school_id, ensure_ascii=False))


def seed_school(actor: str, tag: str, request, stage, *, settings=None) -> School:
    if settings is None:
        settings = request(actor, "GET", "/settings")
    school = School(settings["school_id"], settings["actor"], f"Fictional {actor.upper()} {tag}")
    school.cohort = request(actor, "POST", "/cohorts", json={
        "school_id": school.school_id, "school_name": school.name, "academic_year": f"security-check-{tag}",
    })["id"]
    school.student_label = f"Fictional-{actor.upper()}-{tag}"
    csv = (
        "Student ID,Student Name\n"
        f"{actor}-one-{tag},{school.student_label} Cypress\n"
        f"{actor}-two-{tag},{school.student_label} Aster\n"
    ).encode()
    preview = _path(PREVIEW, cohort_id=school.cohort)
    initial = request(actor, "POST", preview, files=_roster_file("invented-roster.csv", csv))
    school.confirmed_preview = initial["preview_id"]
    request(actor, "POST", _path(CONFIRM, cohort_id=school.cohort, preview_id=school.confirmed_preview),
            json={"expected_sha256": initial["source_sha256"]})
    rows = request(actor, "GET", _path(STUDENTS, cohort_id=school.cohort), expect_rows=2)
    if len(rows) != 2 or any(row["status"] != "roster_only" for row in rows):
        raise CheckError(f"Expected two roster-only students for principal {actor}")
    school.roster, school.uploaded = (row["case_id"] for row in rows)
    school.roster_key = rows[0]["roster_id"]
    pending_csv = csv.replace(f"{actor}-one-".encode(), f"{actor}-pending-".encode(), 1)
    pending = request(actor, "POST", preview, files=_roster_file("invented-pending.csv", pending_csv))
    school.preview = pending["preview_id"]
    changes = pending["new_students"] + pending["updated_students"] + pending["ambiguous_matches"]
    school.preview_key = changes[0]["secondary_key"]
    school.filename = f"invented-{actor}-{tag}.png"
    request(actor, "POST", _path(CASE + "/attach", case_id=school.uploaded), files=_packet_file(school.filename))
    school.packet = request(actor, "POST", "/cases", data={"cohort_id": school.cohort},
                            files=_packet_file(school.filename))["id"]
    signed = request(actor, "POST", "/uploads/presign", json=_presign(school.filename))
    stage(actor, signed)
    school.upload_key = signed["key"]
    return school


class CheckError(Exception):
    pass


def _read_token(path: Path) -> str:
    try:
        token = json.loads(path.read_text())["id_token"]
        if not isinstance(token, str) or any(not part for part in token.split(".")) or token.count(".") != 2:
            raise ValueError
        return token
    except (OSError, TypeError, ValueError, KeyError) as exc:
        raise CheckError("Invalid token file; expected JSON with a JWT id_token") from exc


def _negative_tokens(token: str, school_a: str) -> dict[str, str]:
    header, payload, signature = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims["custom:school_id"] = school_a
    changed = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    first = "A" if signature[0] != "A" else "B"
    return {"bad-signature": f"{header}.{payload}.{first}{signature[1:]}",
            "changed-payload": f"{header}.{changed}.{signature}"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="HTTPS URL of the DualPath dev application")
    parser.add_argument("--token-a", type=Path, required=True)
    parser.add_argument("--token-b", type=Path, required=True)
    parser.add_argument("--token-no-school", type=Path, help="Optional valid signed JWT without a school claim")
    parser.add_argument("--token-expired", type=Path, help="Optional expired, signed JWT from the same pool")
    parser.add_argument("--out", type=Path, help="JSON report (required for a live run)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.dry_run:
        print(json.dumps({
            "setup": "Each school creates a cohort, confirms a two-student roster, stages another preview, "
                     "attaches a synthetic image, uploads an unmatched packet and stages a presigned object.",
            "probes": [p.describe() for p in probes(School.placeholders("a"), School.placeholders("b"))],
        }, indent=2))
        return 0
    if args.out is None:
        parser.error("--out is required for a live run")
    url = urlsplit(args.url)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        parser.error("--url must be an HTTPS base URL without credentials, query or fragment")
    return _live_check(args)


def _live_check(args) -> int:
    import httpx

    results = []
    created = {}
    report = {"created": created, "probes": results}
    tag = uuid4().hex[:10]
    with httpx.Client(base_url=args.url.rstrip("/"), follow_redirects=False, timeout=20) as client:
        def send(actor, method, path, **options):
            headers = options.pop("headers", {})
            if actor != "none":
                headers = {**headers, "Authorization": f"Bearer {tokens[actor]}"}
            return client.request(method, path, headers=headers, **options)

        def setup(actor, method, path, expect_rows=None, **options):
            status = None
            payload = None
            passed = False
            try:
                for attempt in range(6):
                    response = send(actor, method, path, **options)
                    status = response.status_code
                    if status != 200:
                        break
                    payload = response.json()
                    passed = expect_rows is None or len(payload) == expect_rows
                    if passed or attempt == 5:
                        break
                    time.sleep(1)
            finally:
                results.append({"name": "fixture setup", "principal": actor, "method": method, "path": path,
                                "expected": [200], "got": status, "pass": passed})
            if not passed:
                raise CheckError(f"Fixture setup failed for {actor} on {method} {path}")
            if key := {"/cohorts": "cohort", "/cases": "packet", "/cases/from-s3": "from_s3_case"}.get(path):
                if method == "POST":
                    created.setdefault(actor, {})[key] = payload["id"]
            if path.endswith("/imports/preview"):
                created.setdefault(actor, {}).setdefault("previews", []).append(payload["preview_id"])
            if expect_rows is not None:
                created.setdefault(actor, {})["roster_cases"] = [row["case_id"] for row in payload]
            return payload

        def stage(actor, signed):
            target = urlsplit(signed["url"])
            if target.scheme != "https" or not target.hostname or target.username or target.password:
                raise CheckError("Expected an HTTPS presigned upload URL")
            status = None
            try:
                # These headers come from the presign response; the Cognito token is never sent to storage.
                status = client.put(signed["url"], headers=signed["headers"], content=PACKET).status_code
            finally:
                results.append({"name": "stage synthetic object", "principal": actor, "method": "PUT",
                                "path": target.path, "expected": [200], "got": status, "pass": status == 200})
            if status != 200:
                raise CheckError(f"Presigned upload failed for principal {actor}")
            created.setdefault(actor, {})["upload_key"] = signed["key"]

        try:
            tokens = {"a": _read_token(args.token_a), "b": _read_token(args.token_b)}
            for name, path in [("no-school", args.token_no_school), ("expired", args.token_expired)]:
                if path is not None:
                    tokens[name] = _read_token(path)
            identities = {actor: setup(actor, "GET", "/settings") for actor in ("a", "b")}
            if not all(identity.get("school_id") and identity.get("actor") for identity in identities.values()):
                raise CheckError("Both fixture principals need school IDs and actor names")
            if identities["a"]["school_id"] == identities["b"]["school_id"]:
                raise CheckError("Token A and token B must belong to distinct schools")
            a = seed_school("a", tag, setup, stage, settings=identities["a"])
            b = seed_school("b", tag, setup, stage, settings=identities["b"])
            for actor, school in (("a", a), ("b", b)):
                setup(actor, "POST", "/cases/from-s3",
                      json={"blob_key": school.upload_key, "filename": school.filename})
                if school.upload_key != school_upload_key(school.school_id):
                    results.append({
                        "name": "fixture presign key matches school namespace", "principal": actor,
                        "method": "POST", "path": "/uploads/presign", "expected": [200], "got": 200, "pass": False,
                    })
            tokens.update(_negative_tokens(tokens["b"], a.school_id))
            for probe in probes(a, b):
                if probe.actor in OPTIONAL_SIGNED_TOKENS and probe.actor not in tokens:
                    results.append({**probe.describe(), "got": None, "pass": None, "skip": "signed fixture JWT not supplied"})
                    continue
                try:
                    response = send(probe.actor, probe.method, probe.path, **probe.request)
                    results.append(probe.result(response.status_code, response.content, private=private_markers(a)))
                except httpx.RequestError:
                    results.append(probe.result(None))
        except CheckError as exc:
            report["error"] = str(exc)
        except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
            report["error"] = "Fixture setup failed to return the expected API response"

    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"created": created, "report": str(args.out)}))
    return int("error" in report or any(result["pass"] is False for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
