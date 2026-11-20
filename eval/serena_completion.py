"""Paired replay of post-retrieval completion using the same code and budgets as chat."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
from statistics import mean
from eval.compare_fusion import compare_groups, summary
from eval.run_loopforge import CUTOFFS, score, write_report
from eval.run_repoqa import reference, RELEASE, SHA256
from repopilot.completion import complete, group_symbols, EXTRA_PER_SEARCH, EXTRA_PER_HIT
from repopilot.serena_index import extract


def ranking_summary(rows):
    result = summary(rows)
    for k in CUTOFFS:
        result[str(k)].update(precision=mean(r[f"precision_at_{k}"] for r in rows),
                              unionMRR=mean(r[f"union_reciprocal_rank_at_{k}"] for r in rows),
                              completeQuestions=sum(r[f"union_complete_at_{k}"] for r in rows))
    return result


def run(python, output=None):
    folder=Path('data/evaluations')
    raw=Path(f'data/benchmarks/repoqa/repoqa-{RELEASE}.json.gz').read_bytes()
    baseline=(folder/f'repoqa-go-{RELEASE}.json').read_bytes()
    src=json.loads(baseline)
    assert hashlib.sha256(raw).hexdigest()==src['sha256']==SHA256
    refs={c['id']:c for c in src['results']['unranked']['cases']}
    commits={r['repo']:r['sha'] for r in src['repositories']}
    rows,original,details=[],[],[]
    for repo in json.loads(gzip.decompress(raw))['go']:
        rid,files=repo['repo'],repo['content']
        assert commits[rid]==repo['commit_sha']
        syms=group_symbols(extract(files,python))
        for i,n in enumerate(repo['needles'],1):
            cid=f'{rid}#{i}'
            base=refs[cid]['results_at_50']
            after,added=complete(base,files,syms)
            assert len(base)==len(after)==50 and added<=EXTRA_PER_SEARCH
            for x,y in zip(base,after):
                assert y['path']==x['path'] and y['start']<=x['start']<=x['end']<=y['end']
            case=dict(id=cid,evidence_groups=[dict(any_of=[reference(n,files[n['path']])])])
            a=score(case,base)
            assert a['union_ranks_at_50']==refs[cid]['union_ranks_at_50']
            original.append(a)
            rows.append(score(case,after))
            details.append(dict(id=cid,addedLines=added,expansions=[dict(rank=j,path=y['path'],**y['serenaCompletion'])
                        for j,y in enumerate(after,1) if 'serenaCompletion' in y]))
        print(rid,len(rows),flush=True)
    assert len({r['id'] for r in rows})==len(rows)==100
    report=dict(scored=100,datasetSha256=SHA256,baselineSha256=hashlib.sha256(baseline).hexdigest(),
                limits=dict(perHit=EXTRA_PER_HIT,perSearch=EXTRA_PER_SEARCH,slots=5),baseline=ranking_summary(original),
                completed=ranking_summary(rows),changes=compare_groups(rows,original),cost=dict(averageAddedLines=mean(d['addedLines'] for d in details),
                maxAddedLines=max(d['addedLines'] for d in details),questionsExpanded=sum(bool(d['addedLines']) for d in details)),
                details=details,cases=rows)
    write_report(output or folder/'repoqa-go-serena-completion.json',report)
    print(report['completed'],report['cost'],report['changes'])
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--python',required=True)
    p.add_argument('--output', type=Path)
    args = p.parse_args()
    run(args.python, args.output)
