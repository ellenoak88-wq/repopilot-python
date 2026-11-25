"""Literal line lookup on the indexed snapshot, with optional shell-style path filters."""
from fnmatch import fnmatchcase
import re


def grep_lines(files, terms, glob="*", limit=10):
    patterns = sorted({t.casefold() for t in terms if isinstance(t,str) and 0 < len(t.strip()) <= 160},key=lambda s:(-len(s),s))[:5]
    if not patterns:
        return []
    brace = re.fullmatch(r"([^{}]*)\{([^{}]+)\}([^{}]*)", glob)
    paths = [glob] if brace is None else [brace[1]+name+brace[3] for name in brace[2].split(",")]
    exact = all(path in files for path in paths)
    matches=[]
    for path in (dict.fromkeys(paths) if exact else files):
        content = files[path]
        if not exact and not any(fnmatchcase(path,g) or (g.startswith("**/") and fnmatchcase(path,g[3:])) for g in paths):
            continue
        best=[]
        for line_no,line in enumerate(content.split("\n"),1):
            lower=line.casefold()
            hits=[t for t in patterns if t in lower]
            if hits:
                pos=lower.index(hits[0])
                start=max(0,pos-40)
                best.append((-len(hits),-sum(map(len,hits)),line_no,line[start:start+180]))
        for rank,(count,length,line_no,excerpt) in enumerate(sorted(best)[:limit if exact else 3]):
            matches.append((count,0 if exact else rank,length,path,line_no,excerpt))
    return [(path,n,text) for _,_,_,path,n,text in sorted(matches)[:limit]]
