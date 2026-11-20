"""Extract Go declarations with the actual Serena SolidLSP backend (optional environment)."""
import argparse
from importlib.metadata import version
import json
from pathlib import Path
import subprocess

from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings


def extract(root):
    root = root.resolve()
    server = SolidLanguageServer.create(LanguageServerConfig(LanguageServerId.GO), str(root),
                                       solidlsp_settings=SolidLSPSettings(project_data_path=str(root/'.solidlsp')))
    paths = sorted(p for p in root.rglob('*.go') if p.is_file())
    symbols = []
    server.start()
    try:
        for file in paths:
            path = file.relative_to(root).as_posix()
            for sym in server.request_document_symbols(path).iter_symbols():
                if int(sym['kind']) not in (6,12):  # LSP Method, Function
                    continue
                span = sym.get('range')
                if span is None:
                    continue  # Only full declaration ranges can extend source citations.
                start, end = span['start'], span['end']
                symbols.append(dict(path=path, name=sym['name'], start=start['line']+1,
                                    end=end['line']+int(end['character']>0)))
    finally:
        server.stop()
    return dict(serena=version('serena-agent'), go=subprocess.check_output(['go','version'],text=True).strip(),
                gopls=subprocess.check_output(['gopls','version'],text=True).strip(),
                processedFiles=len(paths), symbols=symbols)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('root',type=Path)
    p.add_argument('output',type=Path)
    args=p.parse_args()
    args.output.write_text(json.dumps(extract(args.root)),encoding='utf8')
