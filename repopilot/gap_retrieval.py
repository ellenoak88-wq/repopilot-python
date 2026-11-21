"""Repository-wide lexical gap search with soft file-type preference."""

import re
from pathlib import Path, PurePosixPath

from .hybrid import chunk_key
from .retrieval import search

KINDS = ("any", "code", "tests", "docs", "config")


def eligible(path, kind):
    path = path.lower()
    name = path.rsplit("/", 1)[-1]
    ext = Path(name).suffix
    test = (
        any(x in ("test", "tests", "e2e", "__tests__") for x in path.split("/")[:-1])
        or any(x in name for x in ("_test.", ".test.", ".spec."))
        or name.startswith("test_")
    )
    if kind == "tests":
        return test
    if kind == "docs":
        return ext in (".md", ".mdx", ".rst", ".txt") or path.startswith("docs/")
    if kind == "config":
        return ext in (
            ".yaml",
            ".yml",
            ".toml",
            ".json",
            ".ini",
            ".env",
            ".sh",
            ".mk",
        ) or name.startswith(("dockerfile", "makefile", ".env"))
    if kind == "code":
        return (
            ext
            in (
                ".go",
                ".py",
                ".rs",
                ".js",
                ".ts",
                ".tsx",
                ".jsx",
                ".java",
                ".sh",
                ".c",
                ".cpp", ".cc", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".ipp", ".tpp", ".cs",
            )
            and not test
        )
    return True


def soft_search(chunks, query, kind, *, exclude=None):
    hits = search(chunks, query, len(chunks))
    if exclude:
        hits = [hit for hit in hits if not exclude(hit)]
    words = set(re.findall(r"[\w./-]+", query.lower()))

    def explicit(c):
        path = PurePosixPath(c["path"].lower())
        return (
            path.name in words
            or str(path) in words
            or (len(path.stem) >= 4 and path.stem in words)
        )

    def value(c):
        return c["score"] * (1.15 if eligible(c["path"], kind) else 1)

    ranked = sorted(hits, key=value, reverse=True)
    # Reserve up to two slots for distinct named files; choose the best passage in each.
    named = []
    seen = set()
    for c in ranked:
        if explicit(c) and c["path"] not in seen:
            seen.add(c["path"])
            named.append(c)
            if len(named) == 2:
                break
    pool = []
    seen_chunks = set()
    for chunk in named + ranked:
        key = chunk_key(chunk)
        if key not in seen_chunks:
            seen_chunks.add(key)
            pool.append(chunk)
            if len(pool) == 8:
                break
    return sorted(pool, key=value, reverse=True)
