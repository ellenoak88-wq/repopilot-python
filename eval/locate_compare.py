"""Compare default first evidence on a frozen public corpus. Optional same-model answer replay."""
import argparse
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time

from eval.run_loopforge import copy_corpus, evidence_counts, read_dataset, score, validate, write_report
from eval.post_search import stages
from repopilot.agent import ask_agent
from repopilot.completion import complete, load_index
from repopilot.document_search import DocumentSourceSearch
from repopilot.embeddings import make_embedder
from repopilot.gap_retrieval import soft_search
from repopilot.hybrid import HybridRetrieval
from repopilot.models import select_model
from repopilot.store import Store


async def run(args):
    snapshot, dataset, digest = read_dataset()
    cases = [c for c in dataset if c['split']=='dev' and c['answerable']]
    directory = args.db.resolve().parent
    with tempfile.TemporaryDirectory() as tmp, closing(Store(Path(tmp)/'snap.db')) as store:
        rid = snapshot['repo']
        emb = make_embedder(directory)
        old = HybridRetrieval(store,emb,serena_dir=directory)
        docs = HybridRetrieval(store,emb,documents=True)
        assert store.filename is not None
        with closing(sqlite3.connect(store.filename.as_uri(),uri=True)) as dest:
            copy_corpus(dest,args.db.resolve(),rid,True)
        validate(store.db,snapshot,cases)
        repo = store.get(rid)
        assert repo is not None
        await docs.build(repo)
        if old.status(repo)['state'] != 'ready':
            raise ValueError('Expected matching legacy index')
        files, chunks = store.files(rid), store.chunks(rid)
        symbols = load_index(directory,repo['indexVersion'])
        locator = DocumentSourceSearch(docs,repo,store.chunks(rid,documents=True),files,symbols)
        source = {f['path']:f['content'] for f in files}
        async def baseline(query,limit):
            result = await old.retrieve(repo,chunks,query,limit)
            result['items'], _ = complete(result['items'],source,symbols)
            return result
        async def gap(query,kind):
            items = soft_search(chunks,query,kind)
            return {'items':complete(items,source,symbols)[0]}
        async def empty(query,limit):
            return dict(items=[],actual='local',warning='')
        rows = {}
        answers = []
        report = dict(snapshot=snapshot,datasetSha256=digest,split='dev',questionCount=len(cases),
                      method='First evidence @5, no chat history or Wiki hints; answer replay uses the same model and tool-round cap. Citation coverage is not correctness.')
        for mode,first in ([] if args.answers_only else [('routed',baseline),('locate',locator.retrieve),('agent_only',empty)]):
            metrics = []
            for c in cases:
                initial = await first(c['question'],5)
                if initial.get('warning'): raise ValueError(initial['warning'])
                metrics.append(score(c,initial['items']))
            rows[mode] = evidence_counts(metrics,5)
        report.update(firstEvidence=rows,answerRuns=answers)
        write_report(args.output,report)
        for case_id in args.answer_ids:
            c = next(c for c in cases if c['id']==case_id)
            for mode,first in [('routed',baseline),('locate',locator.retrieve),('agent_only',empty)]:
                started = time.perf_counter()
                config = select_model(args.model)
                result = await ask_agent(repo=repo,files=files,chunks=chunks,question=c['question'],retriever=first,
                    config=config,gap_retriever=gap,locator=None if mode=='routed' else locator)
                stage = stages(result,c['evidence_groups'])
                answers.append(dict(id=case_id,mode=mode,model=config['model'],seconds=round(time.perf_counter()-started,2),
                    tools=result['toolCalls'],usage=result['usage'],citedGroups=len(stage['finalCited'][0]),required=len(c['evidence_groups']),
                    answer=result['answer'],sources=result['sources']))
                print(case_id,mode,answers[-1]['citedGroups'],flush=True)
                write_report(args.output,report)


if __name__=='__main__':
    from dotenv import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,required=True,help='Archived or exported LoopForge corpus with a valid legacy index')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--answer-ids',nargs='*',default=[])
    parser.add_argument('--answers-only',action='store_true',help='Skip the full first-evidence replay for answer spot checks')
    parser.add_argument('--model',default='gpt-5.4-mini')
    asyncio.run(run(parser.parse_args()))
