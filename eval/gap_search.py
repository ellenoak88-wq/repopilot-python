"""Paired second-hop gap search on frozen LoopForge dev results."""
import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time

import httpx
from dotenv import load_dotenv

from typing import TypedDict, Any

from eval import agentic_search as p
from eval.compare_fusion import compare_groups
from eval.loopforge_agentic import paired_metrics
from eval.run_loopforge import read_dataset, score, validate, write_report
from repopilot.chunking import chunk_file
from repopilot.hybrid import chunk_key
from repopilot.models import select_model
from repopilot.retrieval import search

PLAN = """Review the question and the first five retrieved excerpts. Distinguish the independently requested facts.
For already supported facts, select the minimal necessary source IDs (keep); do not keep merely topical excerpts.
If all facts are supported return {"action":"stop"}. Otherwise choose ONE specific unsupported fact and return
{"action":"search","gap":"short missing fact","keep":[IDs],"query":"precise repository search terms",
"kind":"any|tests|docs|config|code"}. Use observable identifiers, exact literals, synonyms and file conventions.
Use tests when missing proof is a test. Never claim a fact based on hints alone. JSON only."""
PICK = """Find direct evidence for the stated missing fact, not merely related code. Select up to two of the supplied
candidate IDs, best first, using only what is supported. If none supports it return an empty array. JSON {"ids":[]}."""


def eligible(path,kind):
    path=path.lower()
    name=path.rsplit('/',1)[-1]
    ext=Path(name).suffix
    test=any(x in ('test','tests','e2e','__tests__') for x in path.split('/')[:-1]) or any(
        x in name for x in ('_test.','.test.','.spec.')) or name.startswith('test_')
    if kind=='tests': return test
    if kind=='docs': return ext in ('.md','.mdx','.rst','.txt') or path.startswith('docs/')
    if kind=='config': return ext in ('.yaml','.yml','.toml','.json','.ini','.env','.sh','.mk') or name.startswith(('dockerfile','makefile','.env'))
    if kind=='code': return ext in ('.go','.py','.rs','.js','.ts','.tsx','.jsx','.java','.sh','.c','.cpp') and not test
    return True


def ids(values,size,limit):
    if not isinstance(values,list) or len(values)>limit or any(type(i)!=int or not 1<=i<=size for i in values) or len(set(values))!=len(values):
        raise ValueError('Invalid candidate IDs')
    return values


def coords(items):
    return [{k:c[k] for k in ('path','start','end')} for c in items]


def merge(base,extra,keep,chosen):
    if not chosen: return base
    protected=[c for i,c in enumerate(base[:5],1) if i in keep]
    added=[extra[i-1] for i in chosen[:5-len(protected)]]
    if not added:return base
    return list(p.uniq(protected+added+base[:5]+extra+base[5:]))[:50]


def hard_search(chunks, query, kind):
    corpus = [c for c in chunks if eligible(c["path"], kind)] if kind != "any" else chunks
    return search(corpus, query, 8)


class GapTrial(TypedDict):
    ranking: list[dict]
    query: str
    kind: str
    gap: str
    keep: list[int]
    chosen: list[int]
    extra: list[dict]
    calls: int
    inputTokens: int
    outputTokens: int
    elapsed: float


async def trial(question,base,chunks,client,cfg,*,search_candidates=hard_search) -> GapTrial:
    usage=[]; start=time.perf_counter()
    plan=await p.call(client,cfg,PLAN,question,p.views(base[:5]),usage)
    final=base; extra=[]; chosen=[]; keep=[]; query=''; gap=''; kind='any'
    if plan.get('action')=='search':
        query=plan.get('query','').strip(); gap=plan.get('gap','').strip()
        keep=ids(plan.get('keep',[]),5,5);kind=plan.get('kind','any')
        if not 0<len(query)<=300 or not 0<len(gap)<=300 or kind not in ('any','tests','docs','config','code'):
            raise ValueError('Invalid gap plan')
        extra=await asyncio.to_thread(search_candidates,chunks,query,kind)
        if extra:
            response=await p.call(client,cfg,PICK,question+'\nMissing fact: '+gap,p.views(extra),usage)
            chosen=ids(response.get('ids'),len(extra),2)
            final=merge(base,extra,keep,chosen)
    elif plan.get('action')!='stop':
        raise ValueError('Invalid action')
    return GapTrial(ranking=coords(final),query=query,kind=kind,gap=gap,keep=keep,chosen=chosen,extra=coords(extra),
                calls=len(usage),inputTokens=sum(v.get('input_tokens',0) for v in usage),
                outputTokens=sum(v.get('output_tokens',0) for v in usage),elapsed=time.perf_counter()-start)


