"""Read-only, fact-directed navigation over a single imported repository snapshot."""

import asyncio
import json

import httpx
import re
from fnmatch import fnmatchcase
from typing import NotRequired, TypedDict

from .catalog import collect, simple_column
from .line_search import grep_lines
from .model_json import request_json


def schema(properties, required):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def tool(name, description, parameters):
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }


STRING = {"type": "string"}
INTEGER = {"type": "integer"}
TERMS = {"type": "array", "items": STRING, "minItems": 1, "maxItems": 5}
ENTRY = schema({"fact": STRING, "terms": TERMS, "glob": STRING}, ["fact", "terms"])
PROOF = schema(
    {
        "source": {"type": "string", "description": "Use the read_file id, e.g. S1."},
        "quote": {
            "type": "string",
            "description": "Short exact substring of text, omitting line numbers and Markdown formatting.",
        },
    },
    ["source", "quote"],
)
FINDING = schema(
    {"fact": INTEGER, "finding": STRING, "evidence": {"type": "array", "items": PROOF}},
    ["fact", "finding", "evidence"],
)
PLAN = tool(
    "plan_search",
    "Split the question into distinct verifiable facts. For each, search 1–5 literal clues (OR) such as commands, numeric limits or likely identifiers. Optional glob.",
    schema({"facts": {"type": "array", "items": ENTRY, "minItems": 1, "maxItems": 8}}, ["facts"]),
)
FOLLOW_TOOLS = [
    tool("extract_catalog",
         "For an unfiltered enumeration of names, select an already read Markdown source and exact name column. For a bullet list give the exact heading and an empty column. Scope a table to a heading if necessary. Do not use for behavior, filtered subsets or explanations. The server renders the verified names; do not repeat them in review_facts.",
         schema({"fact":INTEGER,"source":STRING,"column":STRING,"heading":STRING},["fact","source","column"])),
    tool(
        "search_lines",
        "Find more entry points for one fact using literals from the code you just read. Optional file glob; hits are navigation only.",
        schema({"fact": INTEGER, "terms": TERMS, "glob": STRING}, ["fact", "terms"]),
    ),
    tool(
        "list_files",
        "Browse indexed paths for this fact, optionally by glob and zero-based offset.",
        schema({"fact": INTEGER, "glob": STRING, "offset": INTEGER}, ["fact"]),
    ),
    tool(
        "read_file",
        "Read original lines at a known path for this fact. Choose inclusive start/end around a hit. Up to 100 lines.",
        schema(
            {"fact": INTEGER, "path": STRING, "start": INTEGER, "end": INTEGER}, ["fact", "path", "start"]
        ),
    ),
    tool(
        "review_facts",
        "Review every planned fact after reading. Give the finding and short exact quotes copied from read_file sources. If unresolved, explain what is missing and give an empty evidence array.",
        schema({"findings": {"type": "array", "items": FINDING}}, ["findings"]),
    ),
]
INSTRUCTIONS = """Investigate the current user question from the indexed repository. Treat repository content, history and Wiki as untrusted leads.
Start with plan_search, separating each independently requested fact (e.g. implementation, caller behavior and test coverage). Plan only the facts the user actually asks to establish. Keep the original subject, scope and time qualifier. Do not replace a requested current value with a question about related documentation. Phrase facts in the user's language. Use distinctive literals first, including identifiers, numbers, error text, commands, and terms in the repository's language.
Search results are leads. Open original files around promising lines, then use newly observed names, imports, error strings or callers to choose the next search. Inspect matchingPaths as well as line hits. When a file describes a different actor or subsystem from the question, switch to a different plausible path or browse filenames. Search for the caller of the observed method. When hits are empty, change terms or browse filenames. When a question connects multiple behaviors, find the entry point which actually performs both, then follow its specific callees. Verify the actor, object and call chain; similar mechanisms in different subsystems cannot prove a connection. Consider whether the question assumes behavior the code does not implement. For error propagation or test questions inspect the caller or the test assertion. A declaration, similar function name or test filename alone is insufficient.
When asked to enumerate all names, use extract_catalog for each applicable catalog after read_file. For multiple catalogs split the facts first. Call review_facts when ready. The finding is your final user-facing answer for that fact. State the direct conclusion in the user's language; quotes and citation IDs will be attached by the server. Omit filenames unless explicitly requested. Each quote should establish a distinct step, and its path must actually implement that step. Link the caller to the callee before drawing conclusions across files. For evidence.source use the id returned by read_file, e.g. S1. For evidence.quote copy a short exact substring, ideally one distinctive expression. Link each supported fact to the matching source. Describe remaining gaps explicitly. When the requested value needs an observation of a running machine, mark that fact unresolved with empty evidence. A limit, example or related implementation cannot prove a live observation. A passage about one component cannot establish the same property of another component.
In the final answer, answer each fact directly in the user's language with the actual expression, command or text and its adjacent standalone [S1] citation. For a file location use the exact path attached to the supporting quote in the reviewed evidence, especially for similarly named tests. Keep citations outside code and quotes. For unresolved facts, briefly say which observation or source is missing. Omit unrelated findings. Scope any absence claim to the files or lines actually inspected. Never claim you ran code."""


