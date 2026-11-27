"""Local per-track ASR evidence; no network, no export, no inferred identities."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import tempfile
from pathlib import Path

SIDECAR = "meeting.segments.json"
VERSION = 1


def atomic_bytes(path, data, *, replace=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".mt-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if replace:
            os.replace(tmp, path)
        else:
            os.link(tmp, path)  # atomic no-clobber publication on the same filesystem
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def atomic_json(path, value, *, replace=True):
    atomic_bytes(path, canonical(value) + b"\n", replace=replace)


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def utc_millis(value):
    if value is None:
        return None
    try:
        date = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if date.tzinfo is None:
            return None  # never guess legacy local timezone
        return round(date.timestamp() * 1000)
    except (ValueError, TypeError, OverflowError):
        return None


def millis(value):
    val = float(value) * 1000
    if not math.isfinite(val):
        raise ValueError("non-finite time")
    return round(val)


def from_rows(role, media, rows, offset=0.0, duration=None):
    """Rows use raw track-relative seconds. Offset maps the track to the capture epoch.

    Keep exact start/end values *before* speaker labeling, time stretching,
    echo filtering, or LLM postprocessing. Never fabricate time for untimed ASR.
    """
    off = millis(offset)
    segments = []
    untimed = 0
    for i, (start, end, _who, text) in enumerate(rows):
        if not str(text).strip():
            continue
        if start is None or end is None:
            untimed += 1
            continue
        try:
            a, b = millis(start), millis(end)
        except (ValueError, TypeError, OverflowError):
            untimed += 1
            continue
        if a < 0 or b < a:
            untimed += 1
            continue
        if duration is not None and b > millis(duration) + 1000:
            untimed += 1
            continue
        segments.append({"id": f"{role}-{i:06d}", "start_ms": a + off,
                         "end_ms": b + off, "text": str(text).strip()})
    estimated = max((x["end_ms"] - off for x in segments), default=0)
    return {"role": role, "media": Path(media).name, "offset_ms": off,
            "duration_ms": max(estimated, millis(duration) if duration is not None else 0),
            "untimed": untimed, "segments": segments}


def write_session(session, tracks, engine, language, metadata=None):
    """Persist sidecar only next to explicitly transcribed local session."""
    if not tracks:
        return None
    session = Path(session)
    if metadata is None:
        try:
            metadata = json.loads((session / "session.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    start = utc_millis(metadata.get("started_utc") or metadata.get("started"))
    duration = max((t["offset_ms"] + t["duration_ms"] for t in tracks), default=0)
    # Recorder ID is stable through ASR reruns. Legacy recordings get a stable
    # opaque ID derived from local path and metadata; the path itself is never exported.
    capture = str(metadata.get("capture_id") or "")
    if len(capture) != 32 or any(c not in "0123456789abcdef" for c in capture):
        capture = hashlib.sha256(canonical([str(session.resolve()), start])).hexdigest()[:32]
    payload = {"schema": VERSION, "capture_id": capture, "started_utc_ms": start,
               "clock_uncertainty_ms": metadata.get("clock_uncertainty_ms"),
               "duration_ms": duration, "engine": str(engine), "language": str(language),
               "stitched_legacy": bool(metadata.get("segments")),
               "tracks": tracks}
    room = metadata.get("meeting_room_id")
    if room is not None:
        if not isinstance(room,str) or len(room)!=32 or any(c not in "0123456789abcdef" for c in room):
            raise ValueError("Invalid binding to a meeting room")
        payload["meeting_room_id"] = room
    path = session / SIDECAR
    atomic_json(path, payload)
    return path
