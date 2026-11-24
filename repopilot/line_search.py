"""Literal line lookup on the indexed snapshot, with optional shell-style path filters."""
from fnmatch import fnmatchcase


def grep_lines(files, terms, glob="*", limit=10):
    patterns = sorted({t.casefold() for t in terms if isinstance(t,str) and 0 < len(t.strip()) <= 160},key=lambda s:(-len(s),s))[:5]
    if not patterns:
        return []
    matches=[]
    for path,content in files.items():
        if not (fnmatchcase(path,glob) or (glob.startswith("**/") and fnmatchcase(path,glob[3:]))):
            continue
        best=[]
        for line_no,line in enumerate(content.split("\n"),1):
            lower=line.casefold()
            hits=[t for t in patterns if t in lower]
            if hits:
                pos=lower.index(hits[0])
                start=max(0,pos-40)
                best.append((-len(hits),-sum(map(len,hits)),line_no,line[start:start+180]))
        for rank,(count,length,line_no,excerpt) in enumerate(sorted(best)[:3]):
            matches.append((count,rank,length,path,line_no,excerpt))
    return [(path,n,text) for _,_,_,path,n,text in sorted(matches)[:limit]]
