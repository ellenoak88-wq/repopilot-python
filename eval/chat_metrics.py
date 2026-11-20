"""Score evidence that the chat model could actually read and cite."""
from typing import TypedDict

import hashlib
import re


def covered_groups(groups, sources):
    lines = {}
    for source in sources:
        for n, text in enumerate(source["text"].split("\n"), source["start"]):
            if n > source["end"]:
                break
            key = (source["path"], n)
            if key not in lines or len(text) > len(lines[key]):
                lines[key] = text  # Overlaps may contain a longer copy of a clipped last line.
    def matches(ref):
        try:
            text = "\n".join(lines[ref["path"], n] for n in range(ref["start"], ref["end"] + 1))
        except KeyError:
            return False
        return hashlib.sha256(text.encode()).hexdigest() == ref["sha256"]

    return {i for i, group in enumerate(groups) if any(matches(ref) for ref in group["any_of"])}


def score_turn(row, groups):
    initial_ids = set(row["initialIds"])
    cited_ids = set(re.findall(r"\[(S\d+)\]", row["answer"]))
    sources = row["sources"]
    initial = covered_groups(groups, [s for s in sources if s["id"] in initial_ids])
    available = covered_groups(groups, sources)
    cited = covered_groups(groups, [s for s in sources if s["id"] in cited_ids])
    calls = sum(a["label"] in ("补充检索", "阅读文件") for a in row["actions"])
    return dict(required=len(groups), initial=sorted(initial), available=sorted(available), cited=sorted(cited),
                missingInitially=len(groups) - len(initial), gained=len(available - initial),
                newlyCited=len(cited - initial), evidenceCalls=calls,
                searchCalls=sum(a["label"] == "补充检索" for a in row["actions"]))


class Ratio(TypedDict):
    numerator: int
    denominator: int
    value: float | None


class ChatMetrics(TypedDict):
    turns: int
    evidenceFetchWhenMissing: Ratio
    evidenceFetchWhenSufficient: Ratio
    missingGroupsRecovered: Ratio
    recoveredGroupsCited: Ratio
    citedGoldCoverage: Ratio
    completeCitedTurns: Ratio
    searchesPerTurn: Ratio
    evidenceCallsPerTurn: Ratio


def ratio(n: int, d: int) -> Ratio:
    return Ratio(numerator=n, denominator=d, value=n / d if d else None)


def summarize(rows) -> ChatMetrics:
    need = [r for r in rows if r["missingInitially"]]
    enough = [r for r in rows if not r["missingInitially"]]
    return ChatMetrics(
        turns=len(rows),
        evidenceFetchWhenMissing=ratio(sum(r["evidenceCalls"] > 0 for r in need), len(need)),
        evidenceFetchWhenSufficient=ratio(sum(r["evidenceCalls"] > 0 for r in enough), len(enough)),
        missingGroupsRecovered=ratio(sum(r["gained"] for r in rows), sum(r["missingInitially"] for r in rows)),
        recoveredGroupsCited=ratio(sum(r["newlyCited"] for r in rows), sum(r["gained"] for r in rows)),
        citedGoldCoverage=ratio(sum(len(r["cited"]) for r in rows), sum(r["required"] for r in rows)),
        completeCitedTurns=ratio(sum(len(r["cited"]) == r["required"] for r in rows), len(rows)),
        searchesPerTurn=ratio(sum(r["searchCalls"] for r in rows), len(rows)),
        evidenceCallsPerTurn=ratio(sum(r["evidenceCalls"] for r in rows), len(rows)),
    )
