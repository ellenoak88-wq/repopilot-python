"""Locate runnable entry points without importing or executing repository code."""
import ast
import json
import re
import tomllib


def entry_points(by_path):
    """Yield (implementation, definition line, declaration, declaration line) in evidence order."""
    manifest = by_path.get("pyproject.toml")
    if manifest:
        try:
            project = tomllib.loads(manifest["content"]).get("project", {})
        except tomllib.TOMLDecodeError:
            project = {}
        scripts = project.get("scripts") if isinstance(project, dict) else None
        for name, target in scripts.items() if isinstance(scripts, dict) else ():
            if not isinstance(target, str):
                continue
            module, _, symbol = target.partition(":")
            if not all(part.isidentifier() for part in module.split(".")) or not symbol.isidentifier():
                continue
            stem = module.replace(".", "/")
            for path in (stem + ".py", stem + "/__init__.py", "src/" + stem + ".py", "src/" + stem + "/__init__.py"):
                impl = by_path.get(path)
                if not impl:
                    continue
                try:
                    nodes = ast.parse(impl["content"]).body
                except (SyntaxError, ValueError):
                    continue
                node = next((n for n in nodes if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == symbol), None)
                declaration = next((i for i, line in enumerate(manifest["content"].splitlines(), 1)
                                    if re.search(r"^\s*[\"']?" + re.escape(name) + r"[\"']?\s*=", line) and target in line), None)
                if node and declaration:
                    yield impl, node.lineno, manifest, declaration
                    break

    manifest = by_path.get("package.json")
    if manifest:
        try:
            package = json.loads(manifest["content"])
        except ValueError:
            package = {}
        if isinstance(package, dict):
            bins = package.get("bin")
            paths = list(bins.values()) if isinstance(bins, dict) else [bins]
            scripts = package.get("scripts")
            start = scripts.get("start") if isinstance(scripts, dict) else None
            command = re.fullmatch(r"\s*node\s+([\w./@-]+)\s*", start or "") if isinstance(start, str) else None
            if command:
                paths.append(command[1])
            for path in paths:
                if isinstance(path, str) and (impl := by_path.get(path.removeprefix("./"))):
                    line = next((i for i, s in enumerate(manifest["content"].splitlines(), 1)
                                 if json.dumps(path) in s or (command and path == command[1] and json.dumps(start) in s)), None)
                    if line:
                        yield impl, 1, manifest, line


def documented_entry(by_path, readme):
    """Read an explicit Python or Node invocation from the root guide as a fallback."""
    if readme:
        in_setup = False
        for i, line in enumerate(readme["content"].splitlines(), 1):
            if re.match(r"^#{1,6}\s", line):
                in_setup = bool(re.search(r"start|setup|install|usage|running|启动|安装|运行", line, re.I))
            if not in_setup and not re.search(r"\b(?:launch|start|serve)\b|启动", line, re.I):
                continue
            match = re.search(r"(?:^\s*\$?\s*|`)(?:python3?|node)\s+(?:(-m)\s+)?([\w./-]+)(?=[`\s]|$)", line)
            if match:
                target = match[2].removeprefix("./")
                paths = [target] if not match[1] else [target.replace(".", "/") + ending for ending in (".py", "/__main__.py")]
                for path in paths:
                    if path in by_path:
                        return by_path[path], 1, readme, i
    return None
