"""Identify the RepoPilot release that produced a stored result."""
import os
import tomllib
from functools import cache
from pathlib import Path


@cache
def app_release() -> str:
    configured = os.environ.get("REPOPILOT_RELEASE", "").strip()
    if configured:
        return configured
    with Path(__file__).resolve().parents[1].joinpath("pyproject.toml").open("rb") as metadata:
        return tomllib.load(metadata)["project"]["version"]
