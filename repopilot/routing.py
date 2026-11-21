"""Query-directed retrieval over indexed paths and literal source text."""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

SOURCE_SUFFIXES = frozenset(
    """
.py .pyi .js .jsx .mjs .cjs .ts .tsx .go .rs .java .rb .php .sh .bash .c .h
.cc .cpp .cxx .hh .hpp .hxx .ipp .tpp .cs .kt .kts .swift .scala .lua .pl .r .dart .ex .exs .vue .svelte
.css .scss .html .sql .ps1 .zsh .fish .m .mm
""".split()
)
CONFIG_SUFFIXES = {
    ".yaml",
    ".yml",
    ".toml",
    ".json",
    ".ini",
    ".cfg",
    ".conf",
    ".properties",
}
CONFIG_INTENT = re.compile(
    r"配置|环境变量|设置项|\b(?:config(?:uration)?|settings?|env(?:ironment)?|options?)\b",
    re.I,
)
TOKEN = re.compile(r"[A-Za-z_0-9./\\-]*[A-Za-z_0-9][A-Za-z_0-9./\\-]*")
QUOTED = re.compile(r"""[\x60"“‘']([^\x60"”’'\n]{1,256})[\x60"”’']""")
ERROR = re.compile(
    r"(?:报错|错误(?:信息)?|异常|(?:\w*error|exception|fatal))\s*[:：]\s*([^\n。？?]{2,220})",
    re.I,
)
NAMED = re.compile(
    r"(?:函数(?:名)?|方法(?:名)?|配置键|环境变量|\b(?:function|method|key))\s*[:：]?\s*([A-Za-z_][\w.-]*)",
    re.ASCII | re.I,
)
ERROR_PHRASE = re.compile(
    r"\b(?:permission denied|connection (?:refused|reset by peer)|no such file or directory|"
    r"command not found|address already in use|out of memory)\b",
    re.I,
)
STOP = set(
    "a an and are at by can do does for from how in is it of on or that the this to what when where which with".split()
)


def file_kind(path):
    name = PurePosixPath(path.lower())
    if name.name == "readme.md":
        return "readme"
    if name.suffix in SOURCE_SUFFIXES:
        return "source"
    if name.suffix in CONFIG_SUFFIXES or name.name in {
        "dockerfile",
        "makefile",
        ".env",
        "go.mod",
    }:
        return "config"
    return "other"


@dataclass(frozen=True)
class Route:
    priority: str
    literals: tuple[str, ...]
    grep_terms: tuple[str, ...]


def plan_route(query, expansion=()):
    anchors = [
        *QUOTED.findall(query),
        *ERROR.findall(query),
        *NAMED.findall(query),
        *ERROR_PHRASE.findall(query),
    ]
    words = []
    for match in TOKEN.finditer(query):
        word = match.group().rstrip(".").replace("\\", "/")
        if not word or not word.strip("./-"):
            continue
        words.append(word)
        if (
            any(ch in word for ch in "/._-")
            or re.search(r"[a-z][A-Z]", word)
            or word.isupper()
            and len(word) > 1
            or query[match.end() :].lstrip().startswith(("(", "="))
        ):
            anchors.append(word)
    if query.strip() in words and query.lower().strip() not in STOP:
        anchors.append(query.strip())
    literals = tuple(dict.fromkeys(t.strip() for t in anchors if t.strip()))[:24]
    natural = [w for w in words if len(w) > 1 and w.lower() not in STOP]
    natural.extend(re.findall(r"[\u3400-\u9fff]{2,}", query))
    terms = literals or tuple(dict.fromkeys([*natural, *expansion]))[:32]
    priority = (
        "grep" if literals else "bm25" if CONFIG_INTENT.search(query) else "vector"
    )
    return Route(priority, literals, terms)


def literal_search(chunks, terms, limit):
    """Fixed-string grep with ASCII identifier boundaries; never execute query syntax."""
    patterns = []
    for term in terms:
        left = r"(?<![A-Za-z0-9_])" if re.match("[A-Za-z0-9_]", term) else ""
        right = r"(?![A-Za-z0-9_])" if re.search("[A-Za-z0-9_]$", term) else ""
        patterns.append(re.compile(left + re.escape(term) + right, re.I | re.ASCII))
    if not patterns:
        return []
    hits = []
    for chunk in chunks:
        path, body = chunk["path"], chunk["text"]
        score = sum(3 * bool(p.search(path)) + bool(p.search(body)) for p in patterns)
        if score:
            hits.append({**chunk, "score": score})
    return sorted(hits, key=lambda c: (-c["score"], c["path"], c["start"]))[:limit]
