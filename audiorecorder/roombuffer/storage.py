"""Local storage for room buffer segments, level logs and gap events."""

import contextlib
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import platformdirs

from audiorecorder.roombuffer.protocol import format_utc, parse_utc

BUFFER_DIR_ENV = "MEETING_RECORDER_BUFFER_DIR"
EVENTS_FILENAME = "events.jsonl"
LEVEL_STEP_SECONDS = 0.1
_SEGMENT_RE = re.compile(r"^room-(\d{8}T\d{6}Z)\.ogg$")


@dataclass(frozen=True)
class Segment:
    path: Path
    start: datetime
    seconds: float
    levels: Path

    @property
    def end(self) -> datetime:
        return self.start + timedelta(seconds=self.seconds)


def buffer_dir() -> Path:
    override = os.environ.get(BUFFER_DIR_ENV)
    if override:
        return Path(override)
    return Path(platformdirs.user_data_dir("AudioRecorder", appauthor=False)) / "room-buffer"


def segment_name(start_utc: datetime) -> str:
    stamp = start_utc.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"room-{stamp}.ogg"


def levels_path_for(segment_path: Path) -> Path:
    return segment_path.with_suffix(".levels")


def parse_segment_start(name: str) -> datetime | None:
    match = _SEGMENT_RE.match(name)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def next_segment_path(folder: Path, start_utc: datetime) -> tuple[Path, datetime]:
    """Return an unused UTC-named segment path, bumping by 1 s on same-second collisions."""
    candidate = start_utc.astimezone(UTC).replace(microsecond=0)
    while True:
        path = folder / segment_name(candidate)
        if not path.exists():
            return path, candidate
        candidate = candidate + timedelta(seconds=1)


def probe_ogg_duration(path: Path) -> float:
    """Fallback duration from the Ogg container or decoded samples when .levels is absent."""
    import av

    try:
        with av.open(str(path)) as container:
            if not container.streams.audio:
                return 0.0
            stream = container.streams.audio[0]
            if container.duration is not None and container.duration > 0:
                return float(container.duration) / 1_000_000.0
            rate = stream.codec_context.rate or 48000
            samples = sum(frame.samples for frame in container.decode(audio=0))
            return samples / rate
    except Exception:
        return 0.0


def segment_duration_seconds(path: Path, levels: Path) -> float:
    """O(1) duration from the 100 ms level log, falling back to PyAV only when absent."""
    try:
        size = levels.stat().st_size
    except OSError:
        size = 0
    if size > 0:
        return round(size * LEVEL_STEP_SECONDS, 3)
    return probe_ogg_duration(path)


def list_segments(folder: Path) -> list[Segment]:
    if not folder.is_dir():
        return []
    segments: list[Segment] = []
    for entry in folder.iterdir():
        if not entry.is_file():
            continue
        start = parse_segment_start(entry.name)
        if start is None:
            continue
        levels = levels_path_for(entry)
        seconds = segment_duration_seconds(entry, levels)
        segments.append(Segment(path=entry, start=start, seconds=seconds, levels=levels))
    segments.sort(key=lambda seg: seg.start)
    return segments


def _normalized_keep(keep: set[Path] | None) -> set[str]:
    if not keep:
        return set()
    return {os.path.normcase(os.path.abspath(str(p))) for p in keep}


def _unlink_segment(segment: Segment) -> bool:
    removed = False
    try:
        segment.path.unlink()
        removed = True
    except FileNotFoundError:
        pass
    with contextlib.suppress(FileNotFoundError):
        segment.levels.unlink()
    return removed


def delete_older_than(folder: Path, cutoff: datetime, keep: set[Path] | None = None) -> int:
    """Delete segments that ended before cutoff, skipping any path pinned in keep."""
    cutoff_utc = cutoff.astimezone(UTC)
    pinned = _normalized_keep(keep)
    deleted = 0
    for segment in list_segments(folder):
        if segment.end >= cutoff_utc:
            continue
        if os.path.normcase(os.path.abspath(str(segment.path))) in pinned:
            continue
        if _unlink_segment(segment):
            deleted += 1
    return deleted


def delete_all(folder: Path, keep: set[Path] | None = None) -> int:
    """Delete every unpinned segment in folder and clear events.jsonl when nothing remains."""
    pinned = _normalized_keep(keep)
    deleted = 0
    remaining = 0
    for segment in list_segments(folder):
        if os.path.normcase(os.path.abspath(str(segment.path))) in pinned:
            remaining += 1
            continue
        if _unlink_segment(segment):
            deleted += 1
    if remaining == 0:
        events = folder / EVENTS_FILENAME
        with contextlib.suppress(FileNotFoundError):
            events.unlink()
    return deleted


def append_event(folder: Path, reason: str, at: datetime) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    record = {"at": format_utc(at), "reason": reason}
    with (folder / EVENTS_FILENAME).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_events(folder: Path) -> list[dict]:
    path = folder / EVENTS_FILENAME
    if not path.is_file():
        return []
    events: list[dict] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        at_raw = parsed.get("at")
        reason = parsed.get("reason")
        if not isinstance(at_raw, str) or not isinstance(reason, str):
            continue
        try:
            at = parse_utc(at_raw)
        except ValueError:
            continue
        events.append({"at": at, "reason": reason})
    events.sort(key=lambda item: item["at"])
    return events
