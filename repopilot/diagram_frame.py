"""Serve an isolated, offline renderer for diagrams in Markdown answers."""
from base64 import b64encode
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from fastapi.responses import HTMLResponse


@lru_cache(maxsize=1)
def _frame_document():
    """Bundle the two trusted scripts once so an opaque frame never needs session cookies."""
    public = Path(__file__).resolve().parent.parent / "public"
    scripts = [(public / path).read_text("utf-8") for path in ("vendor/mermaid.tiny.js", "diagram-frame.js")]
    hashes = " ".join("'sha256-" + b64encode(sha256(js.encode()).digest()).decode() + "'" for js in scripts)
    policy = (f"default-src 'none'; script-src {hashes}; style-src 'unsafe-inline'; img-src data:; "
              "frame-ancestors 'self'; sandbox allow-scripts; form-action 'none'; base-uri 'none'")
    html = '<!doctype html><meta charset="utf-8"><title>Mermaid</title><body>' + "".join(
        f"<script>{js}</script>" for js in scripts)
    return html, policy


def diagram_frame():
    """Return the static rendering document with a CSP confined to this frame."""
    html, policy = _frame_document()
    return HTMLResponse(html, headers={"Content-Security-Policy": policy})