def cross_required(case):
    return not set.intersection(*[{r['path'] for r in g['any_of']} for g in case['evidence_groups']])


async def run():
    load_dotenv('.env'); cfg=select_model('gpt-5.4-mini')
    folder=Path('data/evaluations'); raw=(folder/'loopforge-dev-agentic-search.json').read_bytes()
    src=json.loads(raw); snap,alls,digest=read_dataset()
    if src['snapshot']!=snap or digest!=src['datasetSha256'] or src['model']!=cfg['model']:raise ValueError('Changed baseline')
    cases=[c for c in alls if c['split']=='dev' and c['answerable']]
    baseline={c['id']:c for c in src['results']['agentic']['cases']}
    if set(baseline)!={c['id'] for c in cases} or len(cases)!=26:raise ValueError('Invalid dev split')
    with closing(sqlite3.connect(Path('data/repopilot.db').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN');validate(db,snap,cases)
        chunks=[c for path,text in db.execute('select path,content from files where repo=? order by path',(snap['repo'],))
                for c in chunk_file(path,text)]
    index={chunk_key(c):c for c in chunks}
    fp=hashlib.sha256(raw+Path(__file__).read_bytes()+Path(p.__file__).read_bytes()+cfg['base'].encode()).hexdigest()
    cache=folder/'loopforge-gap-cache'/fp;cache.mkdir(parents=True,exist_ok=True)
    sem=asyncio.Semaphore(3)
    async with httpx.AsyncClient(timeout=90) as client:
        async def one(case):
            cid=case['id']; prior=baseline[cid]
            base=[index[chunk_key(c)] for c in prior['results_at_50']]
            dest=cache/(hashlib.sha256(cid.encode()).hexdigest()+'.json')
            async with sem:
                if dest.is_file(): t=json.loads(dest.read_bytes())
                else:
                    t=await trial(case['question'],base,chunks,client,cfg);write_report(dest,t)
            ranking=t['ranking']
            if len(ranking)!=50 or len(set(map(chunk_key,ranking)))!=50 or any(chunk_key(c) not in index for c in ranking): raise ValueError('Bad ranking')
            if score(case,base)!=prior:raise ValueError('Baseline drift')
            print(cid,flush=True)
            observation: dict[str, Any] = dict(id=cid, **{k:v for k,v in t.items() if k!='ranking'})
            return score(case,ranking), observation
        pairs=await asyncio.gather(*(one(c) for c in cases))
    rows=[x for x,_ in pairs];details=[x for _,x in pairs];orig=[baseline[c['id']] for c in cases]
    def metrics(rs):
        out=paired_metrics(cases,rs)
        ix=[i for i,c in enumerate(cases) if cross_required(c)]
        out['crossFile']=paired_metrics([cases[i] for i in ix],[rs[i] for i in ix])['metrics']
        return out
    report=dict(protocol='missing-evidence-v1',snapshot=snap,datasetSha256=digest,baselineSha256=hashlib.sha256(raw).hexdigest(),
        fingerprint=fp,model=cfg['model'],questions=len(cases),baselineSearches=src['searches'],extraSearches=sum(bool(t['query']) for t in details),
        incrementalUsage={k:sum(t[k] for t in details) for k in ('calls','inputTokens','outputTokens')},observations=details,
        baseline=metrics(orig),targeted=metrics(rows),changes=compare_groups(rows,orig),cases=rows)
    write_report(folder/'loopforge-dev-gap-search.json',report)
    print(json.dumps({k:report[k] for k in ('extraSearches','incrementalUsage','changes')}))


if __name__=='__main__':
    asyncio.run(run())
