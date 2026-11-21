"""Extract citable callable declarations with Serena's optional SolidLSP backend."""
import argparse
from importlib.metadata import version
import json
from pathlib import Path
import subprocess

from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings


def extract(root, language="go"):
    root = root.resolve()
    server = SolidLanguageServer.create(LanguageServerConfig(LanguageServerId(language)), str(root),
        solidlsp_settings=SolidLSPSettings(project_data_path=str(root/".solidlsp")))
    paths = sorted(root.rglob("*.go")) if language == "go" else sorted(root.glob("p*/code.*"))
    symbols = []
    server.start()
    try:
        for file in paths:
            path = file.relative_to(root).as_posix()
            tree = server.request_document_symbols(path)
            stack = [(sym, "") for sym in reversed(tree.root_symbols)]
            while stack:
                sym, parent = stack.pop()
                kind, name = int(sym["kind"]), sym["name"]
                scope = ".".join(filter(None, (parent, name)))
                container = scope if kind in (2, 3, 5, 6, 10, 11, 12, 23) else parent
                stack.extend((child, container) for child in reversed(sym.get("children", [])))
                span = sym.get("range")
                if span is None or kind not in (6, 9, 12):
                    continue
                start, end = span["start"], span["end"]
                symbols.append(dict(path=path, name=name if language == "go" else scope,
                    start=start["line"]+1, end=end["line"]+int(end["character"] > 0)))
    finally:
        server.stop()
    result = dict(serena=version("serena-agent"), language=language, processedFiles=len(paths), symbols=symbols)
    if language == "go":
        result.update(go=subprocess.check_output(["go", "version"], text=True).strip(),
                      gopls=subprocess.check_output(["gopls", "version"], text=True).strip())
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--language", choices=("go", "python", "typescript"), default="go")
    args = p.parse_args()
    args.output.write_text(json.dumps(extract(args.root, args.language)), encoding="utf8")
