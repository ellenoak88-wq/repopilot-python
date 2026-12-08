"""Compare drop-in code search engines using frozen LoopForge follow-up decisions."""
import hashlib
from copy import deepcopy
from importlib import import_module
from importlib.metadata import version
from itertools import islice
import json
from pathlib import Path
import re
import sqlite3

import numpy as np

from eval.broad_followup import append_hits, packet, tokens
from eval.chat_metrics import covered_groups
from eval.chunk_gold_audit import inputs
from eval.evidence_packets import ROOT, fit
from eval.run_loopforge import write_report
from repopilot.chunking import chunk_file
from eval.evidence_packets import overlaps
from repopilot.hybrid import chunk_key, fuse
from repopilot.line_search import grep_lines
from repopilot.retrieval import ALIASES, search, tokenize

MODEL_REV = "e9d2a44ca6a05ac6685f3b23709ea57eb7352d5b"
MODEL = Path("data/models/potion-code-e9d2a44")
MODEL_HASH = "75cf7a6c2171b230ad19b1e7d8e0b1aee86da5a02af8e7cacedd9921d227623c"
AUDIT = ROOT / "loopforge-dev-equivalent-evidence-audit.json"
BASE = ROOT / "loopforge-dev-conditional-bm25.json"
PLANS = ROOT / "loopforge-dev-broad-followup.json"
METHODS = ("bm25", "ftsEqual", "ftsWeighted", "file20", "potion", "rrf")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def index_fields(db, chunks, files):
    # Project tokenizer already splits identifiers and individual Chinese characters.
    db.execute("CREATE VIRTUAL TABLE docs USING fts5(path, symbol, body, tokenize='unicode61 tokenchars ''_''')")
    rows = ((i, *(" ".join(tokenize(c.get(key, ""))) for key in ("path", "scope", "text")))
            for i, c in enumerate(chunks, 1))
    db.executemany("INSERT INTO docs(rowid,path,symbol,body) VALUES (?,?,?,?)", rows)

    db.execute("CREATE VIRTUAL TABLE file_index USING fts5(path, body, tokenize='unicode61 tokenchars ''_''')")
    db.executemany("INSERT INTO file_index(rowid,path,body) VALUES (?,?,?)", (
        (i, " ".join(tokenize(p)), " ".join(tokenize(body))) for i, (p, body) in enumerate(files.items(), 1)))


def field_query(query):
    expansion = " ".join(words for pattern, words in ALIASES if re.search(pattern, query))
    return " OR ".join(f'"{t}"' for t in sorted(set(tokenize(query + " " + expansion))))


def file_shortlist(db, paths, match):
    rows = db.execute("SELECT rowid FROM file_index WHERE file_index MATCH ? "
                      "ORDER BY bm25(file_index), rowid LIMIT 20", (match,))
    return [paths[i-1] for (i,) in rows]


def field_search(db, chunks, match, weights, allowed=None):
    if not match:
        return []
    rows = db.execute("SELECT rowid FROM docs WHERE docs MATCH ? "
                      "ORDER BY bm25(docs, ?, ?, ?), rowid", (match, *weights))
    matching = (chunks[i-1] for (i,) in rows if allowed is None or chunks[i-1]["path"] in allowed)
    return list(islice(matching, 150))


def fill(ranked, control, first, keep, cap, budget):
    protected = first + [s for i, s in enumerate(control[len(first):], len(first)+1) if i in keep]
    slots = 4 - (len(protected) - len(first))
    extra = []
    for c in ranked:
        if len(extra) >= slots:
            break
        if not overlaps(c, protected + extra):
            extra.append(c)
    filled = fit(protected, extra, cap, budget)
    return filled if len(filled) > len(protected) else control


