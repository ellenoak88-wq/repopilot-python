"""Expose RepoPilot's frozen text snapshot to the isolated SDK trial over loopback MCP."""

import json
import hashlib
import sys
from fnmatch import fnmatchcase
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from repopilot.line_search import grep_lines


def definition(name, description, fields, required):
    """Describe a read-only tool for MCP discovery."""
    return dict(
        name=name,
        description=description,
        inputSchema=dict(
            type="object",
            properties=fields,
            required=required,
            additionalProperties=False,
        ),
    )


TEXT, NUM = {"type": "string"}, {"type": "integer"}
TOOLS = [
    definition(
        "list_files",
        "按 glob 翻页列出仓库路径；offset 从 0 开始。",
        {"glob": TEXT, "offset": NUM},
        [],
    ),
    definition(
        "search_lines",
        "按一到五个原文字串定位文件，可限定 glob；搜索预览只用于导航。",
        {"terms": {"type": "array", "items": TEXT}, "glob": TEXT},
        ["terms"],
    ),
    definition(
        "read_file",
        "读取文件原文，返回来源编号和绝对行号。范围包含两端，每次最多 100 行。",
        {"path": TEXT, "start": NUM, "end": NUM},
        ["path", "start"],
    ),
]


def bind_snapshot(folder, corpus, revision, resume):
    """Fence reused read IDs to the original commit and exact corpus, before opening an SDK session."""
    with corpus.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    binding = {"sha": revision, "corpus": digest}
    marker = folder / "snapshot.json"
    if resume:
        if (
            not marker.exists()
            or json.loads(marker.read_text(encoding="utf-8")) != binding
        ):
            raise ValueError(
                "仓库快照已变化，旧来源不能用于当前提交，请使用新的取证会话"
            )
    else:
        with marker.open("x", encoding="utf-8") as out:
            json.dump(binding, out)


class Snapshot:
    """Expose only supplied Git blobs and append successful reads to a session-specific ledger."""

    def __init__(self, files, ledger):
        self.files = files
        self.ledger = ledger
        self.reads = (
            len(ledger.read_text(encoding="utf-8").splitlines())
            if ledger.exists()
            else 0
        )

    def call(self, name, args):
        """Locate text or return a numbered excerpt from one exact snapshot path."""
        glob = args.get("glob", "*")
        if name == "list_files":
            offset = max(0, int(args.get("offset", 0)))
            paths = sorted(p for p in self.files if fnmatchcase(p, glob))
            return {"total": len(paths), "paths": paths[offset : offset + 100]}
        if name == "search_lines":
            return {"matches": grep_lines(self.files, args["terms"], glob)}
        if name != "read_file" or args.get("path") not in self.files:
            raise ValueError("未知工具或路径不在当前仓库快照")
        path, start = args["path"], int(args["start"])
        lines = self.files[path].split("\n")
        end = min(int(args.get("end", start + 59)), start + 99, len(lines))
        if not 1 <= start <= end:
            raise ValueError("读取行范围无效")
        self.reads += 1
        source = dict(id=f"S{self.reads}", path=path, start=start, end=end)
        with self.ledger.open("a", encoding="utf-8") as out:
            out.write(json.dumps(source) + "\n")
        return {**source, "lines": [[i, lines[i - 1]] for i in range(start, end + 1)]}


def mcp_server(corpus, ledger, token):
    """Bind a private, per-run MCP endpoint; serialize ledger updates in the request handler."""
    snap = Snapshot(json.loads(corpus.read_text(encoding="utf-8")), ledger)

    def dispatch(request):
        if "id" not in request:
            return None
        method, params = request["method"], request.get("params", {})
        response = dict(jsonrpc="2.0", id=request["id"])
        if method == "initialize":
            response["result"] = dict(
                protocolVersion=params["protocolVersion"],
                capabilities={"tools": {}},
                serverInfo={"name": "repopilot-snapshot", "version": "1"},
            )
        elif method == "tools/list":
            response["result"] = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                value = snap.call(params["name"], params.get("arguments", {}))
                response["result"] = {
                    "content": [
                        {"type": "text", "text": json.dumps(value, ensure_ascii=False)}
                    ]
                }
            except (KeyError, TypeError, ValueError) as exc:
                response["result"] = {
                    "isError": True,
                    "content": [{"type": "text", "text": str(exc)}],
                }
        elif method == "ping":
            response["result"] = {}
        else:
            response["error"] = {"code": -32601, "message": "Method not found"}
        return response

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if (
                self.path != "/mcp"
                or self.headers.get("Authorization") != f"Bearer {token}"
            ):
                self.send_error(403)
                return
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1_048_576:
                self.send_error(413)
                return
            reply = dispatch(json.loads(self.rfile.read(size)))
            body = json.dumps(reply).encode() if reply else b""
            self.send_response(200 if reply else 202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.send_error(405)

        def log_message(self, *args):
            pass

    return HTTPServer(("127.0.0.1", 0), Handler)
