"""Build an offline Serena index for an imported repository. No runtime toolchain required in chat."""
import argparse
import json
import os
from pathlib import Path
from .database import read_snapshot
import subprocess
import tempfile

from .completion import SCHEMA
from .serena_languages import SUFFIXES, index_path
from .store import index_version


def extract(files, python, language="go"):
    # Use generated paths: untrusted repo paths never become OS paths or tool arguments.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)/'src'
        root.mkdir()
        if language == "go":
            (root/'go.mod').write_text('module example.invalid/bench\n\ngo 1.23\n',encoding='utf8')
        paths = {}
        for i,(p,text) in enumerate(sorted(files.items())):
            suffix = Path(p).suffix.lower()
            if suffix not in SUFFIXES[language]:
                continue
            rel = f'p{i}/code{suffix}'
            target = root/rel
            target.parent.mkdir()
            target.write_bytes(text.encode('utf8'))
            paths[rel] = p
        if not paths:
            return []
        dest = Path(tmp)/'out.json'
        env = {**os.environ,'GOPROXY':'off','GOSUMDB':'off','GOTOOLCHAIN':'local','GOWORK':'off',
               'CGO_ENABLED':'0','GOTELEMETRY':'off'}
        subprocess.run([python,'-B',str(Path(__file__).with_name('serena_worker.py')),str(root),str(dest),'--language',language],
                       env=env,check=True,timeout=900)
        index = json.loads(dest.read_bytes())
        if index['processedFiles'] != len(paths) or index['serena']!='2.1.0':
            raise ValueError('Incomplete index or unsupported Serena version')
        return [{**s,'path':paths[s['path']]} for s in index['symbols']]


def build(data_dir, repo, python, languages=tuple(SUFFIXES), *, snapshot=None):
    with read_snapshot(snapshot) as db:
        row=db.execute('SELECT metadata FROM repositories WHERE id=?',(repo,)).fetchone()
        if not row:
            raise ValueError('Repository not imported')
        meta=json.loads(row[0])
        files=dict(db.execute('SELECT path,content FROM files WHERE repo=?',(repo,)))
    version=index_version(meta['sha'],[dict(path=p,content=t) for p,t in files.items()])
    if version!=meta['indexVersion']:
        raise ValueError('Repository snapshot mismatch')
    folder = data_dir / "serena"
    folder.mkdir(parents=True, exist_ok=True)
    extensions = {Path(p).suffix.lower() for p in files}
    failures = []
    for language in dict.fromkeys(languages):
        if extensions.isdisjoint(SUFFIXES[language]):
            continue
        try:
            symbols = extract(files, python, language)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            failures.append(f"{language}: {exc}")
            continue
        path = index_path(folder, version, language)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=folder, delete=False) as f:
            json.dump(dict(schema=SCHEMA, indexVersion=version, repo=repo, symbols=symbols), f)
        os.replace(f.name, path)
        print(f"{repo} {language}: {len(symbols)} symbols -> {path}", flush=True)
    if failures:
        raise RuntimeError("Serena index failed: " + "; ".join(failures))


if __name__=='__main__':
    from dotenv import load_dotenv
    load_dotenv()
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('repo')
    p.add_argument('--sqlite-snapshot', type=Path, help='Explicit archived SQLite corpus instead of PostgreSQL')
    p.add_argument('--python',required=True,help='Interpreter with serena-agent==2.1.0')
    p.add_argument('--data-dir',type=Path,default=Path(os.getenv('DATA_DIR','data')))
    p.add_argument("--languages", choices=SUFFIXES, nargs="+", default=tuple(SUFFIXES))
    args=p.parse_args()
    build(args.data_dir,args.repo,args.python,args.languages,snapshot=args.sqlite_snapshot)
