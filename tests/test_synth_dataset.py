"""Dataset builder: split isolation, held-out layouts, determinism, observable truth, packets, configs."""

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from dualpath.documents import load
from dualpath.schema import DocumentRecord, Reading
from dualpath.synth.dataset import HOLDOUT, Plan, generate, merge_packet, plan_jobs
from dualpath.synth.render import GroundTruth

TINY = dict(students=9, dev=2, eval_familiar=1, eval_unseen=2, paired=1, stress=1, workers=2, contact_sheets=1,
            paired_profiles=("digital", "typical_scan"))


def test_splits_isolate_students_documents_and_layouts():
    plan = Plan()  # the default 100-student plan; planning is cheap
    splits, docs, packets = plan_jobs(plan)
    seen = {}
    for name, ids in splits.items():
        for i in ids:
            assert i not in seen, f"student {i} in {seen.get(i)} and {name}"
            seen[i] = name
    by_doc = {}
    for d in docs:
        assert d["doc_id"] not in by_doc
        by_doc[d["doc_id"]] = d["split"]
        assert (d["template"] in HOLDOUT) == (d["split"] == "eval_unseen" and d["layout"] == "unseen")
        if d["split"] != "eval_unseen":
            assert d["template"] not in HOLDOUT
    for p in packets:  # every variant of a packet belongs to the packet's split
        assert {by_doc[v.rsplit(".", 1)[0]] for v in p["variants"]} == {p["split"]}
    unseen = [d for d in docs if d["split"] == "eval_unseen"]
    assert sum(d["template"] in HOLDOUT for d in unseen) / len(unseen) > 0.6  # only Accuplacer has no held-out layout
    assert {len(splits[k]) for k in ("dev",)} == {30} and len(splits["eval_familiar"]) + len(splits["eval_unseen"]) == 30
    assert sum(p["split"] == "paired" for p in packets) == 20 * 5 and sum(p["split"] == "stress" for p in packets) == 10
    assert plan_jobs(Plan()) == (splits, docs, packets)


def test_observable_truth_tracks_visibility():
    gt = GroundTruth()
    for i, path in enumerate(("student.first_name", "student.last_name", "student.city", "student.zip")):
        gt.set(("field", path), f"v{i}", 1, (0, 0, 10, 10))
    obs = gt.observable([{"visible": 1.0, "cause": "none"}, {"visible": 0.7, "cause": "stamp"},
                         {"visible": 0.1, "cause": "redaction"}, {"visible": 0.2, "cause": "crop"}])
    f = obs.fields
    assert f["student.first_name"].value == "v0" and not f["student.first_name"].needs_review
    assert f["student.last_name"].value == "v1" and f["student.last_name"].needs_review
    assert f["student.city"].status == "redacted" and f["student.city"].value is None
    assert f["student.zip"].status == "illegible" and f["student.zip"].needs_review
    assert gt.record.fields["student.city"].value == "v2"  # source truth is untouched
    ti = gt.new_term("2025-2026")
    ci = gt.new_course(ti)
    gt.set(("course", ti, ci, "name"), "Pottery I", 1, (0, 0, 10, 10))
    vis = [{"visible": 1.0, "cause": "none"}] * 4 + [{"visible": 0.0, "cause": "obstruction"}]
    name = gt.observable(vis).terms[ti].courses[ci].name
    assert name.value == "Pottery I" and name.needs_review  # row key survives, excluded from strict scoring


def test_packet_merge_keeps_priority_value_and_flags_conflict():
    transcript = DocumentRecord(fields={"student.first_name": Reading(value="Alexander", page=3),
                                        "student.date_of_birth": Reading(value="01/02/2010", page=3)})
    application = DocumentRecord(fields={"student.first_name": Reading(value="Alex", page=1),
                                         "student.date_of_birth": Reading(status="redacted", page=1),
                                         "application.term_requested": Reading(status="blank", page=1)})
    merged, conflicts = merge_packet([transcript, application])
    assert merged.fields["student.first_name"].value == "Alexander"
    assert merged.fields["student.first_name"].alternatives == ["Alex"] and merged.fields["student.first_name"].needs_review
    assert merged.fields["student.date_of_birth"].value == "01/02/2010"  # present beats redacted
    assert merged.fields["application.term_requested"].status == "blank"
    assert conflicts == ["student.first_name"]


@pytest.fixture(scope="module")
def tiny(tmp_path_factory):
    out = tmp_path_factory.mktemp("synth") / "tiny"
    return out, generate(out, Plan(**TINY))


def _digest(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and p.suffix in (".png", ".json")
            and p.name != "dataset.json"}


def test_generated_dataset_is_complete_and_loadable(tiny):
    out, m = tiny
    assert m["synthetic"] and m["counts"]["students"] == 9
    assert len(list((out / "students").glob("*.json"))) == 9
    for v in m["variants"]:
        vdir = out / "variants" / v["variant_id"]
        gt = DocumentRecord.model_validate_json((vdir / "ground_truth.json").read_text())
        src = DocumentRecord.model_validate_json((out / "documents" / v["doc_id"] / "source_truth.json").read_text())
        doc = load(vdir / v["path"], v["variant_id"])
        assert len(doc.pages) == v["n_pages"]
        assert not doc.cloud_services  # nothing is cloud-approved until the dataset is reviewed
        if v["profile"] == "digital":
            assert gt == src
        meta = json.loads((vdir / "meta.json").read_text())
        assert all(p["profile"] == v["profile"] for p in meta["pages"])
    for p in m["packets"]:
        pdir = out / "packets" / p["packet_id"]
        assert len(list((pdir / "pages").glob("*.png"))) == p["n_pages"]
        gt = DocumentRecord.model_validate_json((pdir / "ground_truth.json").read_text())
        assert all(1 <= r.page <= p["n_pages"] for r in gt.fields.values() if r.page)
    for c in m["configs"]:
        cfg = yaml.safe_load((out / c).read_text())
        for d in cfg["documents"]:
            assert Path(d["path"]).exists() and Path(d["ground_truth"]).exists() and d["tags"]["split"]
    assert (out / "rosters" / "gpa_roster.csv").read_text().count("\n") == 10
    assert (out / "rosters" / "rosters.xlsx").exists() and m["contact_sheets"]


def test_generation_is_reproducible(tiny, tmp_path):
    out, _ = tiny
    again = tmp_path / "tiny"
    generate(again, Plan(**TINY))
    assert _digest(out) == _digest(again)
    with pytest.raises(FileExistsError):
        generate(again, Plan(**TINY))


def test_oracle_ground_truth_scores_perfectly(tiny, tmp_path):
    """Each variant's and packet's own GT, scored as a prediction, must be perfect: alignment of semester blocks,
    unlabeled terms, multiple test rows and merged packets all hold."""
    from dualpath.synth.oracle import oracle_metrics
    out, m = tiny
    for c in m["configs"]:
        a = oracle_metrics(out / c, tmp_path)["all"]
        assert a["normalized_accuracy"] == 1 and a["exact_accuracy"] == 1 and a["status_accuracy"] == 1, (c, a)
        assert a["hallucination_count"] == 0 and a["course_row_recall"] in (1, None), (c, a)
        assert a["row_association_accuracy"] in (1, None) and a["test_score_accuracy"] in (1, None), (c, a)
