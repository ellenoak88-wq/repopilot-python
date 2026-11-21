"""Snapshot symbol indexes supported by the offline document-symbol worker."""
from pathlib import Path

SUFFIXES = {
    "go": {".go"},
    "python": {".py"},
    "typescript": {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"},
}


def index_path(folder, version, language):
    # Keep the original Go filename so existing offline indexes remain usable.
    suffix = "" if language == "go" else "." + language
    return Path(folder) / f"{version}{suffix}.json"
