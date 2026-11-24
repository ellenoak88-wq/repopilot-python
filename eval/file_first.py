"""Replay the staged file-first experiment on the frozen, answerable development split."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any
import httpx
from dotenv import load_dotenv

from eval.chat_metrics import covered_groups
from eval.graphify_pair import ANSWER, preview, request, tokens
from eval.run_loopforge import read_dataset, validate, write_report
from repopilot.chunking import chunk_file
from repopilot.completion import load_index
from repopilot.evidence_slots import allocate, overlaps
from repopilot.retrieval import search
from repopilot.file_search import FileIndex
from repopilot.focused_read import focus
from repopilot.models import select_model

ROOT = Path("data/evaluations")
SOURCE = ROOT/"dynamic-source-controlled.json"


def packet(items):
    return "\n\n".join(f"[S{i}] {c['path']} L{c['start']}-L{c['end']}\n{c['text']}" for i,c in enumerate(items,1))


def fit(initial, extra, cap, budget):
    items = list(initial)
    for c in extra[:8]:
        candidate: dict[str, Any] = dict(preview(c, cap))
        while candidate["end"] >= candidate["start"] and len(tokens(packet([*items,candidate]))) > budget:
            candidate = {**candidate,"text":candidate["text"].rsplit("\n",1)[0],"end":candidate["end"]-1}
        if candidate["end"] >= candidate["start"] and candidate["text"].strip():
            items.append(candidate)
    return items


def main(answers):
    baseline = json.loads(SOURCE.read_bytes())
    snap, dataset, digest = read_dataset()
    dev = {c["id"]:c for c in dataset if c["split"]=="dev" and c["answerable"]}
    assert baseline["snapshot"]==snap and baseline["dataset"]==digest and baseline["cases"].keys()==dev.keys()
    with sqlite3.connect(Path("data/repopilot.db").resolve().as_uri()+"?mode=ro",uri=True) as db:
        validate(db,snap,list(dev.values()))
        files = dict(db.execute("select path,content from files where repo=? order by path",(snap["repo"],)))
    chunks = [c for p,s in files.items() for c in chunk_file(p,s)]
    index = FileIndex(files,chunks)
    symbols = load_index(Path("data"),snap["index_version"])
    counts = {}
    by_id = {}
    tasks = []
    load_dotenv()
    config = select_model(baseline["model"],baseline["effort"])
    for cid,c in dev.items():
        q = c["question"]
        frozen = baseline["cases"][cid]
        assert q == frozen["question"]
        arm = frozen["arms"]["chunks"]
        groups = c["evidence_groups"]
        initial = arm["initial"]
        plan = json.loads(arm["plan"]["text"])
        query = plan["query"]
        paths = index.files(q,query)
        ranked = index.passages(paths,q+" "+query)
        slots = allocate(index,paths,q,query,ranked,initial)
        precise = [focus(s,q,query,files,symbols) for s in slots]
        original = arm["sources"]
        body_hits = search(chunks, q+" "+query, 150)
        body_paths = list(dict.fromkeys(c["path"] for c in body_hits))
        combined = list(dict.fromkeys(p for pair in zip(body_paths,paths) for p in pair))[:10]
        local = index.passages(combined,q+" "+query)
        protected = original[len(initial):len(initial)+5]
        mixed = list(protected)
        for item in allocate(index,combined,q,query,local,initial):
            if len(mixed) == 8:
                break
            if not overlaps(item, initial+mixed):
                mixed.append(focus(item,q,query,files,symbols))
        for item in original[len(initial)+5:]:
            if len(mixed) < 8 and not overlaps(item, initial+mixed):
                mixed.append(item)
        before = covered_groups(groups,original)
        assert before==set(arm["metrics"]["available"])
        missing = set(range(len(groups))) - before
        def file_hits(path_list):
            return {i for i in missing if any(ref["path"] in path_list for ref in groups[i]["any_of"])}
        wrong_line = file_hits({s["path"] for s in original})
        absent = missing-wrong_line
        row = {"absent":sorted(absent),"wrongLine":sorted(wrong_line),"inFileTop10":sorted(absent & file_hits(paths)),"mixedFileTop10":sorted(absent & file_hits(combined)),"arms":{}}
        by_id[cid] = row
        for name,extra in (("control",None),("files",ranked),("slots",slots),("focus",precise),("mixed",mixed)):
            items = original if extra is None else fit(initial,extra,baseline["perSourceTokens"],baseline["evidenceTokens"])
            evidence = arm["packet"] if extra is None else packet(items)
            hits = covered_groups(groups,items)
            single = set().union(*(covered_groups(groups,[s]) for s in items))
            metrics = dict(visible=len(hits),single=len(single),won=len(hits-before),lost=len(before-hits),
                           wrongLineRecovered=len(hits & wrong_line),tokens=len(tokens(evidence)),complete=int(len(hits)==len(groups)))
            stats=counts.setdefault(name,{})
            for k,v in metrics.items():
                stats[k]=stats.get(k,0)+v
            row["arms"][name]=dict(**metrics,groups=sorted(hits))
            if name in ("control","focus","mixed") and answers:
                tasks.append((cid,name,q,evidence,items,groups))
    def answer(task):
        cid,name,q,evidence,items,groups=task
        with httpx.Client(timeout=120) as client:
            out=request(client,config,ANSWER,q,evidence,baseline["answerTokens"],cid+"-file-"+name)
        ids=set(re.findall(r"\[S(\d+)\]",out["text"]))
        return cid,name,len(covered_groups(groups,[c for i,c in enumerate(items,1) if str(i) in ids]))
    output=ROOT/"loopforge-dev-file-first.json"
    report=dict(snapshot=snap,datasetSha256=digest,frozenSha256=hashlib.sha256(SOURCE.read_bytes()).hexdigest(),
                groups=sum(len(c["evidence_groups"]) for c in dev.values()),cases=by_id,summary=counts)
    write_report(output,report)
    print(counts,flush=True)
    if answers:
        with ThreadPoolExecutor(max_workers=3) as workers:
            for cid,name,n in workers.map(answer,tasks):
                by_id[cid]["arms"][name]["cited"]=n
                counts[name]["cited"]=counts[name].get("cited",0)+n
        write_report(output,report)
        print(counts,flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--answers",action="store_true")
    main(parser.parse_args().answers)