def main():
    snap, digest, dev, frozen, files = inputs()
    base = json.loads(BASE.read_bytes())
    plans = json.loads(PLANS.read_bytes())
    planner = plans["model"]
    assert sha(PLANS) == base["plansSha256"][planner]
    assert base["snapshot"] == snap and base["datasetSha256"] == digest
    assert dev.keys() == base["cases"][planner].keys() == plans["cases"].keys()
    budget, cap = frozen["evidenceTokens"], frozen["perSourceTokens"]
    assert budget == base["finalEvidenceBudget"] and cap == 370
    assert sha(MODEL / "model.safetensors") == MODEL_HASH
    assert sha(MODEL / "tokenizer.json") == "107bbdcbad4bff1d299b7a4c3a2fb17c52890688b7dd0e4c9deab79d3c4f3d45"
    chunks = [c for p, body in files.items() for c in chunk_file(p, body)]
    lines = {p: body.split("\n") for p, body in files.items()}
    model = import_module("model2vec").StaticModel.from_pretrained(str(MODEL))
    docs = ["\n".join([c["path"], c.get("scope", ""), c["text"]]) for c in chunks]
    vectors = model.encode(docs, normalize=True, use_multiprocessing=False).astype(np.float32)
    audit = json.loads(AUDIT.read_bytes())
    assert audit["sourceSha256"] == sha(BASE) and audit["datasetSha256"] == digest
    verified = {cid: deepcopy(c["evidence_groups"]) for cid, c in dev.items()}
    for alt in audit["alternatives"]:
        if alt["classification"] == "equivalent":
            ref = alt["ref"]
            source = "\n".join(lines[ref["path"]][ref["start"]-1:ref["end"]])
            assert hashlib.sha256(source.encode()).hexdigest() == ref["sha256"]
            verified[alt["id"]][alt["group"]-1]["any_of"].append(ref)
    cases = {}
    with sqlite3.connect(":memory:") as db:
        index_fields(db, chunks, files)
        paths = list(files)
        for cid, case in dev.items():
            snapshot = base["cases"][planner][cid]
            query = (case["question"] + " " + snapshot["missing"]).strip()
            bm25 = search(chunks, query, 150)
            vector = model.encode([query], normalize=True, use_multiprocessing=False)[0].astype(np.float32)
            cosine = vectors @ vector
            potion = [chunks[i] for i in np.argsort(-cosine, kind="stable")[:150]]
            match = field_query(query)
            shortlist = file_shortlist(db, paths, match) if match else []
            ranks = dict(bm25=bm25, potion=potion, rrf=fuse(bm25, potion, 150),
                         file20=field_search(db, chunks, match, (1,1,1), set(shortlist)),
                         ftsEqual=field_search(db, chunks, match, (1,1,1)),
                         ftsWeighted=field_search(db, chunks, match, (2,4,1)))
            initial = frozen["cases"][cid]["arms"]["chunks"]["initial"]
            control = snapshot["arms"]["literal"]["sources"]
            first = append_hits(initial, grep_lines(files, plans["cases"][cid]["firstPlan"], limit=100),
                                lines, 4, budget)
            assert first == control[:len(first)]
            groups = case["evidence_groups"]
            arms = {}
            for name, ranked in ranks.items():
                visible = (fill(ranked, control, first, snapshot["keep"], cap, budget)
                           if snapshot["attempted"] else control)
                size = len(tokens(packet(visible)))
                assert size <= budget and len(visible) <= len(initial) + 8
                if name == "bm25":
                    assert visible == snapshot["arms"]["fallback"]["sources"], cid
                arms[name] = dict(top5=sorted(covered_groups(groups, ranked[:5])),
                                  top50=sorted(covered_groups(groups, ranked[:50])),
                                  visible=sorted(covered_groups(groups, visible)),
                                  verifiedTop50=sorted(covered_groups(verified[cid], ranked[:50])),
                                  verifiedVisible=sorted(covered_groups(verified[cid], visible)),
                                  single=sorted(set().union(*(covered_groups(groups, [s]) for s in visible))),
                                  tokens=size, sources=[chunk_key(s) for s in visible],
                                  candidates=[chunk_key(c) for c in ranked[:50]])
            cases[cid] = dict(query=query, required=len(groups), triggered=snapshot["attempted"], files20=shortlist, arms=arms)
            print(f"{len(cases)}/{len(dev)}", flush=True)
    summary = {}
    for name in METHODS:
        rows = [c["arms"][name] for c in cases.values()]
        gains, losses = [], []
        for cid, c in cases.items():
            old, new = (set(c["arms"][a]["visible"]) for a in ("bm25", name))
            gains.extend((cid, i+1) for i in sorted(new-old))
            losses.extend((cid, i+1) for i in sorted(old-new))
        summary[name] = {k: sum(len(r[k]) for r in rows) for k in ("top5", "top50", "visible", "single", "verifiedTop50", "verifiedVisible")}
        summary[name].update(complete=sum(len(c["arms"][name]["visible"]) == c["required"] for c in cases.values()),
                             top50QuestionsHit=sum(bool(r["top50"]) for r in rows),
                             evidenceTokens=sum(r["tokens"] for r in rows), gained=gains, lost=losses)
    write_report(ROOT / "loopforge-dev-public-retrievers.json", dict(
        snapshot=snap, datasetSha256=digest, baselineSha256=sha(BASE), plansSha256=sha(PLANS),
        auditSha256=sha(AUDIT), planner=planner, modelRevision=MODEL_REV, modelSha256=MODEL_HASH, model2vec=version("model2vec"),
        sqlite=sqlite3.sqlite_version, files=len(files), chunks=len(chunks), casesCount=len(dev),
        required=sum(c["required"] for c in cases.values()), triggered=sum(c["triggered"] for c in cases.values()),
        perSourceTokens=cap, evidenceBudget=budget, summary=summary, cases=cases))
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
