"""Retrieve complete callable declarations from the Serena index bound to the repository snapshot."""
import re

from .retrieval import search
from .routing import ERROR, QUOTED

# Keep paths as whole tokens so an embedded function name does not trigger a definition lookup.
SYMBOL_TOKEN = re.compile(r"[A-Za-z_0-9.$/#\\-]*[A-Za-z_0-9$][A-Za-z_0-9.$/#\\-]*")
IDENTIFIER = re.compile(r"#?[A-Za-z_$][\w$]*(?:\.#?[A-Za-z_$][\w$]*)*", re.ASCII)
CALLABLE_PREFIX = re.compile(r"(?:函数(?:名)?|方法(?:名)?|调用|\b(?:func|function|method|call))\s*[:：]?\s*$", re.I)
CALLABLE_SUFFIX = re.compile(
    r"\s*(?:[（(]|(?:这个|这个库的)?(?:函数|方法)|(?:在哪里|在哪|如何|怎么)?定义|"
    r"的(?:实现|定义|调用方)|(?:是)?(?:如何|怎么)实现|\b(?:defined|implemented|called)\b)", re.I,
)
NONCALLABLE_PREFIX = re.compile(r"(?:配置键|配置项|环境变量|文件名|路径|报错|错误信息|\b(?:key|path|file))\s*[:：]?\s*[`\x22‘“\x27]?\s*$", re.I)
RECEIVER = re.compile(r"\bfunc\s*\(\s*(?:\w+\s+)?\*?(\w+)(?:\[[^\]]+\])?\s*\)")
PACKAGE = re.compile(r"^\s*package\s+(\w+)", re.M)


def symbol_documents(files, symbols):
    docs = []
    for file in files:
        path = file["path"]
        if path not in symbols:
            continue
        lines = file["content"].split("\n")
        package = PACKAGE.search(file["content"]) if path.endswith(".go") else None
        for start, end, name in sorted(symbols[path]):
            if 1 <= start <= end <= len(lines):
                docs.append(dict(path=path, start=start, end=end, scope=name, kind="function",
                                 package=package[1] if package else "",
                                 text="\n".join(lines[start - 1:end])))
    return docs


def explicit_names(query):
    """Only the current question can opt source retrieval into a definition lookup."""
    names = set()
    prose = [m.span(1) for m in ERROR.finditer(query)]
    prose.extend(m.span(1) for m in QUOTED.finditer(query)
                 if not IDENTIFIER.fullmatch(m[1].removesuffix("()")))
    for token in SYMBOL_TOKEN.finditer(query):
        name = token[0].rstrip(".")
        if not IDENTIFIER.fullmatch(name) or any(a <= token.start() < b for a, b in prose):
            continue
        before, after = query[:token.start()], query[token.start() + len(name):]
        if NONCALLABLE_PREFIX.search(before) or after.lstrip().startswith("="):
            continue
        marked = (CALLABLE_PREFIX.search(before) or CALLABLE_SUFFIX.match(after)
                  or (before.endswith("`") and after.startswith("`")))
        if (marked or query.strip() == name or "." in name or re.search(r"[a-z][A-Z]", name)
                or ("_" in name and not name.isupper())):
            names.add(name)
    return names


def named_definitions(docs, names, limit):
    """Match full symbol scopes, also accepting Go package and receiver qualifiers."""
    hits = []
    leaves = {name.rsplit(".", 1)[-1] for name in names}
    for doc in docs:
        scope = doc["scope"]
        leaf = scope.rsplit(".", 1)[-1]
        if leaf not in leaves:
            continue
        if leaf not in names and scope not in names:
            receiver = RECEIVER.search(doc["text"].split("\n", 1)[0])
            owner = receiver[1] if receiver else doc["package"]
            qualified = {f"{owner}.{leaf}"}
            if receiver:
                qualified.add(f"{doc['package']}.{owner}.{leaf}")
            if names.isdisjoint(qualified):
                continue
        hits.append(doc)
        if len(hits) >= limit:
            break
    return hits


def search_symbols(docs, query, literals, limit):
    names = {s for s in literals if all(part.isidentifier() for part in s.split("."))}
    exact = [d for d in docs if d["scope"] in names or d["scope"].rsplit(".", 1)[-1] in names]
    ranked = search(docs, query, limit)
    seen = {(d["path"], d["start"], d["end"]) for d in exact}
    return (exact + [d for d in ranked if (d["path"], d["start"], d["end"]) not in seen])[:limit], bool(exact)
