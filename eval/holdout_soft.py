"""Aggregate-only paired holdout evaluation for the frozen soft type preference."""

import asyncio
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile

import httpx
from dotenv import load_dotenv

from eval import agentic_search as p, gap_search as g
from eval.gap_fixes import ask, soft_search
from eval.compare_fusion import POOL, candidate_pools, summary
from eval.run_loopforge import copy_corpus, read_dataset, validate, score, write_report
from repopilot.embeddings import make_embedder
from repopilot.hybrid import HybridRetrieval, chunk_key
from repopilot.models import select_model
from repopilot.query_rewrite import rewrite_query
from repopilot.retrieval import search
from repopilot.store import Store


def aggregate(rows):
    out = summary(rows)
    for k in (5, 50):
        out[str(k)]["allGroupsQuestions"] = sum(
            all(r and r <= k for r in row["union_ranks_at_50"]) for row in rows
        )
    return out


def deltas(hard, soft, k):
    out = Counter(
        dict(questionsGained=0, questionsLost=0, groupsGained=0, groupsLost=0)
    )
    for a, b in zip(hard, soft, strict=True):
        assert a["id"] == b["id"]
        x = [r is not None and r <= k for r in a["union_ranks_at_50"]]
        y = [r is not None and r <= k for r in b["union_ranks_at_50"]]
        out["questionsGained"] += int(all(y) and not all(x))
        out["questionsLost"] += int(all(x) and not all(y))
        for u, v in zip(x, y, strict=True):
            out["groupsGained"] += int(v and not u)
            out["groupsLost"] += int(u and not v)
    return dict(out)


async def run():
    folder = Path("data/evaluations")
    dest = folder / "loopforge-test-soft-priority.json"
    if dest.exists():
        raise SystemExit("Holdout report already exists; use the recorded result.")
    load_dotenv(".env")
    cfg = select_model("gpt-5.4-mini")
    snap, allcases, sha = read_dataset()
    dev = json.loads((folder / "loopforge-dev-gap-fixes.json").read_bytes())
    assert (
        dev["snapshot"] == snap
        and dev["datasetSha256"] == sha
        and dev["model"] == cfg["model"]
    )
    split = [c for c in allcases if c["split"] == "test"]
    cases = [c for c in split if c["answerable"]]
    assert len(split) == 14 and len(cases) == 13
    rows = {"hard": [], "soft": []}
    counts = Counter(
        dict(
            firstSearch=0,
            gapSearch=0,
            differentPools=0,
            changedTop5=0,
            changedTop50Set=0,
            calls=0,
            inputTokens=0,
            outputTokens=0,
        )
    )
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "corpus.db")
        try:
            engine = HybridRetrieval(store, make_embedder(Path("data").resolve()))
            with closing(sqlite3.connect(Path(tmp) / "corpus.db", uri=True)) as db:
                copy_corpus(db, Path("data/repopilot.db").resolve(), snap["repo"], True)
            validate(store.db, snap, split)
            repo = store.get(snap["repo"])
            if repo is None:
                raise ValueError("Repository missing from evaluation snapshot")
            chunks = store.chunks(repo["id"])
            index = {chunk_key(c): c for c in chunks}
            if engine.status(repo, chunks, scope="full")["state"] != "ready":
                raise ValueError("Index not ready")
            async with httpx.AsyncClient(timeout=90) as client:
                for j, case in enumerate(cases, 1):
                    q = case["question"]
                    rw = rewrite_query(q)
                    lex = search(chunks, rw.lexical, POOL)
                    vec = await engine._vector_candidates(
                        repo, chunks, rw.semantic, POOL, ""
                    )
                    start = candidate_pools(lex, vec)["weighted"][:50]
                    shared = await p.trial(q, start, chunks, client, cfg)
                    counts["firstSearch"] += bool(shared["query"])
                    base = [index[chunk_key(c)] for c in shared["agent"]]
                    old = await g.trial(q, base, chunks, client, cfg)
                    usage = []
                    h = old["ranking"]
                    s = h
                    if old["query"]:
                        counts["gapSearch"] += 1
                        extra = soft_search(chunks, old["query"], old["kind"])
                        if g.coords(extra) != old["extra"]:
                            counts["differentPools"] += 1
                            pick = (
                                (
                                    await ask(
                                        client,
                                        cfg,
                                        g.PICK,
                                        q + "\nMissing fact: " + old["gap"],
                                        p.views(extra),
                                        usage,
                                    )
                                )
                                if extra
                                else {"ids": []}
                            )
                            s = g.coords(
                                g.merge(
                                    base,
                                    extra,
                                    old["keep"],
                                    g.ids(pick.get("ids"), len(extra), 2),
                                )
                            )
                    counts["calls"] += shared["modelCalls"] + old["calls"] + len(usage)
                    for k, u in [
                        ("inputTokens", "input_tokens"),
                        ("outputTokens", "output_tokens"),
                    ]:
                        counts[k] += (
                            shared[k] + old[k] + sum(i.get(u, 0) for i in usage)
                        )
                    counts["changedTop5"] += h[:5] != s[:5]
                    counts["changedTop50Set"] += set(map(chunk_key, h)) != set(
                        map(chunk_key, s)
                    )
                    for n, li in [("hard", h), ("soft", s)]:
                        assert len(li) == len(set(map(chunk_key, li))) == 50
                        rows[n].append(score(case, li))
                    print(f"{j}/{len(cases)} scored", flush=True)
        finally:
            store.close()
    report = dict(
        protocol="frozen-soft-holdout-v1",
        model=cfg["model"],
        snapshot=snap,
        datasetSha256=sha,
        split="test",
        total=len(split),
        scored=len(cases),
        excluded=len(split) - len(cases),
        primary="Top 5 allGroupsQuestions",
        strictStop=False,
        softTypeMultiplier=1.15,
        namedFileSlots=2,
        policySha256={
            n: hashlib.sha256(Path("eval", n + ".py").read_bytes()).hexdigest()
            for n in ["gap_fixes", "gap_search", "agentic_search", "compare_fusion"]
        },
        sharedCounts=dict(counts),
        results={n: aggregate(rs) for n, rs in rows.items()},
        paired={str(k): deltas(rows["hard"], rows["soft"], k) for k in (5, 50)},
    )
    write_report(dest, report)
    print(json.dumps(report, ensure_ascii=True))


if __name__ == "__main__":
    asyncio.run(run())
