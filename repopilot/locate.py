"""Locate source lines in an imported snapshot; expand evidence only around actual hits."""
import re
from pathlib import PurePosixPath

from .query_rewrite import rewrite_query
from .routing import plan_route
from .serena_search import explicit_names


def is_document(path):
    p = PurePosixPath(path.lower())
    return p.suffix in {'.md', '.mdx', '.rst', '.txt', '.adoc'} or p.name in {
        'readme', 'license', 'copying', 'authors', 'changelog', 'contributing'}


def locate(files, symbols, query, *, limit=4, kind='any', followup='', exclude=()):
    rewrite = rewrite_query(query, followup)
    route = plan_route(rewrite.semantic, rewrite.terms)
    names = explicit_names(query)
    leaves = {name.rsplit('.', 1)[-1] for name in names}
    terms = list(dict.fromkeys([*sorted(leaves), *route.grep_terms]))
    if not terms:
        return []
    patterns = [re.compile((r'(?<![a-zA-Z0-9])' if t[0].isalnum() else '') + re.escape(t) +
                           (r'(?![a-zA-Z0-9])' if t[-1].isalnum() else ''), re.I | re.ASCII)
                for t in terms[:24] if t]
    decl_pattern = (re.compile(r'\b(?:def|function|func)\s+(?:\([^)]*\)\s*)?(?:' +
                               '|'.join(map(re.escape, sorted(leaves))) + r')\s*\(') if leaves else None)
    found = []
    for f in files:
        path = f['path']
        if is_document(path):
            continue
        lines = f['content'].split('\n')
        spans = symbols.get(path, ())
        definitions = {a: (a,b) for a,b,name in spans if name in names or name in leaves or
                       (name.rsplit('.',1)[-1] in names)}
        path_match = any(t.lower() in (path.lower(), PurePosixPath(path.lower()).name) for t in terms)
        pref = int((kind == 'tests' and 'test' in path.lower()) or
                   (kind == 'config' and PurePosixPath(path).suffix in {'.json','.yaml','.yml','.toml','.ini'}))
        local = []
        for n, line in enumerate(lines, 1):
            hit = sum(bool(p.search(line)) for p in patterns)
            decl = n in definitions or bool(hit and decl_pattern and decl_pattern.search(line))
            if not (decl or hit or (path_match and n == 1)):
                continue
            local.append(((int(decl), hit, int(path_match), pref), n))
        for score, n in sorted(local, key=lambda x:(x[0],-x[1]), reverse=True)[:max(32,limit*3)]:
            span = min(((a,b) for a,b,_ in spans if a <= n <= b), key=lambda ab: ab[1]-ab[0], default=None)
            if span and span[1]-span[0] < 36:
                a,b = span
            else:
                a,b = max(1,n-4), min(len(lines),n+9)
            found.append((score,path,n,a,b,lines))
    out = []
    for _,path,n,a,b,lines in sorted(found,key=lambda r:(tuple(-x for x in r[0]),r[1],r[2])):
        if any(s['path']==path and s['start']<=n<=s['end'] for s in (*exclude,*out)):
            continue
        # Bound long lines too. Never assign a citation to text beyond this excerpt.
        if len(lines[n-1]) > 8500:
            continue
        while len('\n'.join(lines[a-1:b])) > 8500:
            if n-a > b-n: a += 1
            else: b -= 1
        out.append(dict(path=path,start=a,end=b,text='\n'.join(lines[a-1:b]),hitLine=n))
        if len(out)>=limit: break
    return out
