"""Frozen 2x2 ablation: assertion-gated stopping and soft file-type preference."""
from typing import Any

import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3

import httpx
from dotenv import load_dotenv
from eval import agentic_search as p
from eval import gap_search as g
from eval.loopforge_agentic import paired_metrics
from eval.compare_fusion import compare_groups
from eval.run_loopforge import read_dataset, validate, write_report, score
from repopilot.chunking import chunk_file
from repopilot.hybrid import chunk_key
from repopilot.models import select_model
from repopilot.retrieval import search

ARMS=('control','guard','soft','both')
PROOF='''The question explicitly asks for a regression test or test coverage. A valid proof must be from an observed test file and quote a verbatim assertion or failure check verifying exactly the requested behavior. A file name, test name, unrelated assertion or production validation is not proof. If present return JSON {"proofId":integer,"assertion":"verbatim snippet"}. Otherwise return {"proofId":0,"assertion":"","query":"short identifier-rich query for the missing test, using identifiers seen in the implementation","keep":[IDs of minimal direct implementation evidence]}.'''
SELECT='''Select at most two candidates proving the missing test. Each must contain a concrete test assertion/failure check for the specific requested behavior. Return JSON {"proofs":[{"proofId":integer,"assertion":"verbatim assertion"}]} or {"proofs":[]}.'''


def needs_test(q):
    return bool(re.search(r'(测试.{0,8}(覆盖|验证|断言)|(?:有无|有没有|哪个|哪一|回归).{0,6}(测试|用例)|用例.{0,8}验证|test coverage|regression test)',q,re.I))


def proof(obj,views):
    i=obj.get('proofId'); quote=obj.get('assertion')
    if type(i)!=int or not 1<=i<=len(views) or not isinstance(quote,str): return None
    v=views[i-1]
    return i if (g.eligible(v['path'],'tests') and len(quote.strip())>=5 and quote.strip() in v['excerpt']
                 and re.search(r'assert|expect|require|\.Fatal|\.Error|\bfail\b|throw|panic\(',quote,re.I)) else None


def soft_search(chunks,query,kind):
    hits=search(chunks,query,len(chunks))
    words=set(re.findall(r'[\w./-]+',query.lower()))
    def explicit(c):
        path=PurePosixPath(c['path'].lower())
        return (path.name in words or str(path) in words or (len(path.stem)>=4 and path.stem in words))
    def value(c):
        return c['score']*(1.15 if g.eligible(c['path'],kind) else 1)
    ranked=sorted(hits,key=value,reverse=True)
    # Reserve up to two slots for distinct named files; choose the best passage in each.
    named=[];seen=set()
    for c in ranked:
        if explicit(c) and c['path'] not in seen:
            seen.add(c['path']);named.append(c)
            if len(named)==2:break
    return sorted(list(p.uniq(named+ranked))[:8],key=value,reverse=True)


async def ask(client,cfg,instruction,q,views,usage):
    try:
        return await p.call(client,cfg,instruction,q,views,usage)
    except json.JSONDecodeError:
        return await p.call(client,cfg,instruction+' Keep the JSON very short; quote only the assertion, no commentary.',q,views,usage)


