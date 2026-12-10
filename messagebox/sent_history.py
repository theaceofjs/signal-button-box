"""Bounded private history of voice messages the box sent.

The caps match the played (received) history.  A Blast keeps one recording
with every recipient it reached.  Recording history never blocks or retries a
send: callers treat any failure here as best effort.
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import time
from contextlib import contextmanager
from pathlib import Path

from messagebox.played_history import (
    MEDIA_BYTES_LIMIT,
    MEDIA_LIMIT,
    METADATA_LIMIT,
    RETENTION_SECONDS,
    _prune_locked,
    _read_json,
    _record_time,
    _wav_duration,
    _write_json,
)


TIME_KEY = "sent_at"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\.wav")


def sent_dir(outbox_dir: str | Path) -> Path:
    return Path(outbox_dir) / ".sent"


def _safe_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name) or ".." in name:
        raise ValueError("sent message name is invalid")
    return name


@contextmanager
def sent_history_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(directory / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _prune(directory: Path, now: float) -> None:
    _prune_locked(
        directory,
        now=now,
        metadata_limit=METADATA_LIMIT,
        media_limit=MEDIA_LIMIT,
        retention_seconds=RETENTION_SECONDS,
        media_bytes_limit=MEDIA_BYTES_LIMIT,
        time_key=TIME_KEY,
    )


def _link_or_copy(source: Path, destination: Path) -> None:
    # A hard link costs no space and leaves the outbox copy untouched until
    # the job completes, so a crash here never loses an uncertain job's audio.
    temporary = destination.with_name(destination.name + ".part")
    temporary.unlink(missing_ok=True)
    try:
        os.link(source, temporary)
    except OSError:
        shutil.copyfile(source, temporary)
    os.replace(temporary, destination)


def record_sent(
    outbox_dir: str | Path,
    audio_path: str | Path,
    recipient: str,
    *,
    entry_id: str,
    flow: str,
    sent_at: float | None = None,
) -> Path:
    """Keep one sent recording; repeat calls for an entry add recipients."""
    directory = sent_dir(outbox_dir)
    name = _safe_name(f"{entry_id}.wav")
    destination = directory / name
    metadata_path = Path(f"{destination}.json")
    now = time.time() if sent_at is None else float(sent_at)
    with sent_history_lock(directory):
        document = _read_json(metadata_path)
        if not document:
            _link_or_copy(Path(audio_path), destination)
            document = {"version": 1, "flow": flow, TIME_KEY: now, "recipients": []}
            duration = _wav_duration(destination)
            if duration is not None:
                document["duration_s"] = duration
        recipients = document.get("recipients")
        if not isinstance(recipients, list):
            recipients = []
        if recipient not in recipients:
            recipients.append(recipient)
        document["recipients"] = recipients
        _write_json(metadata_path, document)
        _prune(directory, now)
    return destination


def list_sent_history(outbox_dir: str | Path, *, now: float | None = None) -> list[dict]:
    """Return retained sent records newest-first."""
    directory = sent_dir(outbox_dir)
    current = time.time() if now is None else now
    if not directory.is_dir():
        return []
    records = []
    with sent_history_lock(directory):
        _prune(directory, current)
        for metadata_path in directory.glob("*.wav.json"):
            name = metadata_path.name[:-5]
            try:
                _safe_name(name)
            except ValueError:
                continue
            metadata = _read_json(metadata_path)
            records.append(
                {
                    "file": name,
                    "sent_at": _record_time(metadata_path, metadata, TIME_KEY),
                    "available": (directory / name).is_file(),
                    "metadata": metadata,
                }
            )
    return sorted(records, key=lambda item: item["sent_at"], reverse=True)[:METADATA_LIMIT]


def read_sent_file(outbox_dir: str | Path, name: str, *, now: float | None = None) -> bytes:
    """Read retained sent media while enforcing the retention boundary."""
    directory = sent_dir(outbox_dir)
    name = _safe_name(name)
    current = time.time() if now is None else now
    with sent_history_lock(directory):
        metadata_path = Path(f"{directory / name}.json")
        metadata = _read_json(metadata_path)
        media = directory / name
        if not metadata or _record_time(metadata_path, metadata, TIME_KEY) < current - RETENTION_SECONDS:
            metadata_path.unlink(missing_ok=True)
            media.unlink(missing_ok=True)
            raise FileNotFoundError(media)
        if not media.is_file():
            raise FileNotFoundError(media)
        return media.read_bytes()
