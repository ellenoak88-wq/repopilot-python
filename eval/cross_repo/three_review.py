"""Create anonymous three-way packets, validate sources and aggregate frozen ratings offline."""
import argparse
from collections import Counter
from itertools import combinations, permutations
import json
from pathlib import Path
from random import SystemRandom
from statistics import median

from eval.cross_repo.bench import load, snapshot
from eval.cross_repo.three_arm import digest


def read(path):
    return json.loads(path.read_bytes())


def write(path, obj):
    """Keep first assignments and independent scorecards intact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf8") as out:
        json.dump(obj, out, indent=2, ensure_ascii=False)


def assign(questions):
    """Balance anonymous positions to within one appearance per arm across 25 questions."""
    random = SystemRandom()
    orders = ["".join(p) for p in permutations("ABC")]
    allocation = orders * 4 + [random.choice(orders)]
    random.shuffle(allocation)
    return dict(zip((q["id"] for q in questions), allocation, strict=True))


def checked(q, rows, corpus):
    """Require identical corpora, paired writer inputs and exact source ranges across all arms."""
    for key in ("sha", "corpus", "revision", "model", "effort", "question", "id", "parent", "repo"):
        if len({r[key] for r in rows.values()}) != 1:
            raise ValueError((q["id"], key))
    a, b = rows["A"], rows["B"]
    if a["historyHash"] != b["historyHash"] or a.get("writerHash") != b.get("writerHash"):
        raise ValueError("Unmatched writer inputs")
    if a.get("submitted") != b.get("submitted") or b.get("extras"):
        raise ValueError("Unmatched submitted sources")
    for arm, r in rows.items():
        if r["arm"] != arm or any(r[k] != v for k, v in q.items()) or r.get("unknown"):
            raise ValueError((q["id"], arm))
        for s in r["sources"] + r.get("submitted", []) + r.get("extras", []):
            lines = corpus[s["path"]].split("\n")
            lo, hi = s["start"], s["end"]
            if not 1 <= lo <= hi <= len(lines) or s["text"] != "\n".join(lines[lo-1:hi]):
                raise ValueError((arm, q["id"], s["id"], s["path"], lo, hi))


def blind(root, folder):
    """Emit a packet once all three runs of a question exist, with actual history and no usage."""
    org = folder / "organizer"
    qs, versions = load("questions.json"), load("repositories.json")
    if not (org / "key.json").exists():
        write(org / "key.json", assign(qs))
    key = read(org / "key.json")
    repos = {}
    for q in qs:
        cid, repo = q["id"], q["repo"]
        out = folder / "review" / (cid+".json")
        if not all((org / a / (cid+".json")).exists() for a in "ABC"):
            continue
        if repo not in repos:
            texts = snapshot(root, repo, versions[repo])
            repos[repo] = texts, digest([dict(path=p, content=texts[p]) for p in sorted(texts)])
        corpus, fingerprint = repos[repo]
        rows = {a: read(org / a / (cid+".json")) for a in "ABC"}
        checked(q, rows, corpus)
        if rows["A"]["corpus"] != fingerprint or rows["A"]["sha"] != versions[repo]["sha"]:
            raise ValueError("Corpus drift")
        answers = []
        for arm in key[cid]:
            r = rows[arm]
            parent = None
            if q["parent"]:
                prev = read(org / r["history"] / (q["parent"]+".json"))
                parent = dict(question=prev["question"], answer=prev["answer"])
            answers.append(dict(parent=parent, answer=r["answer"], sources=r["sources"]))
        packet = dict(q, answers=answers)
        if not out.exists():
            write(out, packet)
        elif packet != read(out):
            raise ValueError("Packet changed after blinding")
    print(len(list((folder / "review").glob("*.json"))), "of 25 questions packaged")


def counts(marks):
    """Separate central facts from evidence quality and keep non-deliveries in the denominator."""
    n = len(marks)
    totals = Counter()
    for mark in marks:
        if len(mark) != 5 or not set(mark) <= set("012"):
            raise ValueError(mark)
        fact, coverage, logic, clarity, support = map(int, mark)
        content = fact == coverage == 2 and min(logic, clarity) >= 1
        totals.update(content=int(content), supported=int(content and support == 2),
                      points=sum(map(int, mark)), fact=fact, coverage=coverage, logic=logic,
                      clarity=clarity, support=support)
    return dict(n=n, **totals)


def aggregate(folder):
    """Unblind five-axis grades after review. Count ties and shared usage explicitly."""
    org = folder / "organizer"
    grades = read(folder / "grades.json")
    key = read(org / "key.json")
    qs = load("questions.json")
    ids = [q["id"] for q in qs]
    if set(ids) != set(grades):
        raise ValueError("Expected all 25 questions")
    marks = {i: dict(zip(key[i], grades[i]["marks"], strict=True)) for i in ids}
    rows = {i: {a: read(org / a / (i+".json")) for a in "ABC"} for i in ids}
    for i in ids:
        for a in "ABC":
            if rows[i][a]["status"] != "ok" and marks[i][a] != "00000":
                raise ValueError("Missing turn cannot be graded as a success")
    common = [i for i in ids if all(r["status"] == "ok" for r in rows[i].values())]
    groups = {"首跑": ids, "共同完成": common,
              "补充定义": [i for i in ids if rows[i]["A"].get("extras")]}
    for q in qs:
        groups.setdefault(q["type"], []).append(q["id"])
    results = {}
    for group, subset in groups.items():
        results[group] = {a: counts([marks[i][a] for i in subset]) for a in "ABC"}
        for x, y in combinations("ABC", 2):
            def winner(i):
                values = [sum(map(int, marks[i][a])) for a in (x, y)]
                return "tie" if values[0] == values[1] else (x if values[0] > values[1] else y)
            results[group][x+y] = dict(Counter(winner(i) for i in subset))
    for a in "ABC":
        turns = [r[a] for r in rows.values()]
        success = [rows[i][a] for i in common]
        results[a] = dict(status=dict(Counter(r["status"] for r in turns)),
                          sources=sum(len(r["sources"]) for r in turns),
                          medianSeconds=median([r["seconds"] for r in success]) if success else None,
                          usage={k: sum(r["usage"][k] for r in success)
                                 for k in ("requests", "reportedRounds", "input", "output", "cachedInput")})
    results["marks"] = marks
    write(org / "summary.json", results)


def main():
    """Generate reviewer packets incrementally or score the complete blind review."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--root", type=Path, help="Git snapshot root for blinding. Omit to score.")
    args = parser.parse_args()
    if args.root:
        blind(args.root, args.folder)
    else:
        aggregate(args.folder)


if __name__ == "__main__":
    main()
