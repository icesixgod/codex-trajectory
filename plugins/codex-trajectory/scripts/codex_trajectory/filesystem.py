"""Shared filesystem checks for local logs and plugin-owned cache files."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from .json_support import strict_json_loads


def is_link_or_reparse_point(file_stat: os.stat_result) -> bool:
    """Treat Windows junctions and other reparse points as links."""
    return stat.S_ISLNK(file_stat.st_mode) or bool(
        getattr(file_stat, "st_file_attributes", 0) & 0x400
    )


def linked_state_path(path: Path) -> bool:
    """Reject links and unreadable state paths while allowing absent files."""
    try:
        return is_link_or_reparse_point(path.lstat())
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _regular_unlinked(value: os.stat_result) -> bool:
    return (
        stat.S_ISREG(value.st_mode) and not is_link_or_reparse_point(value) and value.st_nlink == 1
    )


def read_private_json(path: Path, max_bytes: int) -> Any:
    """Read bounded plugin state, treating unsafe files or invalid JSON as absent."""
    if linked_state_path(path.parent):
        return None
    try:
        expected = path.lstat()
        if not _regular_unlinked(expected) or expected.st_size > max_bytes:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not _regular_unlinked(opened) or (opened.st_dev, opened.st_ino) != (
                expected.st_dev,
                expected.st_ino,
            ):
                return None
            raw = stream.read(max_bytes + 1)
            current = path.lstat()
            if not _regular_unlinked(current) or (current.st_dev, current.st_ino) != (
                opened.st_dev,
                opened.st_ino,
            ):
                return None
        if len(raw) > max_bytes:
            return None
        return strict_json_loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def write_private_json(path: Path, value: dict[str, Any], max_bytes: int) -> None:
    """Atomically replace a regular plugin-owned state file with private permissions."""
    directory = path.parent
    if linked_state_path(directory):
        raise OSError("Refusing a linked plugin state directory.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if linked_state_path(directory):
        raise OSError("Refusing a linked plugin state directory.")
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None and not _regular_unlinked(existing):
        raise OSError("Refusing linked or non-regular plugin state.")
    encoded = json.dumps(value, sort_keys=True) + "\n"
    if len(encoded) > max_bytes:
        raise ValueError("Plugin state exceeds its size limit.")
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=directory)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        with suppress(OSError):
            temporary.unlink()