async def run():
    load_dotenv('.env');cfg=select_model('gpt-5.4-mini')
    folder=Path('data/evaluations')
    raw=(folder/'loopforge-dev-gap-search.json').read_bytes()
    first=(folder/'loopforge-dev-agentic-search.json').read_bytes()
    src=json.loads(raw); one=json.loads(first); snap,allcases,sha=read_dataset()
    if src['snapshot']!=snap or src['datasetSha256']!=sha or src['baselineSha256']!=hashlib.sha256(first).hexdigest():raise ValueError('snapshot mismatch')
    cases=[c for c in allcases if c['split']=='dev' and c['answerable']]
    bas={r['id']:r for r in one['results']['agentic']['cases']}; controls={r['id']:r for r in src['cases']}
    old={t['id']:t for t in src['observations']}
    if len(cases)!=26 or not (set(bas)==set(controls)==set(old)=={c['id'] for c in cases}): raise ValueError('incomplete input')
    with closing(sqlite3.connect(Path('data/repopilot.db').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN');validate(db,snap,cases)
        chunks=[c for path,text in db.execute('SELECT path,content FROM files WHERE repo=? ORDER BY path',(snap['repo'],)) for c in chunk_file(path,text)]
    index={chunk_key(c):c for c in chunks}; usage=[]
    cache=folder/'gap-fixes-cache'/hashlib.sha256(raw+Path(__file__).read_bytes()+cfg['base'].encode()).hexdigest()
    cache.mkdir(parents=True,exist_ok=True)
    async with httpx.AsyncClient(timeout=90) as client:
        async def onecase(case):
            cid=case['id'];q=case['question']; base=[index[chunk_key(c)] for c in bas[cid]['results_at_50']]
            o=old[cid]; local=[]; plans={}
            guard: dict[str, Any] | None = None
            # Only amend an existing stop, never grant a third search.
            if needs_test(q) and not o['query']:
                initial=p.views(base[:5]); audit=await ask(client,cfg,PROOF,q,initial,local)
                if not proof(audit,initial):
                    query=str(audit.get('query') or q).strip()[:300]
                    guard=dict(query=query,kind='tests',gap='verification by a regression test',keep=g.ids(audit.get('keep',[]),5,5))
            memo={};scores={};trace={}
            for name in ARMS:
                strict=name in ('guard','both') and guard is not None
                plan=guard if guard is not None and strict else o
                query,kind=plan['query'],plan['kind']
                soft=name in ('soft','both') and bool(query)
                key=(strict,soft)
                if key not in plans:
                    if not strict and not soft:
                        li=controls[cid]['results_at_50'];extra=o['extra'];chosen=o['chosen']
                    else:
                        if soft:
                            ex=await asyncio.to_thread(soft_search,chunks,query,kind)
                        else:
                            ex=await asyncio.to_thread(search,[c for c in chunks if g.eligible(c['path'],kind)],query,8)
                        extra=g.coords(ex)
                        mk=(strict,query,tuple(map(chunk_key,ex)))
                        if mk not in memo:
                            if not strict and extra==o['extra']:pick=o['chosen']
                            elif not ex:pick=[]
                            elif strict:
                                vv=p.views(ex)
                                obj=await ask(client,cfg,SELECT,q,vv,local)
                                pick=list(dict.fromkeys(i for part in obj.get('proofs',[]) if (i:=proof(part,vv))))[:2]
                            else:
                                obj=await ask(client,cfg,g.PICK,q+'\nMissing fact: '+plan['gap'],p.views(ex),local)
                                pick=g.ids(obj.get('ids'),len(ex),2)
                            memo[mk]=pick
                        chosen=memo[mk];li=g.coords(g.merge(base,ex,plan['keep'],chosen))
                    plans[key]=(li,extra,chosen)
                li,extra,chosen=plans[key]
                if len(set(map(chunk_key,li)))!=50 or len(li)!=50:raise ValueError('depth mismatch')
                scores[name]=score(case,li);trace[name]=dict(query=query,extra=extra,chosen=chosen,guardOverrodeStop=strict)
            if scores['control']!=controls[cid]:raise ValueError('control drift')
            usage.extend(local)
            print(cid,flush=True)
            record: dict[str, Any] = dict(id=cid,usage=local,testIntent=needs_test(q),arms=trace)
            return scores,record
        sem=asyncio.Semaphore(2)
        async def bounded(c):
            async with sem:
                dest=cache/(c['id']+'.json')
                if dest.exists():
                    v=json.loads(dest.read_bytes());usage.extend(v['usage']);return v['pair']
                pair=await onecase(c)
                write_report(dest,dict(pair=pair,usage=pair[1]['usage']))
                return pair
        pairs=await asyncio.gather(*(bounded(c) for c in cases))
    results={}
    control=[s['control'] for s,_ in pairs]
    for name in ARMS:
        rows=[s[name] for s,_ in pairs]
        ix=[i for i,c in enumerate(cases) if g.cross_required(c)]
        results[name]=dict(**paired_metrics(cases,rows),cross=paired_metrics([cases[i] for i in ix],[rows[i] for i in ix])['metrics'],
            searches=sum(bool(t['arms'][name]['query']) for _,t in pairs),changes=compare_groups(rows,control),cases=rows)
    report=dict(snapshot=snap,datasetSha256=sha,split='dev',baselineSha256=hashlib.sha256(raw).hexdigest(),model=cfg['model'],
        protocol='frozen-gap-2x2-v1',usage=dict(calls=len(usage),inputTokens=sum(u.get('input_tokens',0) for u in usage),outputTokens=sum(u.get('output_tokens',0) for u in usage)),
        observations=[t for _,t in pairs],results=results)
    write_report(folder/'loopforge-dev-gap-fixes.json',report)
    print(json.dumps({n:r['metrics']['5'] for n,r in results.items()}))


if __name__=='__main__':asyncio.run(run())
