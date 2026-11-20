"""Locate second-search evidence losses in the recorded LoopForge development runs."""

import hashlib
import json
from pathlib import Path

from eval.gap_search import ids, merge
from eval.run_loopforge import covers_reference, read_dataset, write_report
from repopilot.hybrid import chunk_key


def covered(groups, chunks):
    return {
        i
        for i, group in enumerate(groups, 1)
        if any(covers_reference(chunks, ref) for ref in group["any_of"])
    }


def stages(groups, before, extra, chosen, final):
    """Attribute new evidence only to explicitly chosen candidates present in the final five."""
    original = covered(groups, before)
    available = covered(groups, before + extra) - original
    final_keys = set(map(chunk_key, final))
    selected = [extra[i - 1] for i in ids(chosen, len(extra), 2)]
    promoted = [c for c in selected if chunk_key(c) in final_keys]
    retained_base_keys = set(map(chunk_key, before)) & final_keys
    retained_base = [c for c in final if chunk_key(c) in retained_base_keys]
    final_groups = covered(groups, final)
    return {
        "missingBefore": sorted(set(range(1, len(groups) + 1)) - original),
        "availableFromEight": sorted(available),
        "eightAlone": sorted(covered(groups, extra) - original),
        "modelSelected": sorted(covered(groups, before + selected) - original),
        "selectedIntoFive": sorted(
            covered(groups, retained_base + promoted) - original
        ),
        "finalNew": sorted(final_groups - original),
        "lostFromFive": sorted(original - final_groups),
    }


def summarize(rows):
    result: dict[str, int | dict[str, int]] = {"searches": len(rows)}
    for field in (
        "missingBefore",
        "availableFromEight",
        "eightAlone",
        "modelSelected",
        "selectedIntoFive",
        "finalNew",
        "lostFromFive",
    ):
        result[field] = {
            "questions": sum(bool(row[field]) for row in rows),
            "groups": sum(len(row[field]) for row in rows),
        }
    return result


def run(folder=Path("data/evaluations")):
    snapshot, dataset, digest = read_dataset()
    cases = {c["id"]: c for c in dataset if c["split"] == "dev" and c["answerable"]}
    reports = {}
    hashes = {}
    for name in ("agentic-search", "gap-search", "gap-fixes"):
        raw = (folder / f"loopforge-dev-{name}.json").read_bytes()
        report = json.loads(raw)
        if report["snapshot"] != snapshot or report["datasetSha256"] != digest:
            raise ValueError(f"Snapshot or dataset mismatch: {name}")
        reports[name] = report
        hashes[name] = hashlib.sha256(raw).hexdigest()
    first, gap, fixes = reports.values()
    if (
        first["split"] != "dev"
        or fixes["split"] != "dev"
        or gap["baselineSha256"] != hashes["agentic-search"]
        or fixes["baselineSha256"] != hashes["gap-search"]
        or len({r["model"] for r in reports.values()}) != 1
    ):
        raise ValueError("Input reports do not belong to the same development run")

    def indexed(rows):
        by_id = {r["id"]: r for r in rows}
        if len(rows) != len(by_id) or by_id.keys() != cases.keys():
            raise ValueError("Development case IDs do not match")
        return by_id

    baseline = indexed(first["results"]["agentic"]["cases"])
    plans = indexed(gap["observations"])
    traces = indexed(fixes["observations"])
    results = {}
    for arm in ("control", "soft"):
        final_rows = indexed(fixes["results"][arm]["cases"])
        rows = []
        for cid, case in cases.items():
            base = baseline[cid]["results_at_50"]
            trace = traces[cid]["arms"][arm]
            plan = plans[cid]
            if trace["guardOverrodeStop"] or trace["query"] != plan["query"]:
                raise ValueError(f"Unexpected search plan for {arm}/{cid}")
            extra, chosen = trace["extra"], trace["chosen"]
            if len(extra) > 8 or len(set(map(chunk_key, extra))) != len(extra):
                raise ValueError(f"Invalid recorded candidate pool for {arm}/{cid}")
            final = final_rows[cid]["results_at_50"]
            if merge(base, extra, plan["keep"], ids(chosen, len(extra), 2)) != final:
                raise ValueError(f"Cannot reproduce final ranks for {arm}/{cid}")
            if trace["query"]:
                rows.append(
                    dict(
                        id=cid,
                        returned=len(extra),
                        chosen=chosen,
                        **stages(
                            case["evidence_groups"], base[:5], extra, chosen, final[:5]
                        ),
                    )
                )
        results[arm] = {"summary": summarize(rows), "cases": rows}
    report = dict(
        split="dev",
        model=first["model"],
        snapshot=snapshot,
        datasetSha256=digest,
        inputSha256=hashes,
        answerable=len(cases),
        results=results,
    )
    write_report(folder / "loopforge-dev-gap-funnel.json", report)
    for arm, data in results.items():
        print(arm, json.dumps(data["summary"]))


if __name__ == "__main__":
    run()
