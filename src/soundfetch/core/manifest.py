"""Append-only JSONL manifest — search output, checkpoint, resume log, dataset index.

One JSON object per line. The effective record for a sound is the last line
with a given (provider, provider_id), so re-searching or re-downloading never
rewrites the file: it just appends a newer line.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Iterator


def append_record(path: Path, record: dict[str, Any]) -> None:
    """Append one record as a JSON line (creating the file if needed).

    If a previous append was interrupted and left a last line without a
    trailing newline, a newline is written first so the new record starts on
    its own line; the torn fragment stays skipped by the readers.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    with open(path, "a+b") as fh:
        fh.seek(0, 2)
        if fh.tell() > 0:
            fh.seek(-1, 2)
            if fh.read(1) != b"\n":
                line = "\n" + line
        fh.write(line.encode("utf-8"))


def read_records(path: Path) -> list[dict[str, Any]]:
    """Read every line; tolerate empty/missing files."""
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                # A torn last line from an interrupted append; ignore.
                continue
    return records


def latest_by_sound(records: Iterable[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Last-wins per (provider, provider_id)."""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        key = (record.get("provider", ""), str(record.get("provider_id", "")))
        latest[key] = record
    return latest


def iter_latest(path: Path) -> Iterator[dict[str, Any]]:
    """Yield the effective (latest) record for each sound in the manifest.

    Streams the file and keeps only the newest record per ``(provider,
    provider_id)``, so superseded lines (re-searches, re-downloads) never
    accumulate into a full object list before being dropped.
    """
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    if not path.exists():
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue  # torn last line from an interrupted append
            key = (record.get("provider", ""), str(record.get("provider_id", "")))
            latest[key] = record
    yield from latest.values()
