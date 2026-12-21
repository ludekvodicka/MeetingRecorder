"""Pure read layer for room buffer timelines, speech activity and clip range resolution."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

from audiorecorder.roombuffer.storage import (
    LEVEL_STEP_SECONDS,
    Segment,
    list_segments,
    read_events,
)

GAP_THRESHOLD_SECONDS = 1.5
JOIN_SILENCE_SECONDS = 1.0
SPEECH_MERGE_SECONDS = 2.0
EVENT_MATCH_MARGIN_SECONDS = 5.0
THRESHOLD_MIN_DBFS = -55.0
THRESHOLD_MAX_DBFS = -30.0
THRESHOLD_OFFSET_DB = 12.0


class NoAudioInRange(ValueError):
    """Raised when no recorded buffer segments cover the requested time range."""


@dataclass(frozen=True)
class TimeRange:
    start: datetime
    end: datetime

    @property
    def seconds(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds())


@dataclass(frozen=True)
class TimelineGap:
    start: datetime
    end: datetime
    reason: str
    clip_offset: float | None = None

    @property
    def seconds(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds())


@dataclass(frozen=True)
class SpeechBlock:
    start: datetime
    end: datetime
    peak_dbfs: int = -128

    @property
    def seconds(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds())


@dataclass(frozen=True)
class ActivityReport:
    start: datetime
    end: datetime
    covered: tuple[TimeRange, ...]
    gaps: tuple[TimelineGap, ...]
    speech: tuple[SpeechBlock, ...]
    threshold_dbfs: float


@dataclass(frozen=True)
class LinkedClip:
    recording_id: str
    actual_start: datetime
    actual_end: datetime


@dataclass(frozen=True)
class SegmentSlice:
    segment: Segment
    start: datetime
    end: datetime
    offset_seconds: float
    seconds: float
    clip_offset: float


@dataclass(frozen=True)
class OffsetPoint:
    clip: float
    utc: datetime


@dataclass(frozen=True)
class ResolvedClip:
    requested_start: datetime
    requested_end: datetime
    actual_start: datetime
    actual_end: datetime
    snap_seconds: float
    snap_reason: str
    truncated_at_oldest: bool
    gaps: tuple[TimelineGap, ...]
    slices: tuple[SegmentSlice, ...]
    offsets: tuple[OffsetPoint, ...]
    has_speech: bool
    speech: tuple[SpeechBlock, ...]
    seconds: float
    linked_to: str | None = None
    relation: str | None = None

    @property
    def paths(self) -> set[Path]:
        return {item.segment.path for item in self.slices}


def _to_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _match_gap_reason(events: list[dict], start: datetime, end: datetime) -> str:
    margin = timedelta(seconds=EVENT_MATCH_MARGIN_SECONDS)
    low = start - margin
    high = end + margin
    for event in events:
        at = event["at"]
        if low <= at <= high:
            return str(event["reason"])
    return "not_running"


def _has_matching_event(events: list[dict], start: datetime, end: datetime) -> bool:
    margin = timedelta(seconds=1.0)
    low = start - margin
    high = end + margin
    return any(low <= event["at"] <= high for event in events)


def _is_gap(prev_end: datetime, next_start: datetime, events: list[dict]) -> bool:
    delta = (next_start - prev_end).total_seconds()
    if delta > GAP_THRESHOLD_SECONDS:
        return True
    return delta > 0.0 and _has_matching_event(events, prev_end, next_start)


def _read_levels(path: Path) -> np.ndarray:
    try:
        raw = path.read_bytes()
    except OSError:
        return np.empty(0, dtype=np.int8)
    if not raw:
        return np.empty(0, dtype=np.int8)
    return np.frombuffer(raw, dtype=np.int8)


def _window_threshold(level_slices: list[tuple[Segment, int, np.ndarray]]) -> float:
    arrays = [arr for _, _, arr in level_slices if arr.size > 0]
    if not arrays:
        return THRESHOLD_MIN_DBFS
    combined = np.concatenate(arrays) if len(arrays) > 1 else arrays[0]
    p10 = float(np.percentile(combined, 10))
    return max(THRESHOLD_MIN_DBFS, min(THRESHOLD_MAX_DBFS, p10 + THRESHOLD_OFFSET_DB))


def _detect_speech(
    segments: list[Segment],
    window_start: datetime,
    window_end: datetime,
) -> tuple[tuple[SpeechBlock, ...], float]:
    level_slices: list[tuple[Segment, int, np.ndarray]] = []
    for seg in segments:
        if seg.end <= window_start or seg.start >= window_end:
            continue
        levels = _read_levels(seg.levels)
        if levels.size == 0:
            continue
        slice_start = max(window_start, seg.start)
        slice_end = min(window_end, seg.end)
        offset_start = (slice_start - seg.start).total_seconds()
        i_start = max(0, int(math.floor(offset_start / LEVEL_STEP_SECONDS)))
        i_end = min(
            int(levels.size),
            int(math.ceil((slice_end - seg.start).total_seconds() / LEVEL_STEP_SECONDS)),
        )
        if i_end > i_start:
            level_slices.append((seg, i_start, levels[i_start:i_end]))

    threshold = _window_threshold(level_slices)
    raw_blocks: list[SpeechBlock] = []
    for seg, i_start, arr in level_slices:
        active = arr >= threshold
        if not active.any():
            continue
        # Find contiguous True runs in active.
        padded = np.concatenate(([False], active, [False]))
        diffs = np.diff(padded.astype(np.int8))
        starts = np.flatnonzero(diffs == 1)
        ends = np.flatnonzero(diffs == -1)
        for r0, r1 in zip(starts, ends, strict=True):
            t0 = seg.start + timedelta(seconds=(i_start + int(r0)) * LEVEL_STEP_SECONDS)
            t1 = seg.start + timedelta(seconds=(i_start + int(r1)) * LEVEL_STEP_SECONDS)
            b_start = max(window_start, t0)
            b_end = min(window_end, t1)
            if b_end <= b_start:
                continue
            peak = int(arr[int(r0) : int(r1)].max())
            raw_blocks.append(SpeechBlock(start=b_start, end=b_end, peak_dbfs=peak))

    if not raw_blocks:
        return (), threshold

    raw_blocks.sort(key=lambda block: block.start)
    merge_delta = timedelta(seconds=SPEECH_MERGE_SECONDS)
    merged: list[SpeechBlock] = [raw_blocks[0]]
    for block in raw_blocks[1:]:
        prev = merged[-1]
        if block.start - prev.end <= merge_delta:
            merged[-1] = SpeechBlock(
                start=prev.start,
                end=max(prev.end, block.end),
                peak_dbfs=max(prev.peak_dbfs, block.peak_dbfs),
            )
        else:
            merged.append(block)
    return tuple(merged), threshold


def _covered_and_gaps(
    segments: list[Segment],
    events: list[dict],
    window_start: datetime,
    window_end: datetime,
    *,
    include_edges: bool,
) -> tuple[tuple[TimeRange, ...], tuple[TimelineGap, ...]]:
    clipped: list[TimeRange] = []
    for seg in segments:
        if seg.end <= window_start or seg.start >= window_end:
            continue
        s_start = max(seg.start, window_start)
        s_end = min(seg.end, window_end)
        if s_end > s_start:
            clipped.append(TimeRange(start=s_start, end=s_end))

    if not clipped:
        if include_edges and window_end > window_start:
            reason = _match_gap_reason(events, window_start, window_end)
            return (), (TimelineGap(start=window_start, end=window_end, reason=reason),)
        return (), ()

    covered: list[TimeRange] = [clipped[0]]
    gaps: list[TimelineGap] = []
    if include_edges and (clipped[0].start - window_start).total_seconds() > GAP_THRESHOLD_SECONDS:
        reason = _match_gap_reason(events, window_start, clipped[0].start)
        gaps.append(TimelineGap(start=window_start, end=clipped[0].start, reason=reason))

    for item in clipped[1:]:
        prev = covered[-1]
        if _is_gap(prev.end, item.start, events):
            reason = _match_gap_reason(events, prev.end, item.start)
            gaps.append(TimelineGap(start=prev.end, end=item.start, reason=reason))
            covered.append(item)
        else:
            covered[-1] = TimeRange(start=prev.start, end=max(prev.end, item.end))

    if include_edges and (window_end - covered[-1].end).total_seconds() > GAP_THRESHOLD_SECONDS:
        reason = _match_gap_reason(events, covered[-1].end, window_end)
        gaps.append(TimelineGap(start=covered[-1].end, end=window_end, reason=reason))

    return tuple(covered), tuple(gaps)


def activity(
    folder: Path,
    start: datetime,
    end: datetime,
    *,
    segments: list[Segment] | None = None,
    events: list[dict] | None = None,
) -> ActivityReport:
    """Summarize covered ranges, gaps with reasons, and speech blocks for [start, end]."""
    win_start = _to_utc(start)
    win_end = _to_utc(end)
    if win_end <= win_start:
        raise ValueError("end must be after start")
    segs = list_segments(folder) if segments is None else list(segments)
    evs = read_events(folder) if events is None else list(events)
    covered, gaps = _covered_and_gaps(segs, evs, win_start, win_end, include_edges=True)
    speech, threshold = _detect_speech(segs, win_start, win_end)
    return ActivityReport(
        start=win_start,
        end=win_end,
        covered=covered,
        gaps=gaps,
        speech=speech,
        threshold_dbfs=threshold,
    )


def nearest_silence_end(
    speech: tuple[SpeechBlock, ...],
    gaps: tuple[TimelineGap, ...],
    *,
    scan_start: datetime,
    around: datetime,
    within: timedelta,
    min_len: timedelta,
    min_bound: datetime,
    max_bound: datetime,
) -> tuple[datetime, str] | None:
    """Find the nearest boundary ending a silence or gap >= min_len around a target time."""
    low = max(min_bound, around - within)
    high = min(max_bound, around + within)
    if high <= low:
        return None

    candidates: list[tuple[datetime, str]] = []
    cursor = scan_start
    for block in speech:
        if block.start > cursor and (block.start - cursor) >= min_len:
            boundary = block.start
            if low <= boundary < max_bound and boundary <= high:
                min_sec = min_len.total_seconds()
                in_gap = any(
                    g.start < boundary and g.end >= cursor and g.seconds >= min_sec
                    for g in gaps
                )
                candidates.append((boundary, "gap" if in_gap else "silence"))
        if block.end > cursor:
            cursor = block.end

    # Also treat gaps >= min_len as boundaries even when no speech follows them (V6).
    for gap in gaps:
        if (gap.end - gap.start) >= min_len:
            boundary = gap.end
            if (
                low <= boundary < max_bound
                and boundary <= high
                and not any(abs((c - boundary).total_seconds()) < 0.05 for c, _ in candidates)
            ):
                candidates.append((boundary, "gap"))

    if not candidates:
        return None
    # Nearest to `around`; on exact ties prefer the earlier boundary to keep conversation start.
    return min(candidates, key=lambda item: (abs((item[0] - around).total_seconds()), item[0]))


def last_speech_end(
    speech: tuple[SpeechBlock, ...],
    start: datetime,
    end: datetime,
) -> datetime | None:
    """End of the last speech block overlapping [start, end], clamped to [start, end]."""
    latest: datetime | None = None
    for block in speech:
        if block.end <= start or block.start >= end:
            continue
        clipped_end = min(block.end, end)
        if clipped_end > start and (latest is None or clipped_end > latest):
            latest = clipped_end
    return latest


def _build_slices_and_gaps(
    segments: list[Segment],
    events: list[dict],
    actual_start: datetime,
    actual_end: datetime,
) -> tuple[tuple[SegmentSlice, ...], tuple[TimelineGap, ...], tuple[OffsetPoint, ...], float]:
    slices: list[SegmentSlice] = []
    gaps: list[TimelineGap] = []
    offsets: list[OffsetPoint] = []
    clip_pos = 0.0
    prev_end: datetime | None = None

    for seg in segments:
        if seg.end <= actual_start or seg.start >= actual_end:
            continue
        s_start = max(seg.start, actual_start)
        s_end = min(seg.end, actual_end)
        if s_end <= s_start:
            continue

        if prev_end is None:
            offsets.append(OffsetPoint(clip=0.0, utc=s_start))
        elif _is_gap(prev_end, s_start, events):
            reason = _match_gap_reason(events, prev_end, s_start)
            gaps.append(
                TimelineGap(
                    start=prev_end,
                    end=s_start,
                    reason=reason,
                    clip_offset=round(clip_pos, 3),
                )
            )
            clip_pos += JOIN_SILENCE_SECONDS
            offsets.append(OffsetPoint(clip=round(clip_pos, 3), utc=s_start))
        elif s_start < prev_end:
            s_start = prev_end
            if s_end <= s_start:
                continue

        duration = (s_end - s_start).total_seconds()
        slices.append(
            SegmentSlice(
                segment=seg,
                start=s_start,
                end=s_end,
                offset_seconds=(s_start - seg.start).total_seconds(),
                seconds=duration,
                clip_offset=round(clip_pos, 3),
            )
        )
        clip_pos += duration
        prev_end = s_end

    return tuple(slices), tuple(gaps), tuple(offsets), round(clip_pos, 3)


def _speech_in_range(
    speech: tuple[SpeechBlock, ...],
    start: datetime,
    end: datetime,
) -> tuple[SpeechBlock, ...]:
    inside: list[SpeechBlock] = []
    for block in speech:
        if block.end <= start or block.start >= end:
            continue
        b_start = max(block.start, start)
        b_end = min(block.end, end)
        if b_end > b_start:
            inside.append(SpeechBlock(start=b_start, end=b_end, peak_dbfs=block.peak_dbfs))
    return tuple(inside)


def resolve(
    folder: Path,
    *,
    now: datetime,
    silence_minutes: int = 3,
    last: timedelta | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    extend: tuple[LinkedClip, timedelta] | None = None,
    after: LinkedClip | None = None,
    segments: list[Segment] | None = None,
    events: list[dict] | None = None,
) -> ResolvedClip:
    """Resolve a clip request to snapped UTC bounds, segment slices, gaps and wall-clock offsets."""
    now_utc = _to_utc(now)
    segs = list_segments(folder) if segments is None else list(segments)
    evs = read_events(folder) if events is None else list(events)

    modes = sum(x is not None for x in (last, start, extend, after))
    if modes != 1:
        raise ValueError("Specify exactly one of last, start, extend, or after.")

    linked_to: str | None = None
    relation: str | None = None
    should_snap = False
    should_trim = False

    if extend is not None:
        ref, duration = extend
        if duration.total_seconds() <= 0:
            raise ValueError("extend duration must be positive")
        req_end = _to_utc(ref.actual_start)
        req_start = req_end - duration
        linked_to = ref.recording_id
        relation = "earlier"
        should_snap = True
        should_trim = False  # V6: keep end == ref.actual_start for --extend
    elif after is not None:
        req_start = _to_utc(after.actual_end)
        req_end = now_utc
        linked_to = after.recording_id
        relation = "later"
        should_snap = False  # V6: keep --after anchored at ref.actual_end
        should_trim = True
    elif last is not None:
        if last.total_seconds() <= 0:
            raise ValueError("last duration must be positive")
        req_end = now_utc
        req_start = now_utc - last
        should_snap = True
        should_trim = True
    else:
        assert start is not None
        req_start = _to_utc(start)
        req_end = _to_utc(end) if end is not None else now_utc
        should_snap = False  # V6: keep explicit --from/--to exact
        should_trim = False

    if req_end <= req_start:
        raise ValueError("Clip end must be after start.")

    if not segs:
        raise NoAudioInRange("No audio in the room buffer.")

    oldest = segs[0].start
    newest = segs[-1].end
    if req_end <= oldest or req_start >= newest:
        raise NoAudioInRange("No recorded audio in the requested time range.")

    truncated = req_start < oldest
    clamped_start = max(req_start, oldest)
    clamped_end = req_end if extend is not None else min(req_end, newest)
    if clamped_end <= clamped_start:
        raise NoAudioInRange("No recorded audio in the requested time range.")

    silence = timedelta(minutes=silence_minutes)
    window = (clamped_end - clamped_start) / 2
    scan_start = max(oldest, clamped_start - window - silence) if should_snap else clamped_start

    speech, _ = _detect_speech(segs, scan_start, clamped_end)
    _, scan_gaps = _covered_and_gaps(segs, evs, scan_start, clamped_end, include_edges=False)

    if should_snap:
        found = nearest_silence_end(
            speech,
            scan_gaps,
            scan_start=scan_start,
            around=clamped_start,
            within=window,
            min_len=silence,
            min_bound=oldest,
            max_bound=clamped_end,
        )
        if found is not None:
            actual_start, snap_reason = found
        else:
            actual_start, snap_reason = clamped_start, "none"
    elif after is not None:
        actual_start, snap_reason = clamped_start, "anchored"
    else:
        actual_start, snap_reason = clamped_start, "exact"

    if should_trim:
        trimmed_end = last_speech_end(speech, actual_start, clamped_end)
        actual_end = trimmed_end if trimmed_end is not None else clamped_end
    else:
        actual_end = clamped_end

    slices, gaps, offsets, total_seconds = _build_slices_and_gaps(
        segs, evs, actual_start, actual_end
    )
    if not slices or total_seconds <= 0.0:
        raise NoAudioInRange("No recorded audio in the requested time range.")

    # When extend requested audio before ref.actual_start, preserve actual_end == ref.actual_start
    # whenever the last slice reaches it (tolerance 0.5 s for whole-second naming/rounding).
    if extend is None:
        actual_start = slices[0].start
        actual_end = slices[-1].end
    else:
        actual_start = slices[0].start
        if abs((req_end - slices[-1].end).total_seconds()) <= 0.5:
            actual_end = req_end
        else:
            actual_end = slices[-1].end

    clip_speech = _speech_in_range(speech, actual_start, actual_end)
    snap_seconds = round((actual_start - clamped_start).total_seconds(), 3)

    return ResolvedClip(
        requested_start=req_start,
        requested_end=req_end,
        actual_start=actual_start,
        actual_end=actual_end,
        snap_seconds=snap_seconds,
        snap_reason=snap_reason,
        truncated_at_oldest=truncated,
        gaps=gaps,
        slices=slices,
        offsets=offsets,
        has_speech=bool(clip_speech),
        speech=clip_speech,
        seconds=total_seconds,
        linked_to=linked_to,
        relation=relation,
    )
