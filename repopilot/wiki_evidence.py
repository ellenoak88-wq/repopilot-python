"""Select wiki facts only when all their source ranges still match this snapshot."""
from .retrieval import search


def fact_hints(pages, question, read_file):
    candidates = [{'path': p['title'], 'text': f['text'], 'page': p, 'refs': f['sources']}
                  for p in pages.values() if p.get('engine') for f in p['facts']]
    hints = []
    for hit in search(candidates, question, len(candidates)):
        by_id = {s['id']: s for s in hit['page']['sources']}
        sources = []
        if not 1 <= len(set(hit['refs'])) <= 2:
            continue
        for key in dict.fromkeys(hit['refs']):
            s = by_id.get(key)
            if not s: break
            file = read_file(s['path']); a, b = s['start'], s['end']
            if not file or not 1 <= a <= b <= a + 99: break
            lines = file['content'].split('\n')
            if b > len(lines) or '\n'.join(lines[a-1:b]) != s['text']: break
            sources.append({k: s[k] for k in ('path','start','end','text')})
        else:
            hints.append(dict(title=hit['path'], fact=hit['text'], evidence=sources))
            break  # One complete fact per query, with at most two citable ranges.
    return hints


def combine(initial, hint, limit):
    def key(s): return (s['path'],s['start'],s['end'])
    wiki = hint['evidence']; keys = {key(s) for s in wiki}
    if len(wiki) > limit: return initial[:limit]
    return [s for s in initial if key(s) not in keys][:limit-len(wiki)] + wiki
