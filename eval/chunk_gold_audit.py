"""Check pinned evidence against full chunks, their actual previews and the packet budget."""
import hashlib
import json
import sqlite3
from functools import lru_cache
from pathlib import Path

from eval.chat_metrics import covered_groups
from eval.evidence_packets import ROOT, SOURCE, fit
from eval.graphify_pair import preview
from eval.run_loopforge import read_dataset, validate, write_report
from repopilot.chunking import CHUNKER_VERSION, chunk_file


def inputs():
    snap, dataset, digest = read_dataset()
    dev = {c["id"]:c for c in dataset if c["answerable"] and c["split"]=="dev"}
    frozen = json.loads(SOURCE.read_bytes())
    assert snap==frozen["snapshot"] and digest==frozen["dataset"] and dev.keys()==frozen["cases"].keys()
    with sqlite3.connect(Path("data/repopilot.db").resolve().as_uri()+"?mode=ro",uri=True) as db:
        validate(db,snap,list(dev.values()))
        files=dict(db.execute("SELECT path,content FROM files WHERE repo=? ORDER BY path",(snap["repo"],)))
    return snap,digest,dev,frozen,files


def audit():
    snap,digest,dev,frozen,files=inputs()
    @lru_cache(None)
    def chunks(path):
        return chunk_file(path,files[path])
    rows=[]
    for cid,case in dev.items():
        initial=frozen["cases"][cid]["arms"]["chunks"]["initial"]
        groups=case["evidence_groups"]
        chosen=[]
        for i,g in enumerate(groups):
            paths={ref["path"] for ref in g["any_of"]}
            full=[c for p in sorted(paths) for c in chunks(p) if any(
                c["path"]==r["path"] and c["start"]<=r["end"] and c["end"]>=r["start"] for r in g["any_of"])]
            clipped=[preview(c,frozen["perSourceTokens"]) for c in full]
            state={}
            for name,items in (("full",full),("preview",clipped)):
                state[name+"Single"]=any(covered_groups([g],[c]) for c in items)
                state[name+"Union"]=bool(covered_groups([g],items))
            # Construct a legal packet using only this offline oracle's knowledge of gold.
            options=[]
            for ref in g["any_of"]:
                needed=[]
                cursor=ref["start"]
                while cursor<=ref["end"]:
                    spans=[c for c in [*initial,*chosen,*clipped] if c["path"]==ref["path"] and c["start"]<=cursor<=c["end"]]
                    if not spans:
                        break
                    best=max(spans,key=lambda c:c["end"])
                    if best not in initial+chosen+needed:
                        needed.append(best)
                    cursor=best["end"]+1
                if cursor>ref["end"]:
                    options.append(needed)
            if options:
                chosen.extend(min(options,key=lambda o:(len(o),sum(len(c["text"]) for c in o))))
            rows.append(dict(id=cid,group=i+1,fact=g["fact"],refs=g["any_of"],**state))
        witness=covered_groups(groups,fit(initial,chosen,frozen["perSourceTokens"],frozen["evidenceTokens"]))
        for row in rows[-len(groups):]:
            row["budgetWitness"]=row["group"]-1 in witness
    keys=["fullSingle","fullUnion","previewSingle","previewUnion","budgetWitness"]
    report=dict(snapshot=snap,datasetSha256=digest,chunker=CHUNKER_VERSION,
                frozenSha256=hashlib.sha256(SOURCE.read_bytes()).hexdigest(),rows=rows,
                summary={k:sum(r[k] for r in rows) for k in keys})
    write_report(ROOT/"loopforge-dev-chunk-gold-audit.json",report)
    print(report["summary"])
    for row in rows:
        if not row["budgetWitness"] or not row["fullSingle"]:
            print(row["id"],row["group"],row["fact"],[k for k in keys if not row[k]])


if __name__=="__main__":
    audit()
