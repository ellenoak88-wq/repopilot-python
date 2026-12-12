"""Durable presentation snapshots, scoped to one run and independent of provider checkpoints."""
import hashlib
import json

from .execution_view import scrub

PART_LIMIT = 131072
PAGE_SIZE = 6000
DDL = """
CREATE TABLE IF NOT EXISTS trajectory_blobs (
    run_id TEXT NOT NULL REFERENCES chat_runs(id) ON DELETE CASCADE,
    digest TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(run_id,digest));
CREATE TABLE IF NOT EXISTS trajectory_steps (
    run_id TEXT NOT NULL REFERENCES chat_runs(id) ON DELETE CASCADE,
    step_id TEXT NOT NULL, ordinal BIGINT NOT NULL, summary TEXT NOT NULL,
    parts TEXT NOT NULL, PRIMARY KEY(run_id,step_id));
CREATE INDEX IF NOT EXISTS trajectory_run_order ON trajectory_steps(run_id,ordinal);
"""


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def part(tab, label, value, *, new=False, link=None):
    """Describe one display block; links refer only to steps belonging to this run."""
    return {"tab": tab, "label": label, "value": value, "new": new, "link": link}


class Trajectory:
    """Store immutable content once per run and stable ordered step summaries under the caller's lease."""
    def __init__(self, db):
        self.db = db

    def write(self, run_id, ordinal, now, event, parts):
        """Merge a start/end update in the caller's transaction; terminal repeats are idempotent."""
        step_id = event["stepId"]
        old = self.db.execute("SELECT summary,parts FROM trajectory_steps WHERE run_id=? AND step_id=?",
                              (run_id, step_id)).fetchone()
        summary, manifest = (json.loads(old[0]), json.loads(old[1])) if old else ({}, [])
        if summary.get("status") in {"done", "failed", "cancelled"}:
            return None
        safe_event = scrub(event)
        if not isinstance(safe_event, dict):
            raise ValueError("无效的执行事件。")
        summary = {"started": now, "order": ordinal, **summary, **safe_event}
        if event["status"] != "running":
            summary["ended"] = now
        else:
            summary.pop("ended", None)
        replaced = {p["tab"] for p in parts}
        manifest = [p for p in manifest if p["tab"] not in replaced]
        for block in parts:
            value = scrub(block["value"])
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
            text = text.replace(chr(0), "�")
            stored = text[:PART_LIMIT]
            digest = hashlib.sha256(stored.encode("utf-8", errors="replace")).hexdigest()
            self.db.execute("INSERT INTO trajectory_blobs VALUES (?,?,?) ON CONFLICT(run_id,digest) DO NOTHING",
                            (run_id, digest, stored))
            safe_metadata = scrub({k: v for k, v in block.items() if k != "value"})
            if not isinstance(safe_metadata, dict):
                raise ValueError("无效的执行记录。")
            manifest.append({**safe_metadata,
                             "digest": digest, "chars": len(text), "stored": len(stored)})
        self.db.execute("""INSERT INTO trajectory_steps VALUES (?,?,?,?,?) ON CONFLICT(run_id,step_id)
            DO UPDATE SET summary=excluded.summary,parts=excluded.parts""",
            (run_id, step_id, summary["order"], dump(summary), dump(manifest)))
        return summary

    def steps(self, run_id):
        """Return only row metadata; replay never loads prompt or repository bodies into the chat."""
        return [json.loads(s) for s, in self.db.execute(
            "SELECT summary FROM trajectory_steps WHERE run_id=? ORDER BY ordinal", (run_id,)).fetchall()]

    def detail(self, run_id, step_id, index=None, offset=0, ref=None):
        """Read the manifest or one page of a referenced block after session authorization."""
        row = self.db.execute("SELECT summary,parts FROM trajectory_steps WHERE run_id=? AND step_id=?",
                              (run_id, step_id)).fetchone()
        if not row:
            return None
        parts = json.loads(row[1])
        if index is None:
            return {"step": json.loads(row[0]), "parts": [{**{k: v for k, v in p.items() if k != "digest"}, "ref": p["digest"]} for p in parts]}
        if not 0 <= index < len(parts) or not 0 <= offset <= parts[index]["stored"]:
            return None
        p = parts[index]
        if ref is not None and ref != p["digest"]:
            return None
        body = self.db.execute("SELECT substr(body,?,?) FROM trajectory_blobs WHERE run_id=? AND digest=?",
                               (offset + 1, PAGE_SIZE, run_id, p["digest"])).fetchone()[0]
        end = offset + len(body)
        return {"text": body, "next": end if end < p["stored"] else None,
                "truncated": p["chars"] > p["stored"], "chars": p["chars"]}

    def interrupt(self, run_id, status, now, reason):
        """Close open steps when a run is paused, stopped or fails, preserving its last observable work."""
        changed = []
        for s in self.steps(run_id):
            if s["status"] == "running" or (s["status"] == "paused" and status != "paused"):
                s.update(status=status, ended=now, reason=scrub(reason))
                self.db.execute("UPDATE trajectory_steps SET summary=? WHERE run_id=? AND step_id=?",
                                (dump(s), run_id, s["stepId"]))
                changed.append({"type": "trajectory", "step": s})
        return changed


