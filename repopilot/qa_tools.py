"""Read-only tools for the conversational harness, scoped to one immutable repository snapshot."""

import asyncio
from fnmatch import fnmatchcase
from inspect import iscoroutinefunction

from .chat_history import TOOLS as HISTORY_TOOLS
from .investigation import INTEGER, STRING, schema, short_text, tool
from .line_search import grep_lines
from .serena_search import named_definitions, symbol_documents


def read_range(files, args, line_limit=100):
    """Read inclusive complete lines and return a cursor when the line or character budget is exhausted."""
    path = short_text(args.get("path"), 1000)
    if path not in files:
        raise ValueError("索引快照中无此路径")
    lines = files[path].split("\n")
    start = args.get("start", 1)
    if type(start) != int or not 1 <= start <= len(lines):
        raise ValueError(f"start 应在 1 至 {len(lines)} 之间")
    end = args.get("end", start + 39)
    if type(end) != int or end < start:
        raise ValueError("结束行无效")
    parts = []
    size = 0
    for line in lines[start - 1 : min(end, start + line_limit - 1)]:
        if size + len(line) > 9000:
            break
        parts.append(line)
        size += len(line) + 1
    if not parts:
        raise ValueError("首行超过可读片段长度，请换一个范围")
    last_line = start + len(parts) - 1
    result = dict(path=path, start=start, end=last_line, text="\n".join(parts))
    if last_line < len(lines):
        result["nextStart"] = last_line + 1
    return result


class SnapshotTools:
    """Advertise only runnable tools; the same registry dispatches calls against frozen inputs."""

    def __init__(self, files, symbols, document_search, document_types, history):
        self.files = {f["path"]: f["content"] for f in files}
        self.symbols = symbols
        self.symbol_docs = None
        self.document_search = document_search
        self.registry = {}
        self.add(
            "list_files",
            "按 glob 浏览路径；offset 翻页。",
            {"glob": STRING, "offset": INTEGER},
            [],
            self.list_files,
        )
        self.add(
            "search_lines",
            "按原文字串搜索，返回候选行。可限定路径；offset 翻页。",
            {"terms": {"type": "array", "items": STRING, "maxItems": 5}, "glob": STRING, "offset": INTEGER},
            ["terms"],
            self.search_lines,
        )
        self.add(
            "read_file",
            "按包含两端的行号读原文，获得可引用编号；nextStart 表示可继续阅读。",
            {"path": STRING, "start": INTEGER, "end": INTEGER},
            ["path"],
            lambda args: read_range(self.files, args),
        )
        if symbols:
            self.add(
                "find_definition",
                "在此版本已建立符号索引的文件中定位函数或方法；返回位置，随后读原文。支持的后缀："
                + ", ".join(sorted({p.rsplit(".", 1)[-1] for p in symbols})),
                {"name": STRING},
                ["name"],
                self.definition,
            )
        if document_search and document_types:
            self.add(
                "search_docs_semantic",
                "按意思查找已就绪的文档和配置。候选须读原文。类型：" + ", ".join(document_types),
                {"query": STRING},
                ["query"],
                self.semantic,
            )
        if history and history.params[2]:
            for spec, handler in zip(HISTORY_TOOLS, [history.search, history.read]):
                fn = spec["function"]
                props = dict(fn["parameters"]["properties"])
                props.pop("answer_quote", None)
                self.add(
                    fn["name"],
                    "在当前会话内搜索历史。"
                    if fn["name"] == "search_history"
                    else "分页读取指定轮次的历史资料。",
                    props,
                    fn["parameters"]["required"],
                    handler,
                )

    def add(self, name, description, props, required, handler):
        self.registry[name] = (tool(name, description, schema(props, required)), handler)

    async def call(self, name, args):
        """Reject unavailable names and unexpected parameters, and execute only the registered handler."""
        if name not in self.registry:
            raise ValueError("当前快照不可用的工具：" + name)
        spec, handler = self.registry[name]
        params = spec["function"]["parameters"]
        if (
            not isinstance(args, dict)
            or args.keys() - params["properties"].keys()
            or set(params["required"]) - args.keys()
        ):
            raise ValueError(f"请按 {name} 的参数定义重新调用")
        if iscoroutinefunction(handler):
            return await handler(args)
        return handler(args)

    @staticmethod
    def bounds(args):
        glob = short_text(args.get("glob", "*"), 300)
        offset = args.get("offset", 0)
        if type(offset) != int or not 0 <= offset <= 10000:
            raise ValueError("offset 应在 0 至 10000 之间")
        return glob, offset

    def list_files(self, args):
        glob, offset = self.bounds(args)
        paths = sorted(
            p
            for p in self.files
            if fnmatchcase(p, glob) or (glob.startswith("**/") and fnmatchcase(p, glob[3:]))
        )
        return {
            "paths": paths[offset : offset + 60],
            "total": len(paths),
            "nextOffset": offset + 60 if len(paths) > offset + 60 else None,
        }

    async def search_lines(self, args):
        glob, offset = self.bounds(args)
        terms = args["terms"]
        if not isinstance(terms, list) or not 1 <= len(terms) <= 5:
            raise ValueError("请提供一至五个原文字串")
        hits = await asyncio.to_thread(
            grep_lines, self.files, [short_text(t, 160) for t in terms], glob, offset + 9
        )
        return {
            "items": [dict(path=p, start=n, end=n, excerpt=s) for p, n, s in hits[offset : offset + 8]],
            "nextOffset": offset + 8 if len(hits) > offset + 8 else None,
        }

    def definition(self, args):
        name = short_text(args["name"], 250)
        if self.symbol_docs is None:
            indexed = [{"path": p, "content": self.files[p]} for p in self.symbols if p in self.files]
            self.symbol_docs = symbol_documents(indexed, self.symbols)
        hits = named_definitions(self.symbol_docs, {name}, 17)
        return {
            "items": [{k: hit[k] for k in ("path", "start", "end", "scope")} for hit in hits[:16]],
            "truncated": len(hits) > 16,
        }

    async def semantic(self, args):
        hits = await self.document_search(short_text(args["query"], 600))
        return {
            "items": [
                dict(path=h["path"], start=h["start"], end=h["end"], excerpt=h["text"][:360]) for h in hits
            ]
        }
