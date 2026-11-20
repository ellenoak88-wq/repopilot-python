"""Replay the unchanged RepoQA Agentic Search protocol on the LoopForge Chinese dev split."""
import asyncio
from collections import defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

import httpx
from dotenv import load_dotenv

from eval import agentic_search as protocol
from eval.compare_fusion import compare_groups, summary
from eval.run_loopforge import read_dataset, validate, write_report, score
from repopilot.chunking import CHUNKER_VERSION, chunk_file
from repopilot.hybrid import chunk_key
from repopilot.models import select_model


def paired_metrics(cases, rows):
    metrics=summary(rows)
    for k in (5,50):
        metrics[str(k)]['allGroupsQuestions']=sum(
            all(rank is not None and rank<=k for rank in row['union_ranks_at_50']) for row in rows)
    groups=defaultdict(list)
    for case,row in zip(cases,rows,strict=True):
        groups[case['category']].append(row)
        # Definitely multi-file: no single acceptable file common to all groups.
        paths=[{ref['path'] for ref in group['any_of']} for group in case['evidence_groups']]
        if not set.intersection(*paths):
            groups['crossFileRequired'].append(row)
    return dict(metrics=metrics, byCategory={k:dict(questions=len(v),metrics=summary(v)) for k,v in groups.items()})


async def run():
    load_dotenv('.env')
    cfg=select_model('gpt-5.4-mini')
    folder=Path('data/evaluations')
    baseline=(folder/'loopforge-dev-rerank-window.json').read_bytes()
    src=json.loads(baseline)
    snap,all_cases,digest=read_dataset()
    if snap!=src['snapshot'] or digest!=src['datasetSha256'] or src['chunkerVersion']!=CHUNKER_VERSION:
        raise ValueError('Frozen snapshot or chunker changed')
    cases=[c for c in all_cases if c['split']=='dev' and c['answerable']]
    b={r['id']:r for r in src['results']['unranked']['cases']}
    if {c['id'] for c in cases}!=set(b) or len(cases)!=26: raise ValueError('Incomplete dev set')
    with closing(sqlite3.connect(Path('data/repopilot.db').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        validate(db,snap,cases)
        chunks=[c for p,t in db.execute('SELECT path,content FROM files WHERE repo=? ORDER BY path',(snap['repo'],))
                for c in chunk_file(p,t)]
    index={chunk_key(c):c for c in chunks}
    fp=hashlib.sha256(baseline+Path(protocol.__file__).read_bytes()+Path(__file__).read_bytes()+
                      cfg['model'].encode()+cfg['base'].encode()).hexdigest()
    cache=folder/'loopforge-dev-agentic-cache'/fp
    cache.mkdir(parents=True,exist_ok=True)
    rows={k:[] for k in ('hybrid','modelRank','agentic')}
    details=[]
    async with httpx.AsyncClient(timeout=90) as client:
        sem=asyncio.Semaphore(3)
        async def one(case):
            cid=case['id']; prior=b[cid]; coords=prior['results_at_50']
            base=[index[chunk_key(c)] for c in coords]
            path=cache/(hashlib.sha256(cid.encode()).hexdigest()+'.json')
            async with sem:
                if path.exists():
                    t=json.loads(path.read_bytes())
                else:
                    t=await protocol.trial(case['question'],base,chunks,client,cfg)
                    write_report(path,t)
            out={}
            for name,li in [('hybrid',coords),('modelRank',t['static']),('agentic',t['agent'])]:
                if len(li)!=50 or len({chunk_key(c) for c in li})!=50: raise ValueError('Bad depth')
                out[name]=score(case,li)
            if out['hybrid']!=prior: raise ValueError('Baseline replay mismatch')
            print(cid,flush=True)
            return out,dict(id=cid,**{k:v for k,v in t.items() if k not in ('static','agent')})
        for out,detail in await asyncio.gather(*(one(c) for c in cases)):
            for name in rows:rows[name].append(out[name])
            details.append(detail)
    report=dict(protocol=protocol.PROTOCOL,model=cfg['model'],snapshot=snap,datasetSha256=digest,
        fingerprint=fp,split='dev',questions=len(cases),initialRead=protocol.N_INITIAL,
        extraRead=protocol.N_EXTRA,charsPerExcerpt=protocol.CHARS,observations=details,
        searches=sum(bool(d['query']) for d in details),usageBothExperimentArms={
            k:sum(d[k] for d in details) for k in ('modelCalls','inputTokens','outputTokens')},
        results={k:dict(**paired_metrics(cases,v), vsHybrid=compare_groups(v,rows['hybrid']),
                        vsModelRank=compare_groups(v,rows['modelRank']),cases=v) for k,v in rows.items()})
    write_report(folder/'loopforge-dev-agentic-search.json',report)
    print(json.dumps({k:v['metrics'] for k,v in report['results'].items()}))


if __name__=='__main__':
    asyncio.run(run())
