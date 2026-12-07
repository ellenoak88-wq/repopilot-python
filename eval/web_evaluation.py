"""Background launcher for the repository's offline retrieval benchmark."""
import asyncio
import hashlib
import json
import logging
import os
import sys

from contextlib import suppress
from pathlib import Path

from repopilot.chunking import CHUNKER_VERSION


from psycopg.conninfo import make_conninfo

from repopilot.workspace import active, schema_name


ROOT = Path(__file__).resolve().parent.parent


class Evaluation:
    def __init__(self, store):
        self.data_dir = store.data_dir
        self.filename = store.filename
        folder = Path(os.environ.get("REPOPILOT_EVAL_DIR") or ROOT / "eval")
        self.snapshot = {}
        self.digest = None
        try:
            manifest = json.loads((folder / "loopforge.snapshot.json").read_text(encoding="utf-8"))
            if all(isinstance(manifest.get(k), str) for k in ("repo", "repo_sha", "index_version")):
                self.digest = hashlib.sha256((folder / "loopforge.jsonl").read_bytes()).hexdigest()
                self.snapshot = manifest
        except (OSError, ValueError, AttributeError):
            logging.getLogger(__name__).warning("无法加载检索评测数据集，项目问答仍可使用。")
        self.job = None
        self.task = None

    def report(self, split):
        if split not in ("dev", "test"):
            raise ValueError("评测划分必须为 dev 或 test。")
        if self.data_dir is None:
            raise ValueError("评测需要持久化项目数据库。")
        return self.data_dir / "evaluations" / f"loopforge-{split}-compare.json"

    def supports(self, repo):
        return repo["id"] == self.snapshot.get("repo")

    def has_report(self, split):
        if self.data_dir is None:
            return False
        try:
            saved = json.loads(self.report(split).read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return False
        return (isinstance(saved, dict) and saved.get("split") == split
                and (not self.snapshot.get("target_chunker") or saved.get("chunkerVersion") in (self.snapshot["target_chunker"], CHUNKER_VERSION))
                and saved.get("snapshot") == self.snapshot and saved.get("datasetSha256") == self.digest)

    def matches(self, repo):
        return (repo["sha"], repo["indexVersion"]) == (self.snapshot["repo_sha"], self.snapshot["index_version"])

    def status(self, repo):
        if not self.supports(repo):
            return None
        return dict(matched=self.matches(repo), job=self.job,
                    reports=[split for split in ("dev", "test") if self.has_report(split)])

    def start(self, repo, split, post_search=False):
        if type(post_search) is not bool:
            raise ValueError("补搜评测选项必须是布尔值。")
        output = self.report(split)
        if not self.supports(repo) or not self.matches(repo):
            raise ValueError("当前项目快照与评测数据集不符。")
        if self.task and not self.task.done():
            raise RuntimeError("已有评测正在运行。")
        self.job = dict(split=split, postSearch=post_search, state="running", message="正在准备评测快照…")
        self.task = asyncio.create_task(self._run(self.job, output))
        return self.job

    async def _run(self, job, output):
        process = None
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        if owner := active.get():
            # Explicit DSN options override PGOPTIONS. Pin the child's DSN as well.
            env["DATABASE_URL"] = make_conninfo(env.get("DATABASE_URL") or "",
                                                options="-csearch_path=" + schema_name(owner))
            self.data_dir.mkdir(parents=True, exist_ok=True)
            env["DATA_DIR"] = str(self.data_dir)
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "eval.run_loopforge", *(["--db", str(self.filename)] if self.filename else []), "--mode", "compare",
                *(["--post-search"] if job["postSearch"] else []), "--split", job["split"], "--output", str(output), cwd=ROOT,
                env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            error = "评测失败，请检查索引状态与数据目录。"
            assert process.stdout is not None  # Created with stdout=PIPE above.
            async for raw in process.stdout:
                line = raw.decode("utf-8", errors="replace").strip()
                if line.startswith(("bm25 · ", "hybrid · ", "post-search · ")):
                    job["message"] = line
                elif line.startswith("评测失败："):
                    error = line if job["split"] == "dev" else "保留集评测失败，请检查快照、标注与向量索引。"
            if await process.wait():
                job.update(state="error", message=error)
            else:
                job.update(state="done", message="评测完成，报告已保存。")
        except OSError:
            job.update(state="error", message="无法启动评测进程或写入报告。")
        finally:
            if process and process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
