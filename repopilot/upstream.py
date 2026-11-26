"""Observe the default branch without changing the imported repository."""
import os
import re

import httpx

from .github import parse_repo
from .store import now


async def check_upstream(store, repo_id, transport=None):
    repo = store.get(repo_id)
    if not repo or repo.get("demo"):
        return "skipped"
    repo_id = parse_repo(repo_id)
    version = repo["indexVersion"]
    previous = store._one("SELECT * FROM upstream_checks WHERE repo=? AND version=?", (repo_id, version)) or {}
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "RepoPilot"}
    if token := os.getenv("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    if previous.get("etag") and previous.get("remote_sha"):
        headers["If-None-Match"] = previous["etag"]
    remote, etag = previous.get("remote_sha"), previous.get("etag")
    started = now()
    error = ""
    try:
        async with httpx.AsyncClient(timeout=20, transport=transport) as client:
            # Without a sha filter GitHub lists the current default branch.
            response = await client.get(f"https://api.github.com/repos/{repo_id}/commits",
                                        params={"per_page": 1}, headers=headers)
            if response.status_code != 304 or not remote:
                response.raise_for_status()
                commits = response.json()
                candidate = commits[0]["sha"] if isinstance(commits, list) and commits else ""
                if not isinstance(candidate, str) or not re.fullmatch("[0-9a-f]{40}", candidate):
                    raise ValueError("GitHub 返回的提交信息无效")
                remote, etag = candidate, response.headers.get("etag")
    except httpx.HTTPStatusError as exc:
        error = f"GitHub HTTP {exc.response.status_code}"
    except (httpx.RequestError, ValueError, KeyError, TypeError):
        error = "无法读取 GitHub 提交"
    # A check started before a manual sync or deletion must not overwrite the new snapshot's state.
    with store.db:
        store.db.execute(f"""INSERT INTO upstream_checks(repo,version,remote_sha,etag,checked_at,error)
        SELECT id,?,?,?,?,? FROM repositories WHERE id=? AND {store.field('metadata','indexVersion')}=?
        ON CONFLICT(repo) DO UPDATE SET version=excluded.version, remote_sha=excluded.remote_sha,
        etag=excluded.etag, checked_at=excluded.checked_at, error=excluded.error
        WHERE upstream_checks.checked_at <= excluded.checked_at""",
        (version, remote, etag, started, error, repo_id, version))
    if error:
        raise RuntimeError(error)
    return "updated" if remote != repo["sha"] else "current"


def add_upstream_status(store, repos):
    rows = {r["repo"]: r for r in store.db.execute("SELECT * FROM upstream_checks").fetchall()}
    for repo in repos:
        row = rows.get(repo["id"])
        if row and row["version"] == repo["indexVersion"]:
            repo["upstream"] = dict(available=bool(row["remote_sha"] and row["remote_sha"] != repo["sha"]),
                                    remoteSha=row["remote_sha"], checkedAt=row["checked_at"], error=row["error"])
    return repos
