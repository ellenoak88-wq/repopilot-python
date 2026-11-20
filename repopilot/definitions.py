"""Resolve direct calls visible in a cited source to unique same-file functions."""
import ast
from pathlib import PurePosixPath

from tree_sitter import Parser

from .chunking import _language
from .completion import MAX_SOURCE_CHARS


def _python(content, symbol, visible):
    try:
        root = ast.parse(content)
    except (SyntaxError, ValueError, RecursionError):
        return None
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    definitions = [node for node in root.body if isinstance(node, functions) and node.name == symbol]
    if len(definitions) != 1:
        return None
    definition = definitions[0]
    called = False
    for node in ast.walk(root):
        # Reject other potential bindings conservatively; never guess a receiver.
        if node is not definition and getattr(node, "name", None) == symbol:
            return None
        if (isinstance(node, ast.Name) and node.id == symbol and not isinstance(node.ctx, ast.Load)
                or isinstance(node, ast.arg) and node.arg == symbol
                or isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) in (symbol, "*")
                or isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name == symbol):
            return None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == symbol:
            called |= visible(node.func.lineno, node.func.col_offset, symbol)
    return (definition.lineno, definition.end_lineno) if called else None


def _tree(content, ext, symbol, visible):
    root = Parser(_language(ext)).parse(content.encode()).root_node
    if root.has_error:
        return None
    matches = []
    called = False
    stack = [root]
    encoded = symbol.encode()
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if node.type != "identifier" or node.text != encoded:
            continue
        parent = node.parent
        if parent is None:
            return None
        if parent.type == "call_expression" and parent.child_by_field_name("function") == node:
            called |= visible(node.start_point.row + 1, node.start_point.column, symbol)
        elif parent.type in ("function_declaration", "generator_function_declaration") and parent.child_by_field_name("name") == node:
            owner = parent.parent
            if owner is not None and owner.type == "export_statement":
                owner = owner.parent
            if owner is None or owner.type not in ("program", "source_file"):
                return None
            matches.append((parent.start_point.row + 1, parent.end_point.row + 1))
        else:
            # This may be a local binding, import or indirect reference.
            return None
    return matches[0] if called and len(matches) == 1 else None


def called_definition(content, anchor, symbol):
    ext = PurePosixPath(anchor["path"]).suffix.lower()
    lines = content.split("\n")
    shown = anchor["text"].split("\n")

    def visible(line, column, name):
        offset = line - anchor["start"]
        if line > anchor["end"] or not 0 <= offset < len(shown):
            return False
        prefix = lines[line - 1].encode()[:column + len(name.encode())]
        return shown[offset].encode().startswith(prefix)

    if ext == ".py":
        span = _python(content, symbol, visible)
    elif ext in (".go", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
        span = _tree(content, ext, symbol, visible)
    else:
        return None
    if not span:
        return None
    start, end = span
    # Keep citation bounds honest. Long functions can be continued with read_file.
    excerpt, length = [], 0
    for line in lines[start - 1:end]:
        length += len(line) + bool(excerpt)
        if length > MAX_SOURCE_CHARS or len(excerpt) == 100:
            break
        excerpt.append(line)
    if excerpt:
        return dict(path=anchor["path"], start=start, end=start + len(excerpt) - 1, text="\n".join(excerpt))


def already_visible(candidate, sources):
    for source in sources:
        if source["path"] != candidate["path"] or not source["start"] <= candidate["start"] <= candidate["end"] <= source["end"]:
            continue
        offset = candidate["start"] - source["start"]
        lines = source["text"].split("\n")[offset:offset + candidate["end"] - candidate["start"] + 1]
        if "\n".join(lines) == candidate["text"]:
            return True
    return False