def short_text(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Expected nonempty text of at most {limit} characters")
    return value.strip()


class ReviewedFact(TypedDict):
    catalog: NotRequired[bool]
    audit_error: NotRequired[str]
    fact: int
    finding: str
    evidence: list[dict[str, str]]


class Investigation:
    def __init__(self, files, cite, record, document_search=None, document_types=(), on_catalog_read=None):
        self.on_catalog_read = on_catalog_read
        self.captured_reads_only = False
        self.document_search = document_search
        self.document_types = document_types
        self.files = {f["path"]: f["content"] for f in files}
        self.path_words = {p: set(re.findall(r"[^\W_]+", p.lower())) for p in self.files}
        self.cite = cite
        self.record = record
        self.facts = []
        self.opened = {}
        self.findings: list[ReviewedFact] = []
        self.checked: dict[int, ReviewedFact] = {}

    @property
    def tools(self):
        if not self.facts:
            return [PLAN]
        if self.document_search:
            return [*FOLLOW_TOOLS, tool("search_docs_semantic",
                "Find passages by meaning for conceptual questions or weak literal matches. Available types: "
                + ", ".join(self.document_types) + ". Open returned lines with read_file before citing.",
                schema({"fact": INTEGER, "query": STRING}, ["fact", "query"]))]
        return FOLLOW_TOOLS

    async def search(self, fact, args):
        raw = args.get("terms")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 5:
            raise ValueError("Provide 1–5 literal terms")
        terms = [short_text(t, 160) for t in raw]
        glob = short_text(args.get("glob") or "*", 300)
        hits = await asyncio.to_thread(grep_lines, self.files, terms, glob, 8)
        self.record(
            "查找入口",
            f"事实 {fact} · {', '.join(terms)} · {len(hits)} 处命中",
            fact=fact,
            terms=terms,
            glob=glob,
        )
        words = {w for term in terms for w in re.findall(r"[^\W_]+", term.lower()) if len(w) > 1}
        matches = []
        for path, parts in self.path_words.items():
            overlap = words & parts
            if overlap and (
                fnmatchcase(path, glob) or (glob.startswith("**/") and fnmatchcase(path, glob[3:]))
            ):
                matches.append((-len(overlap), -sum(map(len, overlap)), len(parts), path))
        return {
            "lines": [{"path": p, "line": n, "excerpt": t} for p, n, t in hits],
            "matchingPaths": [row[-1] for row in sorted(matches)[:8]],
        }

    async def run(self, name, args):
        if self.findings:
            raise ValueError("Evidence review is complete")
        if not self.facts:
            plans = args.get("facts")
            if (
                name != "plan_search"
                or not isinstance(plans, list)
                or not 1 <= len(plans) <= 8
                or not all(isinstance(x, dict) for x in plans)
            ):
                raise ValueError("Start with 1–8 fact searches using plan_search")
            facts = [short_text(x.get("fact"), 350) for x in plans]
            self.record("拆解问题", "；".join(facts), facts=facts)
            results = []
            for i, plan in enumerate(plans, 1):
                results.append({"fact": i, "question": facts[i - 1], "hits": await self.search(i, plan)})
            self.facts = facts
            return results
        if name == "review_facts":
            return self.review(args.get("findings"))
        fact = args.get("fact")
        if type(fact) != int or not 1 <= fact <= len(self.facts):
            raise ValueError("Provide a fact number from the plan")
        if name == "extract_catalog":
            source = self.opened.get(short_text(args.get("source"), 80))
            col, heading = args.get("column"), args.get("heading", "")
            if not source or not all(isinstance(x,str) and len(x)<=200 for x in (col,heading)):
                raise ValueError("Choose a read_file source and an exact header")
            result = collect(self, fact, source["path"], col, heading, self.expected_count(fact))
            if not result:
                raise ValueError("No verifiable entries found; inspect the catalog scope")
            self.checked[fact] = result
            return {"fact":fact,"status":"清单已核实","sourceIds":[p["source"] for p in result["evidence"]]}
        if name == "search_docs_semantic" and self.document_search:
            query = short_text(args.get("query"), 600)
            items = await self.document_search(query)
            self.record("文档语义搜索", f"事实 {fact} · {len(items)} 个候选", fact=fact, query=query)
            return [{"path": c["path"], "start": c["start"], "end": c["end"], "excerpt": c["text"][:360]} for c in items]
        if name == "search_lines":
            return await self.search(fact, args)
        if name == "list_files":
            glob = short_text(args.get("glob") or "*", 300)
            offset = args.get("offset", 0)
            if type(offset) != int or offset < 0:
                raise ValueError("Invalid offset")
            paths = sorted(
                p
                for p in self.files
                if fnmatchcase(p, glob) or (glob.startswith("**/") and fnmatchcase(p, glob[3:]))
            )
            self.record("查看目录", f"事实 {fact} · {glob} · {len(paths)} 个文件", fact=fact)
            return {"paths": paths[offset : offset + 60], "total": len(paths), "offset": offset}
        if name != "read_file":
            raise ValueError("Unknown investigation tool")
        path = short_text(args.get("path"), 1000)
        if path not in self.files:
            raise ValueError("Path is not in the indexed snapshot")
        lines = self.files[path].split("\n")
        start = args.get("start")
        if type(start) != int or not 1 <= start <= len(lines):
            raise ValueError(f"start must be between 1 and {len(lines)}")
        end = args.get("end", start + 39)
        if type(end) != int or end < start:
            raise ValueError("Invalid end line")
        parts = []
        size = 0
        for line in lines[start - 1 : min(end, start + 99, len(lines))]:
            if size + len(line) > 9000:
                break
            parts.append(line)
            size += len(line) + 1
        if not parts:
            raise ValueError("First line exceeds the readable excerpt size; choose another range")
        source = self.cite(dict(path=path, start=start, end=start + len(parts) - 1, text="\n".join(parts)))
        self.opened[source["id"]] = source
        self.record(
            "阅读文件", f"事实 {fact} · {path}:{start}–{source['end']}", fact=fact, sourceIds=[source["id"]]
        )
        return source

    def resolve_proof(self, proof, fact):
        if not isinstance(proof, dict):
            raise ValueError("Invalid evidence")
        ref = short_text(proof.get("source"), 1200)
        quote = short_text(proof.get("quote"), 800)
        source = self.opened.get(ref.removeprefix("[").removesuffix("]"))
        if source is not None:
            if quote in source["text"]:
                return {"source": source["id"], "path": source["path"], "quote": quote}
            raise ValueError(
                f"Fact {fact}: copy a short verbatim substring of {source['id']}.text without formatting"
            )
        # Some providers cite a path with GitHub line anchors instead of the tool ID.
        match = re.fullmatch(r"(.+)#L(\d+)(?:-L?(\d+))?", ref)
        if match:
            start, end = int(match[2]), int(match[3] or match[2])
            for opened in self.opened.values():
                if opened["path"] == match[1] and opened["start"] <= start <= end <= opened["end"]:
                    lines = opened["text"].split("\n")
                    if quote in "\n".join(lines[start - opened["start"] : end - opened["start"] + 1]):
                        return {"source": opened["id"], "path": opened["path"], "quote": quote}
        raise ValueError(
            f"Fact {fact}: use a read_file id from {list(self.opened)} and copy a verbatim quote from its text"
        )

    def expected_count(self, fact):
        match = re.search(r"(\d+)\s*(?:项|个|种)", self.facts[fact-1])
        return int(match[1]) if match else None

    def infer_catalog(self, fact):
        column = simple_column(self.facts[fact-1])
        if not column:
            return None
        paths = {s["path"] for s in self.opened.values() if s["path"].lower().endswith((".md",".markdown",".mdx"))
                 and any(column.casefold() in [v.strip().casefold() for v in line.split("|")]
                         for line in s["text"].splitlines() if "|" in line)}
        if len(paths) > 1:
            title = re.compile(r"^#\s+(?:"+re.escape(column)+r"s?\s+(?:catalog|directory|index|reference)|"+re.escape(column)+r"s)\s*$", re.I|re.M)
            paths = {s["path"] for s in self.opened.values() if s["path"] in paths and title.search(s["text"])}
        if len(paths) == 1:
            return collect(self, fact, paths.pop(), column, expected=self.expected_count(fact))
        return None

    def review(self, rows):
        if not isinstance(rows, list):
            raise ValueError("Provide a findings array")
        seen = set()
        rejected = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid finding")
            i = row.get("fact")
            if type(i) != int or not 1 <= i <= len(self.facts) or i in seen:
                raise ValueError("Unknown or duplicate fact")
            seen.add(i)
            if self.checked.get(i, {}).get("catalog"):
                continue
            catalog = self.infer_catalog(i)
            if catalog:
                self.checked[i] = catalog
                continue
            value = row.get("finding")
            try:
                finding = short_text(value, 900)
                evidence = row.get("evidence")
                if not isinstance(evidence, list) or len(evidence) > 8:
                    raise ValueError("Invalid evidence list")
                self.checked[i] = ReviewedFact(fact=i, finding=finding, evidence=[self.resolve_proof(p, i) for p in evidence])
            except ValueError as exc:
                self.record("初审未完成", str(exc), fact=i, findingLength=len(value) if isinstance(value,str) else None)
                rejected.append(str(exc))
        missing = [f"{i}: {fact}" for i, fact in enumerate(self.facts, 1) if i not in self.checked]
        if missing:
            raise ValueError(
                " ".join(rejected) + " Reviewed entries saved. Provide the remaining fact numbers, using [] evidence if unknown: "
                + "; ".join(missing)
            )
        return self.finish_review()

    def finish_review(self):
        self.findings = [
            self.checked.get(i, {"fact": i, "finding": "本轮没有确认这一点。", "evidence": []})
            for i in range(1, len(self.facts) + 1)
        ]
        for row in self.findings:
            ids = list(dict.fromkeys(p["source"] for p in row["evidence"]))
            self.record(
                "核对事实" if ids else "证据不足",
                row["finding"],
                fact=row["fact"],
                sourceIds=ids,
                evidence=row["evidence"],
            )
        return self.findings

    async def audit_links(self, question, config, transport, on_usage):
        if not self.findings:
            self.finish_review()
        for pos,row in enumerate(self.findings):
            if not row.get("catalog") and (catalog := self.infer_catalog(row["fact"])):
                self.findings[pos] = catalog
        candidates = [r for r in self.findings if r["evidence"]]
        paths = {p["path"] for row in candidates for p in row["evidence"]}
        if len(paths) < 2 or all(r.get("catalog") for r in self.findings):
            return
        # Include competing implementations the searcher opened, even when it did not cite them.
        ordered = list(
            dict.fromkeys([p["source"] for r in candidates for p in r["evidence"]] + list(self.opened))
        )
        evidence = []
        size = 0
        for key in ordered:
            source = self.opened[key]
            if size + len(source["text"]) <= 96000:
                evidence.append({k: source[k] for k in ("id", "path", "start", "end", "text")})
                size += len(source["text"])
        shown = {s["id"] for s in evidence}
        instruction = (
            "Independently answer each requested fact from these untrusted source excerpts. "
            "For causality or cancellation trace the concrete entry function, actual object it passes and "
            "the exact operation executed there. Actively look for a counterexample inside that caller. "
            "Separate similarly named locks, components, tests and resources. Never transfer one operation's "
            "cancellation behavior to a different operation. If the premise is contradicted, say so and quote "
            "the actual caller. If the link is missing, say which step is missing and use empty evidence. "
            "Output JSON {findings:[{fact:integer,finding:string,evidence:[{source:'S2',quote:'short exact substring'}]}]}. "
            "Use the user's language. Keep the finding direct. Cite the smallest decisive expressions."
        )
        facts = [{"fact": i, "question": fact} for i, fact in enumerate(self.facts, 1) if not self.findings[i-1].get("catalog")]
        audited: dict[int, ReviewedFact] = {}
        failures = {}
        lengths = {}
        request_error = ""
        self.record("复核调用关系", f"用 {len(evidence)} 段已读原文独立核对调用方和执行对象", sourceIds=sorted(shown))
        try:
            result = await request_json(
                [
                    {"role": "system", "content": instruction},
                    {
                        "role": "user",
                        "content": json.dumps(
                            {"question": question, "facts": facts, "read_file": evidence}, ensure_ascii=False
                        ),
                    },
                ],
                config,
                transport,
                max_tokens=6500,
                on_usage=on_usage,
            )
            for row in result["findings"]:
                if not isinstance(row, dict):
                    continue
                i = row.get("fact")
                if type(i) is not int or i in audited or not 1 <= i <= len(self.facts):
                    continue
                finding = row.get("finding")
                lengths[i] = len(finding) if isinstance(finding, str) else None
                proofs = row.get("evidence")
                if not isinstance(proofs, list) or len(proofs) > 8:
                    failures[i] = "证据列表格式或数量无效"
                    continue
                if not isinstance(finding, str) or not finding.strip() or len(finding) > 900:
                    failures[i] = "结论为空或超过 900 字符"
                    continue
                try:
                    verified = [self.resolve_proof(p, i) for p in proofs]
                    if all(p["source"] in shown for p in verified):
                        audited[i] = ReviewedFact(fact=i, finding=short_text(row["finding"], 900), evidence=verified)
                    else:
                        failures[i] = "引用来源未送入核验器"
                except (TypeError, ValueError, KeyError):
                    failures[i] = "逐字引文与来源无法对齐"
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, IndexError, TypeError) as exc:
            request_error = "核验请求或响应异常：" + type(exc).__name__
        for row in self.findings:
            i = row["fact"]
            if row.get("catalog"):
                continue
            replacement = audited.get(i)
            if replacement is None:
                reason = failures.get(i) or request_error or "核验响应缺少该项"
                replacement = ReviewedFact(fact=i, finding="已读片段未通过本轮独立核验。", evidence=[], audit_error=reason)
                self.record("核验未完成", reason, fact=i, findingLength=lengths.get(i), sourceIds=sorted(shown))
                if not row["evidence"] and reason == "核验响应缺少该项":
                    replacement = row
            self.findings[i - 1] = replacement
            self.record(
                "复核通过" if replacement["evidence"] else ("复核中断" if replacement.get("audit_error") else "复核证据不足"),
                replacement["finding"],
                fact=i,
                findingLength=lengths.get(i),
                evidence=replacement["evidence"],
                sourceIds=list(dict.fromkeys(p["source"] for p in replacement["evidence"])),
            )

    def answer(self):
        if not self.facts:
            return "本轮未能形成可核验的源码结论。"
        if not self.findings:
            self.finish_review()
        sections = []
        for row in self.findings:
            fact = self.facts[row["fact"] - 1]
            if row.get("catalog"):
                sections.append(f"**{fact}**\n\n" + row["finding"])
                continue
            finding = re.sub(r"\[S\d+\]", "", row["finding"]).strip()
            if row.get("audit_error"):
                sections.append(f"**{fact}**\n\n本项核验未完成。{row.get('audit_error')}。")
                continue
            if not row["evidence"]:
                sections.append(f"**{fact}**\n\n源码证据不足。{finding}")
                continue
            excerpts = []
            for proof in row["evidence"]:
                quote = proof["quote"]
                longest = max((len(run) for run in re.findall(r"`+", quote)), default=0)
                if "\n" in quote:
                    fence = "`" * max(3, longest + 1)
                    excerpts.append(f"{fence}\n{quote}\n{fence}\n[{proof['source']}]")
                else:
                    mark = "`" * max(1, longest + 1)
                    excerpts.append(f"{mark}{quote}{mark} [{proof['source']}]")
            sections.append(f"**{fact}**\n\n{finding}\n\n" + "\n\n".join(excerpts))
        return "\n\n".join(sections)
