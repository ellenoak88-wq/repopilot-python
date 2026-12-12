"""Aggregate paired runs offline, checking citations against the original public files."""
import argparse
import json
from pathlib import Path
from statistics import median

from eval.chat_metrics import covered_groups
from eval.direct_pair import REVISION, load_inputs


ARMS = ("baseline", "direct")


def compare(folder: Path, files: dict, groups: dict) -> dict:
    """Count failures as misses but compare cost and latency on jointly completed turns only."""
    runs = {a: {p.stem: json.loads(p.read_bytes()) for p in sorted((folder / a).glob("*.json"))}
            for a in ARMS}
    keys = runs["baseline"].keys()
    if not keys or keys != runs["direct"].keys():
        raise ValueError("Missing paired results")
    for key in keys:
        left, right = (runs[a][key] for a in ARMS)
        for field in ("id", "question", "model", "effort", "revision", "corpus", "sha", "dataset", "required"):
            if left[field] != right[field]:
                raise ValueError(f"{key} mismatched {field}")
        if left["revision"] != REVISION or left["id"] != key or left["required"] != len(groups[key]):
            raise ValueError(f"{key} unexpected evaluation version")
    common = [k for k in keys if all(runs[a][k]["status"] == "ok" for a in ARMS)]
    result: dict = dict(turns=len(keys), common=common, arms={})
    for arm in ARMS:
        data = runs[arm]
        for key, row in data.items():
            if row["arm"] != arm:
                raise ValueError(f"{key} wrong arm")
            if row["status"] != "ok":
                continue
            corpus = files["helm" if key.startswith("helm-") else "loopforge"]
            for source in row["sources"]:
                lines = corpus[source["path"]].split("\n")
                start, end = source["start"], source["end"]
                if not 1 <= start <= end <= len(lines) or "\n".join(lines[start - 1:end]) != source["text"]:
                    raise ValueError(f"{arm} {key} invalid source {source['id']}")
            if row["unknown"] or set(row["covered"]) != covered_groups(groups[key], row["sources"]):
                raise ValueError(f"{arm} {key} inconsistent citations")
        paired = [data[k] for k in common]
        usage = {k: sum(r["usage"][k] for r in paired)
                 for k in ("input", "output", "requests", "reportedRounds", "cachedInput")}
        result["arms"][arm] = dict(
            completed=sum(r["status"] == "ok" for r in data.values()),
            failed=[k for k in keys if data[k]["status"] != "ok"],
            required=sum(len(groups[k]) for k in keys),
            covered=sum(len(r.get("covered", [])) for r in data.values()),
            completeQuestions=sum(r["required"] > 0 and len(r.get("covered", [])) == r["required"]
                                  for r in data.values()),
            answerable=sum(bool(groups[k]) for k in keys),
            sources=sum(len(r.get("sources", [])) for r in data.values()),
            paired=dict(required=sum(r["required"] for r in paired),
                        available=sum(len(r["read"]) for r in paired),
                        covered=sum(len(r["covered"]) for r in paired),
                        corrections=sum(r["corrections"] for r in paired),
                        medianSeconds=median(r["seconds"] for r in paired) if paired else None,
                        reportedTokens=usage["input"] + usage["output"], **usage))
    return result


def main():
    """Recompute metrics for one complete or deliberately selected subset of matched turns."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    cli.add_argument("--database", type=Path, default=Path("data/dynamic-pair-snapshot.db"))
    cli.add_argument("--helm", type=Path, default=Path("data/benchmarks/dsh-helm-471001c/corpus.json"))
    args = cli.parse_args()
    _, files, cases, _, _, helm = load_inputs(args.database, args.helm)
    groups = {c["id"]: c.get("evidence_groups", []) for c in cases}
    groups.update({"helm-1": [], "helm-2": []})
    corpora = {name: {f["path"]: f["content"] for f in content}
               for name, content in (("loopforge", files), ("helm", helm))}
    summary = compare(args.folder, corpora, groups)
    output = args.folder / "comparison.json"
    output.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf8")
    print(output, summary["turns"], summary["arms"])


if __name__ == "__main__":
    main()
