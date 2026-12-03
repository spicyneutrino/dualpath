"""Measure local labelled extraction on a fixed, family-balanced sample of synthetic dev variants."""

import json
import re
from collections import Counter, defaultdict
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory

from dualpath import runtime
from dualpath.documents import load
from dualpath.evaluate import align, judge
from dualpath.extractors.adapters import get_extractor
from dualpath.extractors.labelled import FIELD_ALIASES, SCORE_ALIASES
from dualpath.schema import DocumentRecord, RecordSpec


PROFILES = {"digital": "native-labelled", "clean_scan": "tesseract-labelled", "typical_scan": "tesseract-labelled"}
PER_PROFILE = 12
DATASET = runtime.ROOT / "data/synthetic/v1"


def sample(dev: list[dict], profile: str) -> list[dict]:
    families = defaultdict(list)
    for variant in sorted(dev, key=lambda v: v["variant_id"]):
        if variant["profile"] == profile:
            families[variant["family"]].append(variant)
    ordered = [variant for group in zip_longest(*(families[key] for key in sorted(families)))
               for variant in group if variant is not None]
    if len(ordered) < PER_PROFILE:
        raise ValueError(f"Need at least {PER_PROFILE} dev documents for {profile}")
    return ordered[:PER_PROFILE]


def supported_paths() -> dict[str, Counter]:
    keys = [f"fields.{path}" for path in FIELD_ALIASES]
    for test, scores in SCORE_ALIASES.items():
        keys.extend(f"tests[{test}].scores.{key}" for key in scores)
    return {key: Counter() for key in keys}


def measure(entries: list[dict], method: str, spec: RecordSpec) -> dict[str, Counter]:
    counts = supported_paths()
    extractor = get_extractor(method)
    for v in entries:
        folder = DATASET / "variants" / v["variant_id"]
        source = load(folder / v["path"])
        result = extractor.extract(source, [page.number for page in source.pages], v["family"], spec)
        if error := result.notes.get("error"):
            raise RuntimeError(f"{v['variant_id']}: {error}")
        if result.notes.get("no_text_layer"):
            raise RuntimeError(f"{v['variant_id']}: no text layer")
        expected = DocumentRecord.model_validate_json((folder / "ground_truth.json").read_text())
        for pair in align(expected, result.record).pairs:
            key = re.sub(r"@[^\]]+(?=\])", "", pair.path.removeprefix("extra::"))
            if key not in counts:
                continue
            row = judge(pair, spec)
            # The scorer compares the primary reading against any accepted ground-truth value.
            found = row["_has_value"]
            correct = bool(row["normalized_correct"])
            counts[key].update(expected=row["gt_status"] == "present", found=found, correct=correct,
                               wrong_confident=found and not correct and not row["pred_unresolved"])
    return counts


def ratio(numerator, denominator):
    return f"{numerator}/{denominator} ({numerator / denominator:.1%})" if denominator else "n/a (0)"


def summarize(label: str, count: Counter):
    correct, found = count["correct"], count["found"]
    print(f"{label:43} {ratio(correct, count['expected']):19} {ratio(correct, found):19} "
          f"{ratio(count['wrong_confident'], found - correct)}")


def main():
    spec = RecordSpec.load(runtime.ROOT / "schemas/synthetic_packet.yaml")
    dev = [v for v in json.loads((DATASET / "dataset.json").read_text())["variants"] if v["split"] == "dev"]
    overall = supported_paths()
    print("Split: dev. Primary values, normalized match to observable ground truth.")
    print(f"{'Field or profile':43} {'Recall':19} {'Precision':19} Wrong confident / wrong")
    with TemporaryDirectory(prefix="dualpath-labelled-") as temp:
        runtime.CACHE_DIR = Path(temp) / "cache"
        runtime.RESULTS_DIR = Path(temp) / "results"
        runtime.LEDGER = Path(temp) / "ledger.jsonl"
        for profile, method in PROFILES.items():
            entries = sample(dev, profile)
            counts = measure(entries, method, spec)
            for path, count in counts.items():
                overall[path].update(count)
            pages = sum(variant["n_pages"] for variant in entries)
            summarize(f"{profile} ({len(entries)} docs, {pages} pages)", sum(counts.values(), Counter()))
    for path, count in overall.items():
        summarize(path, count)
    total = sum(overall.values(), Counter())
    summarize("Overall", total)
    print(f"Wrong confident / all predictions: {ratio(total['wrong_confident'], total['found'])}")


if __name__ == "__main__":
    main()
