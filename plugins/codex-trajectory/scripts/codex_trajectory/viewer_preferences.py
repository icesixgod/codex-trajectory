"""Persist the viewer's explicit full-detail opt-in without storing task data."""

from __future__ import annotations

from pathlib import Path

from .filesystem import read_private_json, write_private_json
from .sessions import codex_home

MAX_PREFERENCE_BYTES = 512


def preferences_path() -> Path:
    """Return a plugin-owned setting shared by panels using the same Codex home."""
    return codex_home() / "codex-trajectory" / "viewer-preferences-v1.json"


def default_full_details() -> bool:
    """Missing, malformed, unreadable, or linked settings retain safe summaries."""
    value = read_private_json(preferences_path(), MAX_PREFERENCE_BYTES)
    return (
        isinstance(value, dict)
        and set(value) == {"schemaVersion", "defaultFullDetails"}
        and type(value["schemaVersion"]) is int
        and value["schemaVersion"] == 1
        and value["defaultFullDetails"] is True
    )


def set_default_full_details(enabled: bool) -> None:
    """Atomically save only the opt-in flag, with private file permissions."""
    if not isinstance(enabled, bool):
        raise ValueError("defaultFullDetails must be a boolean.")
    write_private_json(
        preferences_path(),
        {"schemaVersion": 1, "defaultFullDetails": enabled},
        MAX_PREFERENCE_BYTES,
    )
