"""Summarize paired run artifacts with cached input counted consistently across provider protocols."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from statistics import median


def read_rows(path):
    """Read newline-delimited objects without loading raw private model reasoning into reports."""
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def sdk_stats(row, session):
    """Select just this turn's messages from its private ledger, including any citation repairs."""
    usage = row.get("usage", {})
    n = usage.get("reportedRounds", 0)
    if not n:
        return Counter()
    events = read_rows(next((session / "home").rglob("session.v4.jsonl")))
    rows = [
        e["data"]["usage"]
        for e in events
        if e["type"] == "assistant/message" and e["data"].get("usage")
    ]
    subset = rows[-n:] if row.get("parent") else rows[:n]
    assert (
        len(subset) == n and sum(u["outputTokens"] for u in subset) == usage["output"]
    )
    return Counter(
        input=sum(
            u["inputTokens"]
            + u.get("cacheReadTokens", 0)
            + u.get("cacheWriteTokens", 0)
            for u in subset
        ),
        output=usage["output"],
        reportedRounds=n,
    )


def failed_marks(session):
    """Audit rejected markers without rewriting or rescoring the original deliverable."""
    events = read_rows(next((session / "home").rglob("session.v4.jsonl")))
    last = next(e for e in reversed(list(events)) if e["type"] == "assistant/message")
    text = "".join(
        b["text"] for b in last["data"]["message"]["content"] if b["type"] == "text"
    )
    seen = {s["id"]: s for s in read_rows(session / "reads.jsonl")}
    errors = []
    for marker in set(re.findall(r"\[S\d+[^\]\n]*\]", text)):
        match = re.fullmatch(r"\[(S\d+):(\d+)(?:-(\d+))?\]", marker)
        if not match:
            errors.append("other_format")
            continue
        ident, a, b = match.groups()
        s = seen.get(ident)
        if not s or not s["start"] <= int(a) <= int(b or a) <= s["end"]:
            errors.append("unread_range")
        elif b is None:
            errors.append("valid_single_line")
    return sorted(set(errors)) or ["missing_mark"]


def summarize(baseline, candidate, cross, loop):
    """Keep question and evidence-group denominators separate, retaining every failed case."""
    results = {}
    for suite in ("cross_repo", "loopforge"):
        sides = {}
        for arm, path in (("baseline", baseline), ("sdk", candidate)):
            rows = (
                list(read_rows(path))
                if suite == "cross_repo"
                else [
                    json.loads(p.read_text(encoding="utf-8"))
                    for p in sorted(loop.glob(arm + "-LF-*.json"))
                ]
            )
            assert len(rows) == (25 if suite == "cross_repo" else 26)
            usage = Counter()
            failures = {}
            for row in rows:
                if arm == "sdk":
                    folder = (cross if suite == "cross_repo" else loop) / (
                        row.get("parent") or row["id"]
                    )
                    usage.update(sdk_stats(row, folder))
                    if row.get("error") == "unverified_citations":
                        failures[row["id"]] = failed_marks(folder)
                else:
                    u = row.get("usage") or {}
                    usage.update(
                        {k: u.get(k, 0) for k in ("input", "output", "reportedRounds")}
                    )
            record = dict(
                questions=len(rows),
                statuses=dict(Counter(r["status"] for r in rows)),
                usage=dict(usage),
            )
            if failures:
                record["rejectedCitations"] = failures
            if suite == "loopforge":
                record.update(
                    complete=sum(len(r["covered"]) == r["required"] for r in rows),
                    groupsCovered=sum(len(r["covered"]) for r in rows),
                    groups=sum(r["required"] for r in rows),
                    medianSeconds=median(r["seconds"] for r in rows),
                )
            sides[arm] = record
        results[suite] = sides
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "candidate", "cross", "loop", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    result = summarize(args.baseline, args.candidate, args.cross, args.loop)
    args.output.write_text(
        json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
    )
