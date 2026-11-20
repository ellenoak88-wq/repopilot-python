"""Retrieve complete Go declarations from the Serena index bound to the repository snapshot."""
from .retrieval import search


def symbol_documents(files, symbols):
    docs = []
    for file in files:
        path = file["path"]
        if path not in symbols or not path.endswith(".go"):
            continue
        lines = file["content"].split("\n")
        for start, end, name in sorted(symbols[path]):
            if 1 <= start <= end <= len(lines):
                docs.append(dict(path=path, start=start, end=end, scope=name, kind="function",
                                 text="\n".join(lines[start - 1:end])))
    return docs


def search_symbols(docs, query, literals, limit):
    names = {s for s in literals if all(part.isidentifier() for part in s.split("."))}
    exact = [d for d in docs if d["scope"] in names or d["scope"].rsplit(".", 1)[-1] in names]
    ranked = search(docs, query, limit)
    seen = {(d["path"], d["start"], d["end"]) for d in exact}
    return (exact + [d for d in ranked if (d["path"], d["start"], d["end"]) not in seen])[:limit], bool(exact)
