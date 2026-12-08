"""Read and delete previously saved topics and their immutable evidence snapshots."""
import json


class WikiConflict(ValueError):
    pass


class Wiki:
    def __init__(self, store):
        self.store = store
        store.db.executescript(f"""
            CREATE TABLE IF NOT EXISTS wiki_pages (
                id TEXT PRIMARY KEY, repo TEXT NOT NULL, title TEXT NOT NULL,
                title_key TEXT NOT NULL, revision INTEGER NOT NULL, updated_at TEXT NOT NULL{store.order_column},
                UNIQUE(repo, title_key)
            );
            CREATE TABLE IF NOT EXISTS wiki_entries (
                repo TEXT NOT NULL, page_id TEXT NOT NULL, revision INTEGER NOT NULL,
                origin_key TEXT NOT NULL, snapshot TEXT NOT NULL,
                PRIMARY KEY(page_id, revision), UNIQUE(page_id, origin_key)
            );
        """)

    def pages(self, repo):
        return [dict(row) for row in self.store.db.execute("""
            SELECT id, title, revision, updated_at AS "updatedAt" FROM wiki_pages
            WHERE repo=? ORDER BY updated_at DESC, rowid DESC
        """, (repo,))]

    def _page(self, repo, page_id):
        if not isinstance(page_id, str):
            raise ValueError("请选择专题页。")
        page = self.store._one("""
            SELECT id, title, revision, updated_at AS "updatedAt" FROM wiki_pages WHERE repo=? AND id=?
        """, (repo, page_id))
        if not page:
            raise ValueError("该项目中找不到此专题页。")
        return page

    def detail(self, repo, page_id):
        page = self._page(repo["id"], page_id)
        entries = self.store.db.execute(f"""
            SELECT {self.store.without('snapshot','memoriesUsed')} FROM wiki_entries WHERE page_id=? AND repo=? ORDER BY revision
        """, (page_id, repo["id"]))
        return {**page, "entries": [json.loads(row[0]) for row in entries],
                "currentIndexVersion": repo["indexVersion"]}

    def delete(self, repo, page_id, revision):
        db = self.store.db
        with db:
            page = self._page(repo, page_id)
            if type(revision) is not int or revision != page["revision"]:
                raise WikiConflict("专题已更新，请重新打开后再删除。")
            db.execute("DELETE FROM wiki_entries WHERE repo=? AND page_id=?", (repo, page_id))
            db.execute("DELETE FROM wiki_pages WHERE repo=? AND id=?", (repo, page_id))
        return {"deleted": page_id}
