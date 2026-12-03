"""Compare two packet rule configurations locally against the same case values."""

import argparse
import json
from pathlib import Path

from pydantic import TypeAdapter

from dualpath import rules
from dualpath.domain import FieldValue


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("current", type=Path, help="Current rules YAML")
    parser.add_argument("proposed", type=Path, help="Proposed rules YAML")
    parser.add_argument("values", nargs="+", type=Path, help="Local JSON files mapping field paths to FieldValue objects")
    args = parser.parse_args()
    current, proposed = map(rules.load_ruleset, (args.current, args.proposed))
    values_type = TypeAdapter(dict[str, FieldValue])
    report = {
        "current": rules.ruleset_label(current),
        "proposed": rules.ruleset_label(proposed),
        "current_version": current.version,
        "proposed_version": proposed.version,
        "same_version": current.version == proposed.version,
        "required_documents_added": sorted(set(proposed.required_documents) - set(current.required_documents)),
        "required_documents_removed": sorted(set(current.required_documents) - set(proposed.required_documents)),
        "cases": [],
    }
    for sample in args.values:
        values = values_type.validate_json(sample.read_bytes())
        old = {result.rule_id: result for result in rules.evaluate(current, values)}
        new = {result.rule_id: result for result in rules.evaluate(proposed, values)}
        changes = [
            {"rule": key, "before": old[key].outcome if key in old else None,
             "after": new[key].outcome if key in new else None}
            for key in sorted(old.keys() | new.keys())
            if (old[key].outcome if key in old else None) != (new[key].outcome if key in new else None)
        ]
        report["cases"].append({"sample": sample.name, "outcome_changes": changes})
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