def message_parts(messages, first_new=0, calls=None, tab="input"):
    """Preserve wire order and visible tool-return text, linking each result to its actual call."""
    blocks = []
    for index, msg in enumerate(messages):
        role = msg.get("role", msg.get("type", "message"))
        if role == "reasoning":
            continue
        cid = msg.get("tool_call_id", msg.get("call_id"))
        label = {"system":"系统指令", "developer":"开发者指令", "user":"用户消息", "assistant":"助手消息",
                 "tool":"工具结果", "function_call_output":"工具结果", "function_call":"工具调用"}.get(role, role)
        content = msg.get("content", msg.get("output"))
        if role in {"tool", "function_call_output"} and isinstance(content, str):
            try:
                result = json.loads(content)
            except ValueError:
                result = None
            if isinstance(result, dict) and result.get("path") and result.get("id"):
                label = f"{result['id']} · {result['path']} · {result.get('start')}–{result.get('end')} 行"
            elif isinstance(result, dict) and result.get("error"):
                label = "工具错误或校验反馈"
        if isinstance(content, str):
            for prefix, title in (("会话轮次 ", "历史对话"),
                                  ("较早对话交接", "历史摘要"), ("以下旧对话摘要", "历史摘要"),
                                  ("上轮调查记录", "上轮调查"), ("已读源码", "压缩后保留的源码")):
                if content.startswith(prefix):
                    label = title
                    break
        refs = calls or {}
        link = refs.get((id(msg), cid), refs.get(cid))
        blocks.append(part(tab, f"{index + 1} · {label}", msg, new=index >= first_new, link=link))
    return blocks


def structured_observer(observer, parent, round_no):
    """Capture auxiliary summarization calls using only request messages and public response fields."""
    if observer is None:
        return None

    def notify(status, data):
        if status == "running":
            parts = message_parts(data.get("messages", data.get("input", [])))
            parts.append(part("settings", "请求参数", {k: v for k, v in data.items() if k not in {"messages", "input"}}))
        elif status == "received":
            status = "running"
            choices = data.get("choices") or []
            visible = ([c.get("message", {}).get("content") for c in choices] if choices else
                       [c for c in data.get("output", []) if c.get("type") == "message"])
            parts = [part("output", "模型输出", visible), part("metrics", "服务商用量", data.get("usage"))]
        elif status == "done":
            parts = []
        else:
            parts = [part("diagnostic", "请求异常", data)]
        observer(dict(stepId=parent + ":llm", kind="model", label="摘要模型请求", round=round_no,
                      status=status, parent=parent), parts)
    return notify
