"""Bind SQL connections and generated files to the authenticated owner's workspace."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import UUID
import os

active: ContextVar[str | None] = ContextVar("workspace", default=None)


def schema_name(owner):
    """Return a SQL-safe, stable schema name for a server-assigned account UUID."""
    return "rp_user_" + UUID(owner).hex


@contextmanager
def workspace(owner):
    """Propagate ownership to async tasks and asyncio.to_thread without modifying process-wide settings."""
    if owner is not None:
        schema_name(owner)
    token = active.set(owner)
    try:
        yield
    finally:
        active.reset(token)


def data_directory():
    """Locate private indexes and reports separately from the shared model cache."""
    root = Path(os.getenv("DATA_DIR", str(Path(__file__).resolve().parent.parent / "data")))
    owner = active.get()
    return root / "workspaces" / schema_name(owner) if owner else root
