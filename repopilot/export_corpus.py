"""Export only one repository and its active vectors for offline benchmark tools."""
import argparse
from contextlib import closing
from pathlib import Path

from .database import Postgres, read_snapshot
from .store import Store
from .hybrid import HybridRetrieval, DOCUMENT_TYPES
from .document_index import DocumentIndexes


def copy_postgres_corpus(dest, repo_id, include_vectors=True):
    queries = [
        ('repositories', 'id,metadata', 'FROM repositories WHERE id=?'),
        ('files', 'repo,path,content', 'FROM files WHERE repo=?'),
    ]
    if include_vectors:
        queries += [
            ('vector_indexes', 'repo,fingerprint,model,chunk_count,vector_count,built_at,payload', 'FROM vector_indexes WHERE repo=?'),
            ('vector_batches', 'b.repo,b.generation,b.seq,b.owners,b.vectors',
             "FROM vector_batches b JOIN vector_indexes i ON i.repo=b.repo AND i.payload::json ->> 'generation'=b.generation WHERE b.repo=?"),
        ]
    with read_snapshot() as db, dest:
        assert isinstance(db, Postgres)
        if include_vectors and db.execute("SELECT 1 WHERE to_regclass('routed_vector_indexes') IS NOT NULL").fetchone():
            queries += [(table.replace('vector_', 'routed_vector_'), cols, where.replace('vector_', 'routed_vector_'))
                        for table, cols, where in queries if table.startswith('vector_')]
        if include_vectors and db.execute("SELECT 1 WHERE to_regclass('document_permissions') IS NOT NULL").fetchone():
            if db.execute("SELECT 1 FROM document_permissions WHERE repo=? LIMIT 1", (repo_id,)).fetchone():
                DocumentIndexes.ensure_schema(dest)
                queries = queries[:2] + [('document_permissions','repo,kind,version,model,files,enabled,state',
                                          'FROM document_permissions WHERE repo=?')]
                for kind, in db.execute("SELECT kind FROM document_permissions WHERE repo=? AND enabled=1 AND state='ready'", (repo_id,)):
                    if kind in DOCUMENT_TYPES:
                        ix, batches = f'doc_{kind}_indexes', f'doc_{kind}_batches'
                        queries.extend([(ix,'repo,fingerprint,model,chunk_count,vector_count,built_at,payload',f'FROM {ix} WHERE repo=?'),
                                        (batches,'b.repo,b.generation,b.seq,b.owners,b.vectors',
                                         f"FROM {batches} b JOIN {ix} i ON i.repo=b.repo AND i.payload::json ->> 'generation'=b.generation WHERE b.repo=?")])
        for table, cols, where in queries:
            rows = db.iter_batches(f'SELECT {cols} {where}', (repo_id,))
            dest.executemany(f"INSERT INTO {table} VALUES ({','.join(['?']*len(cols.split(',')))})", rows)
        if not dest.execute('SELECT 1 FROM repositories WHERE id=?', (repo_id,)).fetchone():
            raise ValueError('找不到需要导出的仓库。')


def main():
    from dotenv import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo')
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    with args.output.open('xb'):
        pass
    try:
        with closing(Store(args.output)) as store:
            DocumentIndexes(HybridRetrieval(store, None))
            copy_postgres_corpus(store.db, args.repo)
    except BaseException:
        args.output.unlink(missing_ok=True)
        raise


if __name__ == '__main__':
    main()
