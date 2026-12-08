"""Summarize paired budgets and verify scored spans against the pinned snapshot."""
from copy import deepcopy
from typing import Any
import hashlib
import re

from eval.broad_followup import score
from eval.chat_metrics import covered_groups
from eval.chunk_gold_audit import inputs
from eval.graphify_pair import preview
from eval.evidence_packets import ROOT
from eval.navigation_round import BUDGETS, WORK, read
from eval.run_loopforge import read_dataset, write_report

STAGES = ("nav","swe","scout","swe-en")


def main():
    snap, digest, _, _, files = inputs()
    _, cases, _ = read_dataset()
    lines = {p:text.split("\n") for p,text in files.items()}
    audit = read(ROOT/"loopforge-dev-equivalent-evidence-audit.json")
    assert audit["datasetSha256"] == digest and audit["snapshot"] == snap
    extra_refs = [a for a in audit["alternatives"] if a["classification"]=="equivalent"]
    # Count which facts are even expressible by this source-function-only index.
    corpus = read(WORK/"swe-corpus.json")
    assert corpus["dataset"] == digest and corpus["snapshot"] == snap
    by_file = {}
    for p,a,b,name,text in corpus["rows"]:
        by_file.setdefault(p,[]).append(dict(path=p,start=a,end=b,text=text))
    english_path = WORK/"swe-ranks-en.json"
    english = read(english_path) if english_path.exists() else None
    full = {}
    for split in ("dev","test"):
        samples = {c["id"]:c for c in cases if c["answerable"] and c["split"]==split}
        gold = {cid:deepcopy(c["evidence_groups"]) for cid,c in samples.items()}
        for alt in extra_refs:
            if alt["id"] in gold:
                gold[alt["id"]][alt["group"]-1]["any_of"].append(alt["ref"])
        rows = {}
        for stage in STAGES:
            data=read(ROOT/f"loopforge-{split}-navigation-{stage}.json")
            assert data["snapshot"]==snap and data["dataset"]==digest and data["cases"].keys()==samples.keys()
            for cid,case in data["cases"].items():
                for name,budgets in case["arms"].items():
                    rows.setdefault(name,{})[cid]=budgets
        middle = read(ROOT/f"loopforge-{split}-navigation-scout-4800.json")
        assert middle["snapshot"]==snap and middle["dataset"]==digest and middle["cases"].keys()==samples.keys()
        for cid, case in middle["cases"].items():
            for name, by_budget in case["arms"].items():
                rows[name][cid].update(by_budget)
        totals={}
        for name, by_case in rows.items():
            totals[name]={}
            for budget in sorted(next(iter(by_case.values())),key=int):
                result: dict[str, Any] = dict(visible=0,single=0,cited=0,verifiedVisible=0,verifiedCited=0,relaxedCited=0,completeVisible=0,
                            completeCited=0,calls=0,inputTokens=0,outputTokens=0,evidenceTokens=0,
                            visibleWon=[],visibleLost=[],citedWon=[],citedLost=[])
                for cid,variants in by_case.items():
                    arm=variants[budget]
                    base=rows["grep"][cid].get(budget,rows["grep"][cid]["3600"])
                    items=[dict(path=p,start=a,end=b,text="\n".join(lines[p][a-1:b])) for p,a,b in arm["sources"]]
                    groups=samples[cid]["evidence_groups"]
                    rescored=score(groups,items,arm["answer"])
                    assert all(arm[k]==v for k,v in rescored.items()), (cid,name,budget)
                    assert arm["answerEvaluated"] and arm["calls"]>=3 and arm["evidenceTokens"]<=int(budget)
                    verified=score(gold[cid],items,arm["answer"])
                    # Sensitivity only: source IDs inside inline code or brackets containing a quote.
                    prose = re.sub(r"```.*?(?:```|$)", "", arm["answer"], flags=re.S)
                    ids = {int(m) for m in re.findall(r"\[S(\d+)(?=\]|\s+[“\"‘])",prose)}
                    referenced = [s for i,s in enumerate(items,1) if i in ids]
                    result["relaxedCited"] += len(covered_groups(groups,referenced))
                    result["verifiedVisible"]+=len(verified["visible"])
                    result["verifiedCited"]+=len(verified["cited"])
                    for k in ("visible","single","cited"):
                        result[k]+=len(arm[k])
                    for k in ("visible","cited"):
                        new,old=set(arm[k]),set(base[k])
                        for direction,indices in (("Won",new-old),("Lost",old-new)):
                            result[k+direction].extend([cid,i+1] for i in sorted(indices))
                    result["completeVisible"]+=int(len(arm["visible"])==len(groups))
                    result["completeCited"]+=int(len(arm["cited"])==len(groups))
                    for k in ("calls","inputTokens","outputTokens","evidenceTokens"):
                        result[k]+=arm[k]
                totals[name][budget]=result
        ceiling = 0
        for sample in samples.values():
            groups = sample["evidence_groups"]
            paths = {ref["path"] for group in groups for ref in group["any_of"]}
            ceiling += len(covered_groups(groups,[s for p in paths for s in by_file.get(p,())]))
        swe = read(ROOT/f"loopforge-{split}-navigation-swe.json")["cases"]
        full[split]=dict(functionIndexCeiling=ceiling,
                         sweInitialVisible=sum(len(c["initial"]) for c in swe.values()),
                         sweRawTop50=sum(len(c["rawTop50"]) for c in swe.values()),questions=len(samples),required=sum(len(gs) for gs in gold.values()),results=totals)
        if english:
            assert english["dataset"] == digest and english["snapshot"] == snap
            translations = read(WORK/"swe-english.json")["rows"]
            language = dict(firstFiveVisible=0, rawTop50=0, translationCalls=len(samples), inputTokens=0, outputTokens=0)
            for cid, sample in samples.items():
                items = [dict(path=p,start=a,end=b,text="\n".join(lines[p][a-1:b])) for p,a,b in english["ranks"][cid]]
                groups = sample["evidence_groups"]
                language["firstFiveVisible"] += len(covered_groups(groups,[preview(s) for s in items[:5]]))
                language["rawTop50"] += len(covered_groups(groups,items))
                language["inputTokens"] += translations[cid]["input"]
                language["outputTokens"] += translations[cid]["output"]
            full[split]["englishFunctionRetrieval"] = language
    meta=read(WORK/"swe-ranks.json")
    report=dict(snapshot=snap,datasetSha256=digest,score="Gold-group union of exact sourced lines; citation uses cited source spans.",
                budgets=sorted((*BUDGETS,4800)),splitResults=full,
                sweIndex={k:meta[k] for k in ("revision","indexed","elapsedSeconds","spec","sha256")},
                alternativeReviewSha256=hashlib.sha256((ROOT/"loopforge-dev-equivalent-evidence-audit.json").read_bytes()).hexdigest())
    write_report(ROOT/"loopforge-navigation-cost-quality.json",report)
    for split,block in full.items():
        for name,by_budget in block["results"].items():
            b=by_budget["6400"]
            print(split,name,b["visible"],b["cited"],b["completeVisible"],b["completeCited"],b["inputTokens"],b["outputTokens"])


if __name__=="__main__":
    main()
